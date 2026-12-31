"""Pipecat trial: bridge the ESP32 HFP serial audio link with a Pipecat pipeline.

A custom Pipecat transport feeds the board's CAPTURE frames into the pipeline as
InputAudioRawFrames and writes OutputAudioRawFrames back to the board as PLAY
frames, keeping the pacing / serial-bandwidth limits tuned in phone_assistant.py.

Pipeline: serial input -> SenseVoice (or remote ASR) -> user aggregator (VAD,
turn stop) -> LLM (MiniMax / Bailian, OpenAI-compatible) -> TTS (reused
TtsSession / BailianTtsSession wrapped as a Pipecat TTSService) -> serial output.
"""

import argparse
import asyncio
import base64
from contextlib import suppress
import json
import os
import struct
import sys
import time

import httpx
from loguru import logger as pipecat_logger
from pipecat.adapters.llm.schemas.function_schema import FunctionSchema
from pipecat.adapters.llm.schemas.tools_schema import ToolsSchema
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    EndFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMTextFrame,
    OutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    TTSAudioRawFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.observers.base_observer import BaseObserver
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.llm_service import FunctionCallParams
from pipecat.services.openai.llm import OpenAILLMService
from pipecat.services.qwen.llm import QwenLLMService
from pipecat.services.settings import STTSettings, TTSSettings
from pipecat.services.stt_service import SegmentedSTTService
from pipecat.services.tts_service import TextAggregationMode, TTSService
from pipecat.turns.empty_user_turn import EmptyUserTurnConfig
from pipecat.turns.user_start import VADUserTurnStartStrategy
from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import UserTurnStrategies
from pipecat.transports.base_input import BaseInputTransport
from pipecat.transports.base_output import BaseOutputTransport
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.utils.text.base_text_aggregator import Aggregation, BaseTextAggregator, TextType
from pipecat.utils.time import time_now_iso8601
from pipecat.workers.runner import WorkerRunner
import serial

import phone_assistant as core

pipecat_logger.remove()
pipecat_logger.add(sys.stderr, level=os.getenv("PIPECAT_LOG_LEVEL", "WARNING"))

VAD_STOP_SECS = 0.2


#
# Text / TTS
#


class ClauseAggregator(BaseTextAggregator):
    """Split LLM text into TTS clauses like phone_assistant.MiniMaxCall.respond.

    Sends full sentences immediately; splits on a Chinese comma only once the
    clause is at least ~7 characters so very short fragments are not synthesized
    separately (which caused clicks in the serial/board path).
    """

    def __init__(self):
        super().__init__(aggregation_type=TextType.SENTENCE)
        self._pending = ""

    @property
    def text(self) -> Aggregation:
        return Aggregation(text=self._pending.strip(), type=TextType.SENTENCE)

    def _split(self, force=False):
        while self._pending:
            self._pending = self._pending.lstrip("，,、：:。！？!?；;\n ")
            if not self._pending:
                break
            cut = -1
            for index, char in enumerate(self._pending):
                if char in "。！？!?；;\n":
                    cut = index + 1
                    break
            if cut < 0 and len(self._pending) >= 8:
                for index, char in enumerate(self._pending):
                    if char in "，,、：:" and index + 1 >= 7:
                        cut = index + 1
                        break
            if cut < 0 and len(self._pending) >= 32:
                last = -1
                for index in range(len(self._pending) - 1, -1, -1):
                    if self._pending[index] in "，,、：:":
                        last = index
                        break
                cut = last + 1 if last >= 0 else len(self._pending)
            if cut < 0:
                if force and self._pending:
                    cut = len(self._pending)
                else:
                    break
            chunk = self._pending[:cut].strip()
            self._pending = self._pending[cut:]
            if chunk:
                yield chunk

    async def aggregate(self, text):
        self._pending += text
        for chunk in self._split(force=False):
            yield Aggregation(text=chunk, type=TextType.SENTENCE)

    async def flush(self):
        chunks = list(self._split(force=True))
        if not chunks:
            return None
        return Aggregation(text="".join(chunks), type=TextType.SENTENCE)

    async def handle_interruption(self):
        self._pending = ""

    async def reset(self):
        self._pending = ""


class _TtsSink:
    """Object with the small interface TtsSession expects from its `call`."""

    def __init__(self, state):
        self.queue = asyncio.Queue()
        self._state = state
        # The existing TTS sessions append PCM through `call.playback.extend(pcm)`.
        self.playback = self

    @property
    def turn_started(self):
        return self._state.turn_started

    @property
    def tts_first_at(self):
        return self._state.tts_first_at

    @tts_first_at.setter
    def tts_first_at(self, value):
        self._state.tts_first_at = value

    def extend(self, pcm):
        self.queue.put_nowait(bytes(pcm))


class SerialTTSService(TTSService):
    """Pipecat TTSService backed by the existing MiniMax / Bailian TTS sessions."""

    def __init__(self, *, provider, key, model, voice, rate, state, **kwargs):
        super().__init__(
            push_start_frame=True,
            push_stop_frames=True,
            sample_rate=rate,
            text_aggregation_mode=TextAggregationMode.SENTENCE,
            settings=TTSSettings(model=model, voice=voice, language=None),
            **kwargs,
        )
        # Replace the sentence aggregator with the clause splitter tuned for
        # this phone pipeline (minimum comma-clause length avoids short TTS
        # fragments that caused clicks over mSBC / serial).
        self._text_aggregator = ClauseAggregator()
        self._provider = provider
        self._key = key
        self._model = model
        self._voice = voice
        self._rate = rate
        self._state = state
        self._sink = _TtsSink(state)
        self._session = None
        self._closing_tasks = set()

    async def _ensure_session(self):
        if self._session is not None and self._session.ready and not self._session.error:
            return self._session
        if self._session is not None:
            with suppress(Exception):
                await self._session.close()
            self._session = None
        if self._provider == "minimax":
            session = core.TtsSession(self._sink, self._key, self._model, self._voice, self._rate)
        else:
            session = core.BailianTtsSession(self._sink, self._key, self._model, self._voice, self._rate)
        await session.open()
        self._session = session
        return session

    async def _drain_sink(self):
        while True:
            try:
                self._sink.queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def _close_session(self):
        await self._drain_sink()
        if self._session is not None:
            with suppress(Exception):
                await self._session.close()
            self._session = None

    async def on_audio_context_interrupted(self, context_id: str):
        # TTSService awaits this hook before pushing InterruptionFrame
        # downstream, so awaiting a WebSocket close here delays the board FLUSH
        # (~2 s observed on the realtime Bailian socket). Detach the session,
        # switch to a fresh sink so stale audio is dropped, and close in the
        # background.
        session = self._session
        self._session = None
        self._sink = _TtsSink(self._state)
        if session is not None:
            self._close_in_background(session)

    def _close_in_background(self, session):
        async def close_quietly():
            with suppress(Exception):
                await asyncio.wait_for(session.close(), timeout=2.0)

        task = asyncio.create_task(close_quietly())
        self._closing_tasks.add(task)
        task.add_done_callback(self._closing_tasks.discard)

    async def cleanup(self):
        await super().cleanup()
        await self._close_session()
        for task in list(self._closing_tasks):
            task.cancel()
        self._closing_tasks.clear()

    async def run_tts(self, text: str, context_id: str):
        await self.start_tts_usage_metrics(text)
        try:
            session = await self._ensure_session()
            await session.send_text(text)
            target = session.sent_chunks
            while True:
                while True:
                    try:
                        pcm = self._sink.queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if pcm:
                        await self.stop_ttfb_metrics()
                        yield TTSAudioRawFrame(pcm, self._rate, 1, context_id=context_id)
                if session.error:
                    raise session.error
                if session.finished_chunks >= target:
                    break
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(session.done.wait(), timeout=0.05)
            while True:
                try:
                    pcm = self._sink.queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if pcm:
                    yield TTSAudioRawFrame(pcm, self._rate, 1, context_id=context_id)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            yield ErrorFrame(error=f"语音合成失败：{error}")
        finally:
            await self.stop_ttfb_metrics()


#
# STT
#


class SenseVoiceSTTService(SegmentedSTTService):
    """Pipecat segmented STT backed by the local SenseVoice ONNX model."""

    def __init__(self, asr, **kwargs):
        super().__init__(
            settings=STTSettings(model="sensevoice", language=None),
            **kwargs,
        )
        self._asr = asr

    @property
    def wants_wav_segments(self) -> bool:
        return False

    @property
    def segment_sample_rate(self) -> int:
        return 16000

    async def run_stt(self, audio: bytes):
        try:
            text = await self._asr.transcribe(audio, 16000)
        except Exception as error:
            yield ErrorFrame(error=f"语音识别失败：{error}")
            return
        if text:
            yield TranscriptionFrame(text=text, user_id="", timestamp=time_now_iso8601())


class RemoteSTTService(SegmentedSTTService):
    """Pipecat segmented STT using MiniMax / Bailian file-based ASR."""

    def __init__(self, provider, key, model, **kwargs):
        super().__init__(
            settings=STTSettings(model=model, language=None),
            **kwargs,
        )
        self._provider = provider
        self._key = key
        self._model = model
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))

    @property
    def wants_wav_segments(self) -> bool:
        return True

    @property
    def segment_sample_rate(self) -> int:
        return 16000

    async def cleanup(self):
        await super().cleanup()
        await self._client.aclose()

    async def run_stt(self, audio: bytes):
        try:
            if self._provider == "minimax":
                response = await self._client.post(
                    f"{core.MINIMAX_BASE}/speech_to_text",
                    headers={"Authorization": f"Bearer {self._key}"},
                    data={"model": self._model},
                    files={"file": ("turn.wav", audio, "audio/wav")},
                )
                if response.status_code != 200:
                    raise RuntimeError(f"语音识别 HTTP {response.status_code}：{response.text[:200]}")
                result = response.json()
                base = result.get("base_resp") or {}
                if base.get("status_code", 0) != 0:
                    raise RuntimeError(f"语音识别错误：{base.get('status_msg')}")
                text = (result.get("text") or "").strip()
            else:
                data = "data:audio/wav;base64," + base64.b64encode(audio).decode()
                body = {
                    "model": self._model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [{"type": "input_audio", "input_audio": {"data": data}}],
                        }
                    ],
                    "stream": False,
                    "asr_options": {"enable_itn": True},
                }
                response = await self._client.post(
                    f"{core.BAILIAN_BASE}/chat/completions",
                    headers={"Authorization": f"Bearer {self._key}"},
                    json=body,
                )
                if response.status_code != 200:
                    raise RuntimeError(f"语音识别 HTTP {response.status_code}：{response.text[:200]}")
                result = response.json()
                if result.get("error"):
                    error = result["error"]
                    raise RuntimeError(
                        f"语音识别错误：{error.get('message') if isinstance(error, dict) else error}"
                    )
                choices = result.get("choices") or []
                text = (choices[0].get("message", {}).get("content") or "").strip() if choices else ""
        except Exception as error:
            yield ErrorFrame(error=str(error))
            return
        if text:
            yield TranscriptionFrame(text=text, user_id="", timestamp=time_now_iso8601())


#
# Custom serial transport
#


class SerialInputTransport(BaseInputTransport):
    """Feeds CAPTURE PCM from the ESP32 serial link into Pipecat."""

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)


class SerialOutputTransport(BaseOutputTransport):
    """Writes Pipecat output audio to the ESP32 as paced PLAY frames."""

    def __init__(self, params, *, link, rate, state, record=None):
        super().__init__(params)
        self._link = link
        self._rate = rate
        self._state = state
        self._record = record
        self._play_deadline = 0.0
        self._next_play_time = 0.0
        self._generation = 0

    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def process_frame(self, frame, direction: FrameDirection):
        if isinstance(frame, InterruptionFrame) and direction == FrameDirection.DOWNSTREAM:
            # Barge-in: drop audio already handed to the board and restart pacing
            # for the next reply. Incrementing the generation stops an in-flight
            # _write_audio() from sending a stale chunk after the FLUSH.
            self._generation += 1
            self._play_deadline = 0.0
            self._next_play_time = 0.0
            # Every user turn start emits an InterruptionFrame, even when the
            # bot is silent; only flush the board when there is audio playing.
            playing = self._state.bot_speaking
            latency = self._state.ms_since(self._state.user_speech_started_at) if playing else None
            self._state.record("barge_in", playing=playing, latency_ms=latency)
            if playing:
                with suppress(Exception):
                    self._link.send(core.FLUSH)
                core.log("打断：已清空板端播放缓冲")
                self._state.record("playback_stopped", latency_ms=latency)
        await super().process_frame(frame, direction)

    async def write_frame(self, frame) -> bool:
        if isinstance(frame, OutputAudioRawFrame):
            await self._write_audio(frame.audio)
        return True

    async def _write_audio(self, pcm: bytes):
        if not pcm:
            return
        generation = self._generation
        # Same pacing as phone_assistant.MiniMaxCall.play_model: allow a short
        # initial burst (60 ms) to absorb serial latency, never queue more than
        # 250 ms ahead, then stay below the 460800-bps UART limit (~46 KB/s).
        while True:
            if generation != self._generation:
                return
            now = time.monotonic()
            if self._play_deadline < now:
                self._play_deadline = now
            lead = self._play_deadline - now
            if lead < 0.25 and (lead < 0.06 or now >= self._next_play_time):
                break
            await asyncio.sleep(0.005)
        if generation != self._generation:
            return
        now = time.monotonic()
        self._link.send(core.PLAY, pcm)
        if self._record is not None:
            self._record.extend(pcm)
        self._next_play_time = now + (0.015 if self._rate == 16000 else 0.008)
        self._play_deadline += len(pcm) / (self._rate * 2)
        state = self._state
        if not state.first_audio_logged and state.turn_started is not None:
            state.first_audio_logged = True
            stages = []
            if state.llm_first_at is not None:
                stages.append(f"LLM首字 {int((state.llm_first_at - state.turn_started) * 1000)} ms")
            if state.tts_first_at is not None:
                stages.append(f"TTS首包 {int((state.tts_first_at - state.turn_started) * 1000)} ms")
            detail = f"（{'，'.join(stages)}）" if stages else ""
            latency_ms = state.ms_since(state.turn_started)
            core.log(f"首段语音回传耗时 {latency_ms} ms{detail}")
            llm_ms = (
                None
                if state.llm_first_at is None
                else int((state.llm_first_at - state.turn_started) * 1000)
            )
            tts_ms = (
                None
                if state.tts_first_at is None
                else int((state.tts_first_at - state.turn_started) * 1000)
            )
            state.record(
                "first_audio_out",
                latency_ms=latency_ms,
                llm_first_token_ms=llm_ms,
                tts_first_audio_ms=tts_ms,
            )


class SerialTransport(BaseTransport):
    def __init__(self, params, *, link, rate, state, record=None):
        super().__init__()
        self._input = SerialInputTransport(params)
        self._output = SerialOutputTransport(
            params, link=link, rate=rate, state=state, record=record
        )

    def input(self) -> FrameProcessor:
        return self._input

    def output(self) -> FrameProcessor:
        return self._output


#
# Call state, latency logging, hangup
#


class CallState:
    def __init__(self, events_path=None):
        self.bot_speaking = False
        self.busy = False
        self.bot_stopped_at = 0.0
        self.ignore_until = 0.0
        self.turn_started = None
        self.llm_first_at = None
        self.tts_first_at = None
        self.first_audio_logged = False
        # Per-turn timing metadata for evals / badcase collection.
        self.turn = 0
        self.in_user_turn = False
        self.user_speech_started_at = None
        self.user_speech_ended_at = None
        self.tts_first_logged = False
        self.started_at = time.monotonic()
        self._events_file = None
        if events_path:
            directory = os.path.dirname(os.path.abspath(events_path))
            os.makedirs(directory, exist_ok=True)
            self._events_file = open(events_path, "a", encoding="utf-8")

    def record(self, event, **fields):
        """Append one structured event (JSONL) for offline evaluation."""
        if self._events_file is None:
            return
        entry = {
            "ts": round(time.time(), 3),
            "call_ts_ms": int((time.monotonic() - self.started_at) * 1000),
            "event": event,
            "turn": self.turn,
        }
        entry.update(fields)
        self._events_file.write(json.dumps(entry, ensure_ascii=False) + "\n")
        self._events_file.flush()

    def ms_since(self, started_at):
        if started_at is None:
            return None
        return int((time.monotonic() - started_at) * 1000)

    def close(self):
        if self._events_file is not None:
            with suppress(Exception):
                self._events_file.close()
            self._events_file = None


class CallStateProcessor(FrameProcessor):
    """Tracks bot speaking / turn timing downstream of the output transport."""

    def __init__(self, state: CallState):
        super().__init__()
        self._state = state

    async def process_frame(self, frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        state = self._state
        if isinstance(frame, BotStartedSpeakingFrame):
            state.bot_speaking = True
        elif isinstance(frame, BotStoppedSpeakingFrame):
            state.bot_speaking = False
            state.busy = False
            state.bot_stopped_at = time.monotonic()
            state.ignore_until = time.monotonic() + 0.1
        elif isinstance(frame, UserStoppedSpeakingFrame):
            state.busy = True
            state.turn_started = time.monotonic()
            state.llm_first_at = None
            state.tts_first_at = None
            state.first_audio_logged = False
        elif isinstance(frame, LLMFullResponseEndFrame):
            if not state.bot_speaking:
                state.busy = False
        await self.push_frame(frame, direction)


class TimingObserver(BaseObserver):
    """Logs turns and records LLM / TTS first-packet timestamps."""

    def __init__(self, state: CallState):
        super().__init__(observe_every_push=False)
        self._state = state
        self._assistant = ""

    async def on_push_frame(self, data):
        if data.direction != FrameDirection.DOWNSTREAM:
            return
        frame = data.frame
        state = self._state
        if isinstance(frame, UserStartedSpeakingFrame):
            if not state.in_user_turn:
                state.in_user_turn = True
                state.turn += 1
                state.llm_first_at = None
                state.tts_first_at = None
                state.tts_first_logged = False
                state.first_audio_logged = False
                state.turn_started = None
            state.user_speech_started_at = time.monotonic()
            state.record("user_speech_start")
        elif isinstance(frame, UserStoppedSpeakingFrame):
            state.in_user_turn = False
            state.user_speech_ended_at = time.monotonic()
            state.record("user_speech_end")
        elif isinstance(frame, TranscriptionFrame):
            core.log(f"对方：{frame.text}")
            state.record("transcription", text=frame.text)
            self._assistant = ""
        elif isinstance(frame, LLMTextFrame):
            if state.llm_first_at is None and state.turn_started is not None:
                state.llm_first_at = time.monotonic()
                state.record("llm_first_token", latency_ms=state.ms_since(state.turn_started))
            self._assistant += frame.text
        elif isinstance(frame, LLMFullResponseEndFrame):
            reply = self._assistant.strip()
            if reply:
                core.log(f"助手：{reply}")
                state.record("llm_response", text=reply, latency_ms=state.ms_since(state.turn_started))
            self._assistant = ""
        elif isinstance(frame, InterruptionFrame):
            reply = self._assistant.strip()
            if reply:
                state.record(
                    "llm_response",
                    text=reply,
                    interrupted=True,
                    latency_ms=state.ms_since(state.turn_started),
                )
            self._assistant = ""
        elif isinstance(frame, TTSAudioRawFrame):
            if not state.tts_first_logged:
                state.tts_first_logged = True
                if state.tts_first_at is None:
                    state.tts_first_at = time.monotonic()
                state.record("tts_first_audio", latency_ms=state.ms_since(state.turn_started))
        elif isinstance(frame, BotStartedSpeakingFrame):
            state.record("bot_started_speaking")
        elif isinstance(frame, BotStoppedSpeakingFrame):
            state.record("bot_stopped_speaking")
        elif isinstance(frame, TTSSpeakFrame):
            state.record("speak", text=frame.text)


#
# One Pipecat pipeline per phone call
#


class PipecatCall:
    def __init__(self, link, rate, args, key, provider, local_asr, stt_kind, outbound):
        self.link = link
        self.rate = rate
        self.args = args
        self.key = key
        self.provider = provider
        self.local_asr = local_asr
        self.stt_kind = stt_kind
        self.outbound = outbound
        self.state = CallState(getattr(args, "events_path", None))
        self.downlink = bytearray()
        self.uplink = bytearray()
        self.stopped = False
        self.stamp = time.strftime("%Y%m%d-%H%M%S")
        self._input = None
        self._worker = None
        self._runner = None
        self._runner_task = None
        self._hangup_task = None
        self.greet = True

    async def start(self):
        rate = self.rate
        params = TransportParams(
            audio_in_enabled=True,
            audio_in_sample_rate=rate,
            audio_out_enabled=True,
            audio_out_sample_rate=rate,
            audio_out_10ms_chunks=2,
            audio_out_end_silence_secs=0,
        )
        transport = SerialTransport(
            params,
            link=self.link,
            rate=rate,
            state=self.state,
            record=self.uplink if self.args.record else None,
        )
        self._input = transport.input()

        if self.stt_kind == "local":
            stt = SenseVoiceSTTService(
                self.local_asr, trailing_silence_secs=0.2, ttfs_p99_latency=0.3
            )
        else:
            stt = RemoteSTTService(
                self.provider,
                self.key,
                self.args.asr_model,
                trailing_silence_secs=0.2,
                ttfs_p99_latency=0.5,
            )

        tts = SerialTTSService(
            provider=self.provider,
            key=self.key,
            model=self.args.tts_model,
            voice=self.args.voice,
            rate=rate,
            state=self.state,
        )

        if self.outbound:
            instructions = core.build_outbound_instructions(
                self.args.purpose or core.DEFAULT_OUTBOUND_PURPOSE
            )
            greeting = core.OUTBOUND_GREETING
        else:
            instructions = core.INSTRUCTIONS
            greeting = core.GREETING

        if self.provider == "minimax":
            settings = OpenAILLMService.Settings(
                model=self.args.model,
                system_instruction=instructions,
                temperature=0.7,
                max_tokens=300,
                extra={"extra_body": {"thinking": {"type": "disabled"}}},
            )
            llm = OpenAILLMService(api_key=self.key, base_url=core.MINIMAX_BASE, settings=settings)
        else:
            settings = QwenLLMService.Settings(
                model=self.args.model,
                system_instruction=instructions,
                temperature=0.7,
                max_tokens=300,
                extra={"extra_body": {"enable_thinking": False}},
            )
            llm = QwenLLMService(api_key=self.key, base_url=core.BAILIAN_BASE, settings=settings)

        tools = ToolsSchema(
            standard_tools=[
                FunctionSchema(
                    name="hangup_call",
                    description=core.HANGUP_TOOL["function"]["description"],
                    properties={},
                    required=[],
                )
            ]
        )
        context = LLMContext(messages=[], tools=tools, tool_choice="auto")
        llm.register_function("hangup_call", self._handle_hangup)

        user_speech_timeout = max(0.05, self.args.silence_ms / 1000.0 - VAD_STOP_SECS)
        strategies = UserTurnStrategies(
            start=[VADUserTurnStartStrategy(enable_interruptions=self.args.barge_in)],
            stop=[SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=user_speech_timeout)],
        )
        aggregators = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                vad_analyzer=SileroVADAnalyzer(params=VADParams(stop_secs=VAD_STOP_SECS)),
                user_turn_strategies=strategies,
                # 对方开口但 ASR 没有识别出内容时（听不清/噪声），让 LLM 简短追问
                # 请对方重复；连续追问次数由 MAX_CLARIFY_ATTEMPTS 限制。
                empty_user_turn=EmptyUserTurnConfig(
                    interrupted_prompt=core.CLARIFY_PROMPT,
                    idle_prompt=core.CLARIFY_PROMPT,
                    max_consecutive_recoveries=core.MAX_CLARIFY_ATTEMPTS,
                ),
                # Without barge-in we stop feeding audio while the bot is busy
                # (like the original pipeline), so don't let the VAD force a
                # speech stop just because no frames arrive.
                audio_idle_timeout=0.0,
            ),
        )
        user_aggregator = aggregators.user()

        @user_aggregator.event_handler("on_user_turn_stopped")
        async def _on_user_turn_stopped(_aggregator, _strategy, message):
            if not (message.content or "").strip():
                core.log("（未识别到语音）")
                self.state.record("empty_user_turn")

        pipeline = Pipeline(
            [
                transport.input(),
                stt,
                aggregators.user(),
                llm,
                tts,
                transport.output(),
                CallStateProcessor(self.state),
                aggregators.assistant(),
            ]
        )
        self._worker = PipelineWorker(
            pipeline,
            params=PipelineParams(
                audio_in_sample_rate=rate,
                audio_out_sample_rate=rate,
                enable_metrics=False,
                enable_usage_metrics=False,
            ),
            observers=[TimingObserver(self.state)],
            enable_rtvi=False,
            idle_timeout_secs=None,
        )
        started = asyncio.Event()

        @self._worker.event_handler("on_pipeline_started")
        async def _on_started(_worker, _frame):
            started.set()

        @self._worker.event_handler("on_pipeline_error")
        async def _on_error(_worker, frame):
            core.log(f"Pipecat 流水线错误：{frame.error}")
            self.state.record("pipeline_error", error=str(frame.error))

        self._runner = WorkerRunner(handle_sigint=False)
        await self._runner.add_workers(self._worker)
        self._runner_task = asyncio.create_task(self._runner.run())
        try:
            await asyncio.wait_for(started.wait(), timeout=15)
        except asyncio.TimeoutError:
            raise RuntimeError("Pipecat 流水线启动超时")
        self.state.record(
            "call_start",
            rate=rate,
            provider=self.provider,
            asr=self.stt_kind,
            barge_in=bool(self.args.barge_in),
            outbound=self.outbound,
        )
        if self.greet:
            await self._worker.queue_frame(TTSSpeakFrame(text=greeting))

    async def feed(self, payload: bytes):
        if self.stopped:
            return
        if self.args.record:
            self.downlink.extend(payload)
        if not self.args.barge_in:
            # Half-duplex, like the original pipeline: ignore the caller while
            # the bot is generating/playing a reply.
            if self.state.busy or self.state.bot_speaking or time.monotonic() < self.state.ignore_until:
                return
        frame = InputAudioRawFrame(audio=payload, sample_rate=self.rate, num_channels=1)
        await self._input.push_audio_frame(frame)

    async def _handle_hangup(self, params: FunctionCallParams):
        if self._hangup_task is None or self._hangup_task.done():
            self._hangup_task = asyncio.create_task(self._hangup_flow())
        await params.result_callback(None)

    async def _hangup_flow(self):
        requested = time.monotonic()
        self.state.record("hangup_requested")
        deadline = requested + 20
        spoke = self.state.bot_speaking
        while time.monotonic() < deadline:
            if self.state.bot_speaking:
                spoke = True
            if spoke and not self.state.bot_speaking:
                break
            # The farewell may already have finished before the tool call; give
            # the model a short grace period in case it is about to speak again.
            if not spoke and time.monotonic() - requested > 3.0:
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(0.8)
        if not self.stopped:
            self.link.send(core.HANGUP)
            self.state.record("hangup_sent")
            core.log("已请求挂断电话")

    async def stop(self):
        if self.stopped:
            return
        self.stopped = True
        core.log("通话音频已断开")
        if self._hangup_task is not None and not self._hangup_task.done():
            self._hangup_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._hangup_task
        try:
            if self._worker is not None:
                with suppress(Exception):
                    await self._worker.queue_frame(EndFrame())
            if self._runner_task is not None:
                try:
                    await asyncio.wait_for(asyncio.shield(self._runner_task), timeout=5)
                except (asyncio.TimeoutError, Exception):
                    with suppress(Exception):
                        await asyncio.wait_for(self._runner.cancel(), timeout=5)
                    with suppress(Exception):
                        await asyncio.wait_for(self._runner_task, timeout=5)
        finally:
            self.state.record("call_end")
            self.state.close()
            if self.args.record:
                directory = os.path.abspath(self.args.record)
                os.makedirs(directory, exist_ok=True)
                core.write_wav(
                    os.path.join(directory, f"call-{self.stamp}-down.wav"),
                    bytes(self.downlink),
                    self.rate,
                )
                core.write_wav(
                    os.path.join(directory, f"call-{self.stamp}-up.wav"),
                    bytes(self.uplink),
                    self.rate,
                )
                core.log(f"已保存通话录音到 {directory}")


async def serve(link, args, key, provider):
    provider_label = "MiniMax" if provider == "minimax" else "阿里云百炼"
    local_asr = None
    stt_kind = provider
    if args.asr in ("auto", "local"):
        try:
            model_path, tokens_path = core.resolve_sensevoice_paths(
                args.sensevoice_model, args.sensevoice_tokens
            )
            local_asr = core.LocalSenseVoiceAsr(model_path, tokens_path)
            await local_asr.start()
            print("本地 ASR 已就绪（SenseVoice）", flush=True)
            stt_kind = "local"
        except Exception as error:
            local_asr = None
            if args.asr == "local":
                raise RuntimeError(f"本地 ASR 启动失败：{error}") from error
            print(f"本地 ASR 不可用，使用{provider_label} ASR：{error}", flush=True)

    dial_state = {"done": False}
    dial_tasks = (
        [asyncio.create_task(core.dial_when_ready(link, args.call, dial_state))]
        if args.call
        else []
    )
    console_task = asyncio.create_task(core.console_dial(link)) if sys.stdin.isatty() else None
    heartbeat_task = asyncio.create_task(link.heartbeat(True))
    print(f"{provider_label} 语音已就绪（Pipecat）", flush=True)
    call = None
    try:
        async for kind, payload in link.frames():
            if kind == core.START and call is None and len(payload) == 2:
                rate, = struct.unpack("<H", payload)
                if rate not in (8000, 16000):
                    raise RuntimeError(f"开发板返回了未知采样率：{rate}")
                core.log(f"通话已接通，HFP {rate // 1000} kHz")
                outbound = getattr(link, "direction", None) == "outbound"
                call = PipecatCall(link, rate, args, key, provider, local_asr, stt_kind, outbound)
                await call.start()
            elif kind == core.STOP and call is not None:
                await call.stop()
                call = None
                if args.call and not args.auto_answer:
                    return
            elif kind == core.CAPTURE and call is not None:
                await call.feed(payload)
    finally:
        if call is not None:
            await call.stop()
        for task in [heartbeat_task, *dial_tasks]:
            task.cancel()
        for task in [heartbeat_task, *dial_tasks]:
            with suppress(asyncio.CancelledError):
                await task
        if console_task:
            console_task.cancel()
            with suppress(asyncio.CancelledError):
                await console_task
        if local_asr:
            await local_asr.close()
        with suppress(Exception):
            link.send(core.ARM, b"\0")


def run_phone(args, key, provider):
    device = args.port
    usb_serial = next(
        (port.serial_number for port in core.comports() if port.device == device), None
    )
    opened = False
    waiting = False
    while True:
        if waiting and usb_serial:
            device = next(
                (port.device for port in core.comports() if port.serial_number == usb_serial),
                device,
            )
        link = None
        try:
            link = core.PhoneLink(device)
            if waiting:
                print(f"串口已重连：{device}", flush=True)
            opened = True
            waiting = False
            if args.dump_log:
                asyncio.run(core.dump_board_log(link))
                return
            if args.bonds or args.clear_bonds:
                asyncio.run(core.manage_bonds(link, clear=args.clear_bonds))
                return
            if args.auto_answer or args.call:
                asyncio.run(serve(link, args, key, provider))
                if args.call and not args.auto_answer:
                    return
            else:
                asyncio.run(core.diagnostics(link, args.mode))
                return
        except serial.SerialException:
            if not opened and not usb_serial:
                raise
            if not waiting:
                print("串口断开，等待开发板重连", flush=True)
            waiting = True
        finally:
            if link:
                with suppress(serial.SerialException):
                    link.send(core.ARM, b"\0")
                with suppress(Exception):
                    link.port.close()
        time.sleep(1.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="ESP32 serial port, e.g. /dev/cu.usbserial-140")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", dest="mode", action="store_const", const=core.DISABLED, help="check pairing without answering")
    mode.add_argument("--echo", dest="mode", action="store_const", const=core.HOST_AUDIO, help="answer and echo audio locally")
    mode.add_argument("--board-echo", dest="mode", action="store_const", const=core.BOARD_ECHO, help="answer one call and echo audio on the ESP32")
    mode.add_argument("--board-listen", dest="mode", action="store_const", const=core.BOARD_LISTEN, help="detect downlink audio during one manually dialed call")
    mode.add_argument("--auto-answer", action="store_true", help="answer incoming calls using AI")
    mode.add_argument("--bonds", action="store_true", help="list Bluetooth bonded devices on the board")
    mode.add_argument("--clear-bonds", action="store_true", help="disconnect and remove all Bluetooth bonds on the board")
    mode.add_argument("--dump-log", action="store_true", help="dump the board's in-RAM log ring buffer")
    parser.add_argument(
        "--call",
        metavar="NUMBER",
        help="place an outbound call and talk with the AI; combine with --auto-answer to keep answering incoming calls",
    )
    parser.add_argument(
        "--provider",
        choices=("minimax", "bailian"),
        default=None,
        help="voice AI provider (default: auto-detect from API keys; Pipecat trial supports minimax/bailian)",
    )
    parser.add_argument("--model", default=None)
    parser.add_argument("--voice", default=None)
    parser.add_argument("--tts-model", default=None)
    parser.add_argument("--asr-model", default=None)
    parser.add_argument(
        "--asr",
        choices=("auto", "minimax", "bailian", "local"),
        default="auto",
        help="分段式语音模式的识别后端：local 使用本机 SenseVoice，auto 检测到本地环境时优先本地（默认：auto）",
    )
    parser.add_argument("--sensevoice-model", default=None, help="SenseVoice ONNX 模型路径")
    parser.add_argument("--sensevoice-tokens", default=None, help="SenseVoice tokens.txt 路径")
    parser.add_argument("--purpose", metavar="TEXT", help="outbound call purpose included in the AI prompt")
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=core.VAD_SILENCE_MS,
        metavar="MS",
        help=f"silence duration that ends a caller turn (default: {core.VAD_SILENCE_MS} ms)",
    )
    parser.add_argument("--record", metavar="DIR", help="save call audio as WAV files in DIR")
    parser.add_argument(
        "--events",
        metavar="PATH",
        help="append structured turn/timing events (JSONL) to PATH for offline evaluation",
    )
    parser.add_argument(
        "--barge-in",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="let the caller interrupt the bot (default: enabled; --no-barge-in ignores downlink audio while the bot speaks)",
    )
    args = parser.parse_args()
    args.events_path = args.events
    if args.call and args.mode is not None:
        parser.error("--call 不能与诊断模式同时使用")
    if (not args.auto_answer and args.call is None and args.mode is None and
            not args.bonds and not args.clear_bonds and not args.dump_log):
        parser.error("请指定运行模式，例如 --auto-answer 或 --call NUMBER")
    provider = args.provider
    if provider is None:
        if os.getenv("MINIMAX_API_KEY"):
            provider = "minimax"
        elif os.getenv("DASHSCOPE_API_KEY"):
            provider = "bailian"
        else:
            parser.error("启动 AI 通话前，请在本机设置 MINIMAX_API_KEY 或 DASHSCOPE_API_KEY")
    if provider == "minimax" and args.asr == "bailian":
        parser.error("--asr bailian 只能与 --provider bailian 一起使用")
    if provider == "bailian" and args.asr == "minimax":
        parser.error("--asr minimax 只能与 --provider minimax 一起使用")
    key_name = {
        "minimax": "MINIMAX_API_KEY",
        "bailian": "DASHSCOPE_API_KEY",
    }[provider]
    key = os.getenv(key_name)
    if (args.auto_answer or args.call) and not key:
        parser.error(f"启动 AI 通话前，请在本机设置 {key_name}")
    if args.model is None:
        if provider == "minimax":
            args.model = os.getenv("MINIMAX_MODEL", "DeepSeek-Flash")
        else:
            args.model = os.getenv("BAILIAN_MODEL", "qwen-flash")
    if args.voice is None:
        if provider == "minimax":
            args.voice = os.getenv("MINIMAX_VOICE", "Chinese (Mandarin)_Wise_Women")
        else:
            args.voice = os.getenv("BAILIAN_VOICE", "Katerina")
    if args.tts_model is None:
        if provider == "bailian":
            args.tts_model = os.getenv("BAILIAN_TTS_MODEL", "qwen3-tts-flash-realtime")
        else:
            args.tts_model = "speech-2.8-turbo"
    if args.asr_model is None:
        if provider == "bailian":
            args.asr_model = os.getenv("BAILIAN_ASR_MODEL", "qwen3-asr-flash")
        else:
            args.asr_model = "asr-1.0"
    try:
        run_phone(args, key, provider)
    except KeyboardInterrupt:
        pass
    except (RuntimeError, OSError) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
