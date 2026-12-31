"""Bridge an ESP32 Bluetooth hands-free unit to an AI voice session."""

import argparse
import asyncio
import audioop
import base64
from collections import deque
from contextlib import suppress
import io
import json
import os
import struct
import sys
import termios
import time
from urllib.parse import urlencode
import uuid
import wave

import httpx
import serial
from serial.tools.list_ports import comports
import webrtcvad
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

MAGIC = b"PH\xa5\x5a"
HEADER = struct.Struct("<4sBH")
BAUD = 460800
MAX_PAYLOAD = 640
MODEL_RATE = 24000

ARM, PLAY, DIAL, HANGUP, LIST_BONDS, CLEAR_BONDS, DUMP_LOG, FLUSH = range(1, 9)
STATUS, RING, START, STOP, CAPTURE, BOARD_AUDIO, NOTICE, BONDS, LOG, LOG_END = range(16, 26)
DISABLED, HOST_AUDIO, BOARD_ECHO, BOARD_LISTEN = range(4)

INSTRUCTIONS = (
    "你是接听电话的 AI 助手。开场用中文说明你的 AI 身份，询问对方来意。"
    "如果对方使用其他语言，用对方的语言交流。简短自然，一次问一个问题。"
    "没听清或对方意思不明确时，简短请对方重复或确认，不要猜测。"
    "你当前只能在电话中对话。不要承诺已转告、已记录或已替用户执行操作。"
    "可以表明你是 AI 助手，但不要提及测试、演示或原型等说法。"
    "当对方表示要结束通话时——包括说再见、拜拜，要求你挂断、关掉或结束通话，"
    "或说「没事了」「不用了」「就这样」「先这样」等表示不再需要帮助的结束语——"
    "先简短道别，然后调用 hangup_call 挂断电话；"
    "对方只是停顿、沉默或仍在提问时不要调用 hangup_call。"
)
DEFAULT_OUTBOUND_PURPOSE = "确认通话清晰，并询问对方有什么需要帮助"


def build_outbound_instructions(purpose):
    return (
        "你正在主动拨打一通电话，已经向对方说明你是 AI 电话助手。"
        f"本次外呼的目的：{purpose}。"
        "请围绕这个目的用简短自然的中文与对方交流，一次说一句话；如果对方使用其他语言，用对方的语言交流。"
        "没听清或对方意思不明确时，简短请对方重复或确认，不要猜测。"
        "不要编造对方背景、过往咨询、预约或未提供的个人信息。"
        "你当前只能在电话中对话。不要承诺已转告、已记录或已替用户执行操作。"
        "可以表明你是 AI 助手，但不要提及测试、演示或原型等说法。"
        "当对方表示要结束通话时——包括说再见、拜拜，要求你挂断、关掉或结束通话，"
        "或说「没事了」「不用了」「就这样」「先这样」等表示不再需要帮助的结束语——"
        "先简短道别，然后调用 hangup_call 挂断电话；"
        "对方只是停顿、沉默或仍在提问时不要调用 hangup_call。"
    )


OUTBOUND_INSTRUCTIONS = build_outbound_instructions(DEFAULT_OUTBOUND_PURPOSE)
HANGUP_TOOL = {
    "type": "function",
    "function": {
        "name": "hangup_call",
        "description": "挂断当前电话通话。当对方表示结束通话时调用：包括说再见、拜拜，要求挂断、关掉或结束通话，或说「没事了」「不用了」「就这样」「先这样」等表示不再需要帮助的结束语。对方只是停顿或仍在提问时不要调用。",
        "parameters": {"type": "object", "properties": {}},
    },
}
GREETING = "您好，我是 AI 电话助手，请问有什么可以帮您？"
OUTBOUND_GREETING = "您好，我是 AI 电话助手，请问能听到我说话吗？"
# 对方说话但 ASR 没有识别出内容时，最多连续追问几次。
MAX_CLARIFY_ATTEMPTS = 2
CLARIFY_REPLY = "抱歉，我没听清，您能再说一遍吗？"
CLARIFY_PROMPT = (
    "对方刚才说话了，但语音没有被识别出来（可能是没听清、声音太小或环境噪声）。"
    "请用与对方相同的语言，简短自然地问对方刚才说了什么、请对方再说一遍，"
    "不要猜测或编造对方说的内容。"
)

MINIMAX_BASE = "https://api.minimax.cn/v1"
MINIMAX_TTS_URL = "wss://api.minimax.cn/ws/v1/t2a_v2"
BAILIAN_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"
BAILIAN_TTS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
SENSEVOICE_MODEL_PATHS = (
    "~/.cache/sensevoice/model.int8.onnx",
    "~/.cache/sensevoice/model.onnx",
    "models/sensevoice/model.int8.onnx",
)
SENSEVOICE_TOKENS_PATHS = (
    "~/.cache/sensevoice/tokens.txt",
    "models/sensevoice/tokens.txt",
)
VAD_SILENCE_MS = 500
VAD_MIN_SPEECH_MS = 300
VAD_MAX_UTTERANCE_MS = 15000


def log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def write_wav(path, pcm, rate):
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(rate)
        output.writeframes(pcm)


class PhoneLink:
    def __init__(self, device):
        self.port = serial.Serial(baudrate=BAUD, timeout=0.05, write_timeout=0.2)
        # Keep the board out of reset when the serial port is opened.
        self.port.dtr = True
        self.port.rts = False
        self.port.port = device
        try:
            self.port.open()
        except (OSError, termios.error) as error:
            raise serial.SerialException(str(error)) from error
        self.buffer = bytearray()
        self.status = None
        self.direction = None

    def send(self, kind, payload=b""):
        try:
            self.port.write(HEADER.pack(MAGIC, kind, len(payload)) + payload)
        except (OSError, termios.error) as error:
            raise serial.SerialException(str(error)) from error

    async def frames(self):
        while True:
            self.buffer.extend(await asyncio.to_thread(self._read))
            while len(self.buffer) >= HEADER.size:
                offset = self.buffer.find(MAGIC)
                if offset < 0:
                    del self.buffer[:-(len(MAGIC) - 1)]
                    break
                del self.buffer[:offset]
                if len(self.buffer) < HEADER.size:
                    break
                _, kind, size = HEADER.unpack_from(self.buffer)
                if size > MAX_PAYLOAD:
                    del self.buffer[0]
                    continue
                end = HEADER.size + size
                if len(self.buffer) < end:
                    break
                payload = bytes(self.buffer[HEADER.size:end])
                del self.buffer[:end]
                if kind == STATUS and len(payload) == 1:
                    self._report_status(payload[0])
                elif kind == RING:
                    self.direction = "incoming"
                    print("收到手机来电", flush=True)
                elif kind == NOTICE:
                    print(f"[板端] {payload.decode(errors='replace')}", flush=True)
                elif kind == BONDS:
                    count = payload[0] if payload else 0
                    entries = []
                    for index in range(count):
                        start = 1 + index * 6
                        if start + 6 <= len(payload):
                            entries.append(":".join(f"{byte:02X}" for byte in payload[start:start + 6]))
                    if entries:
                        print("已配对设备：", flush=True)
                        for index, address in enumerate(entries, 1):
                            print(f"  {index}. {address}", flush=True)
                    else:
                        print("当前没有已配对设备", flush=True)
                elif kind == STOP:
                    self.direction = None
                yield kind, payload

    def _read(self):
        try:
            return self.port.read(min(4096, self.port.in_waiting or 1))
        except (OSError, termios.error) as error:
            raise serial.SerialException(str(error)) from error

    def _report_status(self, status):
        if status == self.status:
            return
        self.status = status
        paired = "HFP 已连接" if status & 1 else "等待手机连接 LyraT Phone Assistant"
        armed = "自动接听已启用" if status & 2 else "自动接听关闭"
        if (status & 6) == 6:
            armed = "拨出音频检测已启用" if status & 8 else "板上单次回声测试已启用"
        print(f"{paired}，{armed}", flush=True)

    async def heartbeat(self, armed):
        while True:
            self.send(ARM, bytes([armed]))
            await asyncio.sleep(0.35)


class RealtimeCall:
    def __init__(self, link, websocket, greet=True, greet_instruction=None, outbound_greet_instruction=None):
        self.link = link
        self.websocket = websocket
        self.greet = greet
        self.inbound_greet_instruction = greet_instruction or "现在用一句简短的中文开场白介绍你是 AI 电话助手，并询问来意。"
        self.outbound_greet_instruction = outbound_greet_instruction or "现在用一句简短的中文说明你是 AI 电话助手，并询问对方能否听到。"
        self.greet_instruction = self.inbound_greet_instruction
        self.rate = 0
        self.hangup_pending = False
        self.play_deadline = 0.0
        self.next_play_time = 0.0
        self.to_model_state = None
        self.to_phone_state = None
        self.playback = bytearray()
        self.generating = False

    async def send(self, event_type, **fields):
        await self.websocket.send(json.dumps({"type": event_type, **fields}))

    async def prepare(self, voice, instructions=INSTRUCTIONS):
        await self.send(
            "session.update",
            session={
                "type": "realtime",
                "output_modalities": ["audio"],
                "instructions": instructions,
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": MODEL_RATE},
                        "turn_detection": {"type": "server_vad", "interrupt_response": False},
                    },
                    "output": {
                        "format": {"type": "audio/pcm", "rate": MODEL_RATE},
                        "voice": voice,
                    },
                },
                "tools": [
                    {
                        "type": "function",
                        "name": "hangup_call",
                        "description": HANGUP_TOOL["function"]["description"],
                        "parameters": HANGUP_TOOL["function"]["parameters"],
                    }
                ],
                "tool_choice": "auto",
            },
        )
        async with asyncio.timeout(15):
            async for raw in self.websocket:
                event = json.loads(raw)
                self.check_api_error(event)
                if event["type"] == "session.updated":
                    return
        raise RuntimeError("实时语音连接在初始化时关闭")

    @staticmethod
    def check_api_error(event):
        if event["type"] == "error":
            raise RuntimeError(f"实时语音 API 错误：{event['error']['message']}")
        if event["type"] == "response.done" and event["response"]["status"] == "failed":
            reason = event["response"].get("status_details") or {}
            error = reason.get("error") or {}
            raise RuntimeError(f"实时语音回复失败：{error.get('message', '未知原因')}")

    async def read_phone(self, frames):
        async for kind, payload in frames:
            if kind == START and len(payload) == 2 and not self.rate:
                self.rate, = struct.unpack("<H", payload)
                if self.rate not in (8000, 16000):
                    raise RuntimeError(f"开发板返回了未知采样率：{self.rate}")
                print(f"通话已接通，HFP {self.rate // 1000} kHz", flush=True)
                self.generating = self.greet
                self.greet_instruction = (
                    self.outbound_greet_instruction
                    if getattr(self.link, "direction", None) == "outbound"
                    else self.inbound_greet_instruction
                )
                if self.greet:
                    await self.send(
                        "response.create",
                        response={"instructions": self.greet_instruction},
                    )
            elif kind == STOP and self.rate:
                print("通话音频已断开", flush=True)
                return
            elif kind == CAPTURE and self.rate and not self.generating and not self.playback:
                pcm, self.to_model_state = audioop.ratecv(
                    payload, 2, 1, self.rate, MODEL_RATE, self.to_model_state
                )
                if pcm:
                    await self.send("input_audio_buffer.append", audio=base64.b64encode(pcm).decode())

    async def read_model(self):
        async for raw in self.websocket:
            event = json.loads(raw)
            self.check_api_error(event)
            if event["type"] == "response.created":
                self.generating = True
            elif event["type"] == "response.output_audio.delta" and self.rate:
                pcm = base64.b64decode(event["delta"])
                audio, self.to_phone_state = audioop.ratecv(
                    pcm, 2, 1, MODEL_RATE, self.rate, self.to_phone_state
                )
                self.playback.extend(audio)
            elif event["type"] == "response.output_item.done":
                item = event.get("item") or {}
                if item.get("type") == "function_call" and item.get("name") == "hangup_call":
                    self.hangup_pending = True
            elif event["type"] == "response.function_call_arguments.done":
                if event.get("name") == "hangup_call":
                    self.hangup_pending = True
            elif event["type"] == "response.done":
                self.generating = False
        raise RuntimeError("实时语音连接已关闭")

    async def play_model(self):
        while True:
            now = time.monotonic()
            if self.rate and self.playback:
                size = self.rate // 50 * 2  # 20 ms of PCM16 at the negotiated HFP rate.
                if self.play_deadline < now:
                    self.play_deadline = now
                lead = self.play_deadline - now
                if lead < 0.25 and (lead < 0.06 or now >= self.next_play_time):
                    chunk = bytes(self.playback[:size])
                    del self.playback[:size]
                    if len(chunk) % 2:
                        chunk = chunk[:-1]
                    if chunk:
                        self.link.send(PLAY, chunk)
                        # Allow a short initial burst to absorb serial latency,
                        # then stay below the 460800-bps UART limit (~46 KB/s)
                        # so the ESP32 receive buffer does not overflow.
                        self.next_play_time = now + (0.015 if self.rate == 16000 else 0.008)
                    self.play_deadline += 0.02
            if self.hangup_pending and not self.generating and not self.playback:
                self.hangup_pending = False
                await asyncio.sleep(0.8)
                self.link.send(HANGUP)
                log("已请求挂断电话")
            await asyncio.sleep(0.005)


class TtsSession:
    """Reusable streaming TTS connection across turns; client sends clause chunks."""

    def __init__(self, call, key, model, voice, rate):
        self.call = call
        self.key = key
        self.model = model
        self.voice = voice
        self.rate = rate
        self.websocket = None
        self.reader = None
        self.ready = False
        self.error = None
        self.sent_chunks = 0
        self.finished_chunks = 0
        self.done = asyncio.Event()

    async def open(self):
        self.websocket = await connect(
            MINIMAX_TTS_URL,
            additional_headers={"Authorization": f"Bearer {self.key}"},
            max_size=None,
        )
        hello = json.loads(await self.websocket.recv())
        if hello.get("event") != "connected_success":
            raise RuntimeError(f"语音合成连接失败：{hello}")
        await self.websocket.send(
            json.dumps(
                {
                    "event": "task_start",
                    "model": self.model,
                    "voice_setting": {"voice_id": self.voice, "speed": 1, "vol": 1, "pitch": 0},
                    "audio_setting": {
                        "sample_rate": self.rate,
                        "bitrate": 128000,
                        "format": "pcm",
                        "channel": 1,
                    },
                }
            )
        )
        reply = json.loads(await self.websocket.recv())
        base = reply.get("base_resp") or {}
        if reply.get("event") != "task_started" or base.get("status_code", 0) != 0:
            raise RuntimeError(f"语音合成启动失败：{reply}")
        self.ready = True
        self.error = None
        self.sent_chunks = 0
        self.finished_chunks = 0
        self.done.clear()
        self.reader = asyncio.create_task(self._read())

    async def send_text(self, text):
        await self.websocket.send(json.dumps({"event": "task_continue", "text": text}))
        self.sent_chunks += 1
        self.done.clear()

    async def _read(self):
        try:
            while True:
                message = json.loads(await self.websocket.recv())
                event = message.get("event")
                base = message.get("base_resp") or {}
                if event == "task_failed" or base.get("status_code", 0) != 0:
                    self.error = RuntimeError(f"语音合成失败：{message}")
                    self.done.set()
                    return
                data = message.get("data")
                if isinstance(data, dict) and data.get("audio"):
                    pcm = bytes.fromhex(data["audio"])
                    if pcm:
                        if self.call.tts_first_at is None and self.call.turn_started is not None:
                            self.call.tts_first_at = time.monotonic()
                        self.call.playback.extend(pcm)
                if message.get("is_final"):
                    self.finished_chunks += 1
                    self.done.set()
        except Exception as error:
            self.error = error
            self.done.set()

    async def flush(self):
        if not self.ready:
            return
        deadline = time.monotonic() + 30
        while self.finished_chunks < self.sent_chunks:
            if self.error:
                raise self.error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("语音合成超时")
            self.done.clear()
            if self.finished_chunks >= self.sent_chunks:
                break
            try:
                await asyncio.wait_for(self.done.wait(), timeout=remaining)
            except asyncio.TimeoutError as error:
                raise RuntimeError("语音合成超时") from error
        if self.error:
            raise self.error

    async def close(self):
        self.ready = False
        if self.reader:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
            self.reader = None
        if self.websocket:
            with suppress(Exception):
                await self.websocket.close()
            self.websocket = None


class BailianTtsSession:
    """Reusable Qwen-TTS realtime session; each clause is committed as one response."""

    def __init__(self, call, key, model, voice, rate):
        self.call = call
        self.key = key
        self.model = model
        self.voice = voice
        self.rate = rate
        self.websocket = None
        self.reader = None
        self.ready = False
        self.error = None
        self.sent_chunks = 0
        self.finished_chunks = 0
        self.done = asyncio.Event()

    @staticmethod
    def _event(event_type, **fields):
        return json.dumps({"event_id": f"event_{uuid.uuid4().hex}", "type": event_type, **fields})

    async def _expect(self, event_type):
        while True:
            raw = await self.websocket.recv()
            if isinstance(raw, bytes):
                continue
            message = json.loads(raw)
            if message.get("type") == "error":
                raise RuntimeError(f"语音合成失败：{message.get('error') or message}")
            if message.get("type") == event_type:
                return message

    async def open(self):
        url = f"{BAILIAN_TTS_URL}?{urlencode({'model': self.model})}"
        self.websocket = await connect(
            url,
            additional_headers={"Authorization": f"Bearer {self.key}"},
            max_size=None,
        )
        try:
            async with asyncio.timeout(15):
                await self._expect("session.created")
                await self.websocket.send(
                    self._event(
                        "session.update",
                        session={
                            "mode": "commit",
                            "voice": self.voice,
                            "language_type": "Auto",
                            "response_format": "pcm",
                            "sample_rate": self.rate,
                        },
                    )
                )
                await self._expect("session.updated")
        except Exception:
            with suppress(Exception):
                await self.websocket.close()
            self.websocket = None
            raise
        self.ready = True
        self.error = None
        self.sent_chunks = 0
        self.finished_chunks = 0
        self.done.clear()
        self.reader = asyncio.create_task(self._read())

    async def send_text(self, text):
        await self.websocket.send(self._event("input_text_buffer.append", text=text))
        await self.websocket.send(self._event("input_text_buffer.commit"))
        self.sent_chunks += 1
        self.done.clear()

    async def _read(self):
        try:
            while True:
                raw = await self.websocket.recv()
                if isinstance(raw, bytes):
                    pcm = raw
                else:
                    message = json.loads(raw)
                    event = message.get("type")
                    if event == "error":
                        self.error = RuntimeError(f"语音合成失败：{message.get('error') or message}")
                        self.done.set()
                        return
                    if event == "response.audio.delta":
                        pcm = base64.b64decode(message.get("delta") or "")
                    elif event == "response.done":
                        response = message.get("response") or {}
                        if response.get("status") == "failed":
                            self.error = RuntimeError(f"语音合成失败：{response}")
                            self.done.set()
                            return
                        self.finished_chunks += 1
                        self.done.set()
                        continue
                    else:
                        continue
                if pcm:
                    if self.call.tts_first_at is None and self.call.turn_started is not None:
                        self.call.tts_first_at = time.monotonic()
                    self.call.playback.extend(pcm)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.error = error
            self.done.set()

    async def flush(self):
        if not self.ready:
            return
        deadline = time.monotonic() + 30
        while self.finished_chunks < self.sent_chunks:
            if self.error:
                raise self.error
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("语音合成超时")
            self.done.clear()
            if self.finished_chunks >= self.sent_chunks:
                break
            try:
                await asyncio.wait_for(self.done.wait(), timeout=remaining)
            except asyncio.TimeoutError as error:
                raise RuntimeError("语音合成超时") from error
        if self.error:
            raise self.error

    async def close(self):
        self.ready = False
        if self.websocket:
            with suppress(Exception):
                await self.websocket.send(self._event("session.finish"))
        if self.reader:
            self.reader.cancel()
            with suppress(asyncio.CancelledError):
                await self.reader
            self.reader = None
        if self.websocket:
            with suppress(Exception):
                await self.websocket.close()
            self.websocket = None


def resolve_sensevoice_paths(model=None, tokens=None):
    def resolve(explicit, env_name, defaults, label):
        candidates = []
        if explicit:
            candidates.append(explicit)
        env_value = os.getenv(env_name)
        if env_value:
            candidates.append(env_value)
        candidates.extend(defaults)
        for candidate in candidates:
            path = os.path.abspath(os.path.expanduser(candidate))
            if os.path.isfile(path):
                return path
        raise RuntimeError(f"找不到 SenseVoice {label}，请用参数或环境变量 {env_name} 指定")

    return (
        resolve(model, "SENSEVOICE_MODEL", SENSEVOICE_MODEL_PATHS, "模型文件"),
        resolve(tokens, "SENSEVOICE_TOKENS", SENSEVOICE_TOKENS_PATHS, "tokens.txt"),
    )


class LocalSenseVoiceAsr:
    def __init__(self, model_path, tokens_path, num_threads=4):
        self.model_path = model_path
        self.tokens_path = tokens_path
        self.num_threads = num_threads
        self.recognizer = None
        self.recognizer_en = None

    def _create(self, language):
        import sherpa_onnx
        return sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=self.model_path,
            tokens=self.tokens_path,
            num_threads=self.num_threads,
            use_itn=True,
            language=language,
        )

    async def start(self):
        try:
            import sherpa_onnx  # noqa: F401
        except ImportError as error:
            raise RuntimeError("未安装 sherpa-onnx，请先安装：pip install sherpa-onnx") from error
        loop = asyncio.get_running_loop()
        self.recognizer = await loop.run_in_executor(None, self._create, "auto")

    @staticmethod
    def _decode(recognizer, samples, rate):
        stream = recognizer.create_stream()
        stream.accept_waveform(rate, samples)
        recognizer.decode_stream(stream)
        return stream.result

    async def transcribe(self, pcm, rate):
        if self.recognizer is None:
            raise RuntimeError("本地 ASR 尚未启动")
        import array
        if rate == 8000:
            pcm, _ = audioop.ratecv(pcm, 2, 1, 8000, 16000, None)
            rate = 16000
        samples = array.array("h")
        samples.frombytes(pcm)
        result = self._decode(self.recognizer, samples, rate)
        text = (result.text or "").strip()
        if not any(char.isalnum() for char in text):
            return ""
        # SenseVoice 对很短的英文词（如 Hey / Okay）有时按中文解码，重试一次英文。
        has_cjk = any("\u4e00" <= char <= "\u9fff" for char in text)
        letters = sum(char.isalpha() for char in text)
        if not has_cjk and 0 < letters <= 4:
            with suppress(Exception):
                if self.recognizer_en is None:
                    loop = asyncio.get_running_loop()
                    self.recognizer_en = await loop.run_in_executor(None, self._create, "en")
                retry = self._decode(self.recognizer_en, samples, rate)
                retry_text = (retry.text or "").strip()
                if retry_text and any(char.isalnum() for char in retry_text):
                    text = retry_text
        if not any(char.isalnum() for char in text):
            return ""
        return text

    async def close(self):
        self.recognizer = None
        self.recognizer_en = None


class SpeculativeLlm:
    """An LLM request started before VAD endpoint so its latency overlaps silence wait."""

    def __init__(self, call, user_text, messages):
        self.call = call
        self.user_text = user_text
        self.events = asyncio.Queue()
        self.task = asyncio.create_task(self._produce(messages))

    async def _produce(self, messages):
        try:
            async for kind, value in self.call.stream_llm(messages=messages):
                self.events.put_nowait((kind, value))
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.events.put_nowait(("error", error))
        finally:
            self.events.put_nowait(None)

    async def stream(self):
        while True:
            item = await self.events.get()
            if item is None:
                return
            if item[0] == "error":
                raise item[1]
            yield item

    def cancel(self):
        if self.task is not None and not self.task.done():
            self.task.cancel()


class MiniMaxCall:
    provider_name = "MiniMax"

    def __init__(self, link, key, model, voice, tts_model, asr_model, greet=True, record_dir=None, instructions=INSTRUCTIONS, greeting=GREETING, outbound_instructions=None, outbound_greeting=None, silence_ms=VAD_SILENCE_MS, local_asr=None):
        self.link = link
        self.key = key
        self.model = model
        self.voice = voice
        self.tts_model = tts_model
        self.asr_model = asr_model
        self.local_asr = local_asr
        self.greet = greet
        self.record_dir = record_dir
        self.silence_threshold = silence_ms
        self.tts_session = None
        self.turn_started = None
        self.first_audio_logged = True
        self.asr_done_at = None
        self.llm_first_at = None
        self.tts_first_at = None
        self.speculative_asr = None
        self.speculative_llm = None
        self.clarify_attempts = 0
        self.inbound_instructions = instructions
        self.inbound_greeting = greeting
        self.outbound_instructions = outbound_instructions or instructions
        self.outbound_greeting = outbound_greeting or greeting
        self.instructions = instructions
        self.greeting = greeting
        self.call_stamp = None
        self.downlink = bytearray()
        self.uplink = bytearray()
        self.played_bytes = 0
        self.rate = 0
        self.playback = bytearray()
        self.generating = False
        self.stopped = False
        self.hangup_after_turn = False
        self.play_deadline = 0.0
        self.next_play_time = 0.0
        self.history = [{"role": "system", "content": instructions}]
        self.vad = webrtcvad.Vad(2)
        self.inbuf = bytearray()
        self.pre_roll = deque(maxlen=10)
        self.utterance = bytearray()
        self.speech_started = False
        self.silence_ms = 0
        self.speech_ms = 0
        self.ignore_until = 0.0
        self.tasks = set()
        self.client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))

    async def close(self):
        self.stopped = True
        self.cancel_speculation()
        for task in list(self.tasks):
            task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.tts_session:
            await self.tts_session.close()
            self.tts_session = None
        await self.client.aclose()

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def cancel_speculation(self):
        task = self.speculative_asr
        self.speculative_asr = None
        if task is not None and not task.done():
            task.cancel()
        if self.speculative_llm is not None:
            self.speculative_llm.cancel()
            self.speculative_llm = None

    def reset_vad(self):
        self.cancel_speculation()
        self.inbuf.clear()
        self.pre_roll.clear()
        self.utterance.clear()
        self.speech_started = False
        self.silence_ms = 0
        self.speech_ms = 0

    async def read_phone(self, frames):
        async for kind, payload in frames:
            if kind == START and len(payload) == 2 and not self.rate:
                self.rate, = struct.unpack("<H", payload)
                if self.rate not in (8000, 16000):
                    raise RuntimeError(f"开发板返回了未知采样率：{self.rate}")
                self.call_stamp = time.strftime("%Y%m%d-%H%M%S")
                log(f"通话已接通，HFP {self.rate // 1000} kHz")
                if getattr(self.link, "direction", None) == "outbound":
                    self.instructions = self.outbound_instructions
                    self.greeting = self.outbound_greeting
                else:
                    self.instructions = self.inbound_instructions
                    self.greeting = self.inbound_greeting
                self.history = [{"role": "system", "content": self.instructions}]
                self.hangup_after_turn = False
                self.clarify_attempts = 0
                self.reset_vad()
                if self.greet:
                    self.generating = True
                    self.spawn(self._greet_turn())
            elif kind == STOP and self.rate:
                log("通话音频已断开")
                if self.record_dir and self.call_stamp:
                    directory = os.path.abspath(self.record_dir)
                    os.makedirs(directory, exist_ok=True)
                    write_wav(os.path.join(directory, f"call-{self.call_stamp}-down.wav"), bytes(self.downlink), self.rate)
                    write_wav(os.path.join(directory, f"call-{self.call_stamp}-up.wav"), bytes(self.uplink), self.rate)
                    log(f"已保存通话录音到 {directory}")
                self.stopped = True
                self.cancel_speculation()
                self.playback.clear()
                return
            elif kind == CAPTURE and self.rate:
                if self.record_dir:
                    self.downlink.extend(payload)
                if self.generating or time.monotonic() < self.ignore_until:
                    continue
                self._feed(payload)

    def _feed(self, payload):
        self.inbuf.extend(payload)
        frame_bytes = self.rate // 50 * 2
        while len(self.inbuf) >= frame_bytes:
            frame = bytes(self.inbuf[:frame_bytes])
            del self.inbuf[:frame_bytes]
            if self.generating:
                self.reset_vad()
                return
            speech = self.vad.is_speech(frame, self.rate)
            if speech:
                if self.speculative_asr is not None:
                    self.cancel_speculation()
                if not self.speech_started:
                    self.speech_started = True
                    self.utterance = bytearray()
                    for previous in self.pre_roll:
                        self.utterance.extend(previous)
                    self.silence_ms = 0
                    self.speech_ms = 0
                self.utterance.extend(frame)
                self.speech_ms += 20
                self.silence_ms = 0
                if len(self.utterance) >= self.rate * 2 * VAD_MAX_UTTERANCE_MS // 1000:
                    self._finish_utterance()
            elif self.speech_started:
                self.utterance.extend(frame)
                self.silence_ms += 20
                speculate_at = max(100, self.silence_threshold - 200)
                if (
                    self.speculative_asr is None
                    and self.speech_ms >= VAD_MIN_SPEECH_MS
                    and self.silence_ms >= speculate_at
                    and not self.stopped
                ):
                    pcm = self._utterance_pcm()
                    task = asyncio.create_task(self.transcribe(pcm))
                    task.add_done_callback(
                        lambda done: None if done.cancelled() else done.exception()
                    )
                    self.speculative_asr = task
                if (
                    self.speculative_asr is not None
                    and self.speculative_llm is None
                    and self.speculative_asr.done()
                    and not self.speculative_asr.cancelled()
                    and not self.stopped
                ):
                    text = None
                    with suppress(Exception):
                        text = self.speculative_asr.result()
                    if text and self.silence_ms >= speculate_at:
                        messages = self.history + [{"role": "user", "content": text}]
                        self.speculative_llm = SpeculativeLlm(self, text, messages)
                if self.silence_ms >= self.silence_threshold:
                    self._finish_utterance()
            else:
                self.pre_roll.append(frame)

    def _utterance_pcm(self):
        trailing = self.silence_ms
        if trailing > 200:
            trim_ms = ((trailing - 200) // 20) * 20
            trim_bytes = trim_ms * self.rate * 2 // 1000
            return bytes(self.utterance[:-trim_bytes]) if trim_bytes else bytes(self.utterance)
        return bytes(self.utterance)

    def _finish_utterance(self):
        pcm = self._utterance_pcm()
        enough = self.speech_ms >= VAD_MIN_SPEECH_MS
        asr_task = self.speculative_asr
        llm_spec = self.speculative_llm
        self.speculative_asr = None
        self.speculative_llm = None
        self.reset_vad()
        if enough and not self.stopped:
            self.turn_started = time.monotonic()
            self.first_audio_logged = False
            self.asr_done_at = None
            self.llm_first_at = None
            self.tts_first_at = None
            self.generating = True
            self.spawn(self._turn(pcm, asr_task, llm_spec))
        elif llm_spec is not None:
            llm_spec.cancel()

    async def _turn(self, pcm, asr_task=None, llm_spec=None):
        before = self.played_bytes
        try:
            if asr_task is not None:
                text = await asr_task
            else:
                text = await self.transcribe(pcm)
            self.asr_done_at = time.monotonic()
            if not text:
                if llm_spec is not None:
                    llm_spec.cancel()
                log("（未识别到语音）")
                await self._clarify_unheard()
                return
            self.clarify_attempts = 0
            log(f"对方：{text}")
            if llm_spec is not None and llm_spec.user_text != text:
                llm_spec.cancel()
                llm_spec = None
            await self.respond(text, llm_spec)
        except Exception as error:
            log(f"{self.provider_name} 处理失败：{error}")
        finally:
            await self._finish_turn(before)

    async def _clarify_unheard(self):
        if self.stopped:
            return
        if self.clarify_attempts >= MAX_CLARIFY_ATTEMPTS:
            log("连续未识别到语音，不再追问")
            return
        self.clarify_attempts += 1
        await self.speak_text(CLARIFY_REPLY)
        log(f"助手：{CLARIFY_REPLY}")
        self.history.append({"role": "assistant", "content": CLARIFY_REPLY})
        self.history = [self.history[0]] + self.history[1:][-12:]

    async def _greet_turn(self):
        before = self.played_bytes
        try:
            await self.speak_text(self.greeting)
            self.history.append({"role": "assistant", "content": self.greeting})
            log(f"助手：{self.greeting}")
        except Exception as error:
            log(f"{self.provider_name} 开场白失败：{error}")
        finally:
            await self._finish_turn(before)

    async def _finish_turn(self, before):
        while self.playback and not self.stopped:
            await asyncio.sleep(0.02)
        played = self.played_bytes - before
        if played:
            log(f"已回传上行语音 {played} 字节")
        if self.hangup_after_turn and not self.stopped:
            self.hangup_after_turn = False
            await asyncio.sleep(0.8)
            if not self.stopped:
                self.link.send(HANGUP)
                log("已请求挂断电话")
        self.generating = False
        self.ignore_until = time.monotonic() + 0.1
        self.reset_vad()

    async def transcribe(self, pcm):
        if self.local_asr is not None:
            return await self.local_asr.transcribe(pcm, self.rate)
        return await self.transcribe_remote(pcm)

    @staticmethod
    def _wav_16k(pcm):
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(pcm)
        return buffer.getvalue()

    async def transcribe_remote(self, pcm):
        if self.rate == 8000:
            pcm, _ = audioop.ratecv(pcm, 2, 1, 8000, 16000, None)
        response = await self.client.post(
            f"{MINIMAX_BASE}/speech_to_text",
            headers={"Authorization": f"Bearer {self.key}"},
            data={"model": self.asr_model},
            files={"file": ("turn.wav", self._wav_16k(pcm), "audio/wav")},
        )
        if response.status_code != 200:
            raise RuntimeError(f"语音识别 HTTP {response.status_code}：{response.text[:200]}")
        result = response.json()
        base = result.get("base_resp") or {}
        if base.get("status_code", 0) != 0:
            raise RuntimeError(f"语音识别错误：{base.get('status_msg')}")
        return (result.get("text") or "").strip()

    async def prewarm(self):
        with suppress(Exception):
            await self.client.get(
                f"{MINIMAX_BASE}/models",
                headers={"Authorization": f"Bearer {self.key}"},
            )

    async def stream_llm(self, messages=None):
        body = {
            "model": self.model,
            "messages": messages if messages is not None else self.history,
            "stream": True,
            "max_tokens": 300,
            "temperature": 0.7,
            "tools": [HANGUP_TOOL],
            "tool_choice": "auto",
        }
        if self.model == "DeepSeek-Flash":
            body["thinking"] = {"type": "disabled"}
        else:
            body["reasoning_effort"] = "low"
        headers = {"Authorization": f"Bearer {self.key}"}
        async with self.client.stream(
            "POST", f"{MINIMAX_BASE}/chat/completions", headers=headers, json=body
        ) as response:
            if response.status_code != 200:
                detail = await response.aread()
                raise RuntimeError(f"语言模型 HTTP {response.status_code}：{detail[:200]!r}")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                if not data:
                    continue
                event = json.loads(data)
                base = event.get("base_resp") or {}
                if base.get("status_code", 0) != 0:
                    raise RuntimeError(f"语言模型错误：{base.get('status_msg')}")
                choices = event.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    yield "content", content
                for call in delta.get("tool_calls") or []:
                    name = (call.get("function") or {}).get("name")
                    if name:
                        yield "tool", name

    async def ensure_tts(self):
        if self.tts_session is None or not self.tts_session.ready or self.tts_session.error:
            if self.tts_session:
                await self.tts_session.close()
            session = TtsSession(self, self.key, self.tts_model, self.voice, self.rate)
            await session.open()
            self.tts_session = session
        return self.tts_session

    async def speak_text(self, text):
        session = await self.ensure_tts()
        await session.send_text(text)
        await session.flush()

    async def respond(self, user_text, speculative=None):
        self.history.append({"role": "user", "content": user_text})
        self.hangup_after_turn = False
        session = None
        pending = ""
        reply = ""
        hangup = False

        async def flush_text(force=False):
            nonlocal pending, session
            while pending:
                pending = pending.lstrip("，,、：:。！？!?；;\n ")
                if not pending:
                    break
                cut = -1
                for index, char in enumerate(pending):
                    if char in "。！？!?；;\n":
                        cut = index + 1
                        break
                # 避免把“好的，”这类很短的逗号片段单独送去合成，减少
                # TTS 分段拼接处的停顿和杂音。
                if cut < 0 and len(pending) >= 8:
                    for index, char in enumerate(pending):
                        if char in "，,、：:" and index + 1 >= 7:
                            cut = index + 1
                            break
                if cut < 0 and len(pending) >= 32:
                    last = -1
                    for index in range(len(pending) - 1, -1, -1):
                        if pending[index] in "，,、：:":
                            last = index
                            break
                    cut = last + 1 if last >= 0 else len(pending)
                if cut < 0:
                    if force and pending:
                        cut = len(pending)
                    else:
                        break
                chunk = pending[:cut].strip()
                pending = pending[cut:]
                if not chunk:
                    continue
                if session is None:
                    session = await self.ensure_tts()
                await session.send_text(chunk)

        async def event_stream():
            if speculative is not None:
                async for item in speculative.stream():
                    yield item
            else:
                async for item in self.stream_llm():
                    yield item

        async for kind, value in event_stream():
            if kind == "tool":
                if value == "hangup_call":
                    hangup = True
                continue
            delta = value
            if self.llm_first_at is None:
                self.llm_first_at = time.monotonic()
            reply += delta
            pending += delta
            await flush_text()
        if hangup and not reply.strip():
            reply = "好的，再见。"
            pending += reply
        await flush_text(force=True)
        if session:
            await session.flush()
        reply = reply.strip()
        if reply:
            log(f"助手：{reply}")
            self.history.append({"role": "assistant", "content": reply})
            self.history = [self.history[0]] + self.history[1:][-12:]
        self.hangup_after_turn = hangup

    async def play_model(self):
        while not self.stopped:
            now = time.monotonic()
            if self.rate and self.playback:
                size = self.rate // 50 * 2
                if self.play_deadline < now:
                    self.play_deadline = now
                lead = self.play_deadline - now
                if lead < 0.25 and (lead < 0.06 or now >= self.next_play_time):
                    chunk = bytes(self.playback[:size])
                    del self.playback[:size]
                    if len(chunk) % 2:
                        chunk = chunk[:-1]
                    if chunk:
                        self.link.send(PLAY, chunk)
                        # Allow a short initial burst to absorb serial latency,
                        # then stay below the 460800-bps UART limit (~46 KB/s)
                        # so the ESP32 receive buffer does not overflow.
                        self.next_play_time = now + (0.015 if self.rate == 16000 else 0.008)
                        if not self.first_audio_logged and self.turn_started is not None:
                            self.first_audio_logged = True
                            sent_at = time.monotonic()
                            stages = []
                            for label, stamp in (
                                ("ASR完成", self.asr_done_at),
                                ("LLM首字", self.llm_first_at),
                                ("TTS首包", self.tts_first_at),
                            ):
                                if stamp is not None:
                                    stages.append(f"{label} {int((stamp - self.turn_started) * 1000)} ms")
                            detail = f"（{'，'.join(stages)}）" if stages else ""
                            log(f"首段语音回传耗时 {int((sent_at - self.turn_started) * 1000)} ms{detail}")
                        self.played_bytes += len(chunk)
                        if self.record_dir:
                            self.uplink.extend(chunk)
                    self.play_deadline += 0.02
            await asyncio.sleep(0.005)


class BailianCall(MiniMaxCall):
    provider_name = "阿里云百炼"

    async def transcribe_remote(self, pcm):
        if self.rate == 8000:
            pcm, _ = audioop.ratecv(pcm, 2, 1, 8000, 16000, None)
        data = "data:audio/wav;base64," + base64.b64encode(self._wav_16k(pcm)).decode()
        body = {
            "model": self.asr_model,
            "messages": [
                {
                    "role": "user",
                    "content": [{"type": "input_audio", "input_audio": {"data": data}}],
                }
            ],
            "stream": False,
            "asr_options": {"enable_itn": True},
        }
        response = await self.client.post(
            f"{BAILIAN_BASE}/chat/completions",
            headers={"Authorization": f"Bearer {self.key}"},
            json=body,
        )
        if response.status_code != 200:
            raise RuntimeError(f"语音识别 HTTP {response.status_code}：{response.text[:200]}")
        result = response.json()
        if result.get("error"):
            error = result["error"]
            raise RuntimeError(f"语音识别错误：{error.get('message') if isinstance(error, dict) else error}")
        choices = result.get("choices") or []
        if not choices:
            return ""
        return (choices[0].get("message", {}).get("content") or "").strip()

    async def prewarm(self):
        with suppress(Exception):
            await self.client.get(
                f"{BAILIAN_BASE}/models",
                headers={"Authorization": f"Bearer {self.key}"},
            )

    async def stream_llm(self, messages=None):
        body = {
            "model": self.model,
            "messages": messages if messages is not None else self.history,
            "stream": True,
            "max_tokens": 300,
            "temperature": 0.7,
            "tools": [HANGUP_TOOL],
            "tool_choice": "auto",
            "enable_thinking": False,
        }
        headers = {"Authorization": f"Bearer {self.key}"}
        async with self.client.stream(
            "POST", f"{BAILIAN_BASE}/chat/completions", headers=headers, json=body
        ) as response:
            if response.status_code != 200:
                detail = await response.aread()
                raise RuntimeError(f"语言模型 HTTP {response.status_code}：{detail[:200]!r}")
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                if not data:
                    continue
                event = json.loads(data)
                error = event.get("error")
                if error:
                    raise RuntimeError(
                        f"语言模型错误：{error.get('message') if isinstance(error, dict) else error}"
                    )
                choices = event.get("choices") or []
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                content = delta.get("content")
                if content:
                    yield "content", content
                for call in delta.get("tool_calls") or []:
                    name = (call.get("function") or {}).get("name")
                    if name:
                        yield "tool", name

    async def ensure_tts(self):
        if self.tts_session is None or not self.tts_session.ready or self.tts_session.error:
            if self.tts_session:
                await self.tts_session.close()
            session = BailianTtsSession(self, self.key, self.tts_model, self.voice, self.rate)
            await session.open()
            self.tts_session = session
        return self.tts_session


async def run_until_first(*operations):
    tasks = [asyncio.create_task(operation) for operation in operations]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def diagnostics(link, mode):
    board_test = mode in (BOARD_ECHO, BOARD_LISTEN)

    async def check():
        received_audio = False
        async for kind, payload in link.frames():
            if mode == HOST_AUDIO and kind == CAPTURE:
                link.send(PLAY, payload)
                if not received_audio:
                    print("收到通话音频，已送回开发板", flush=True)
                    received_audio = True
            elif mode != DISABLED and kind == START and len(payload) == 2:
                received_audio = False
                rate, = struct.unpack("<H", payload)
                print(f"通话已接通，HFP {rate // 1000} kHz", flush=True)
            elif mode == BOARD_ECHO and kind == BOARD_AUDIO:
                print("开发板收到通话音频并开始回传", flush=True)
            elif mode == BOARD_LISTEN and kind == BOARD_AUDIO:
                print("开发板检测到拨出通话的下行音频", flush=True)
            elif board_test and kind == STATUS and len(payload) == 1 and (payload[0] & 6) == 4:
                print("板上通话测试已结束", flush=True)
                return
            elif mode != DISABLED and kind == STOP:
                print("通话音频已断开", flush=True)
                if board_test:
                    return

    await run_until_first(link.heartbeat(mode), check())


async def manage_bonds(link, clear):
    async def sender():
        while True:
            if clear:
                link.send(ARM, b"\0")
                link.send(CLEAR_BONDS)
            else:
                link.send(LIST_BONDS)
            await asyncio.sleep(0.5)

    sender_task = asyncio.create_task(sender())
    try:
        async with asyncio.timeout(5):
            async for kind, payload in link.frames():
                if clear and kind == NOTICE and payload.startswith(b"BONDS_CLEARED"):
                    await asyncio.sleep(0.5)
                    return
                if not clear and kind == BONDS:
                    return
    except TimeoutError:
        print("开发板未响应配对查询", flush=True)
    finally:
        sender_task.cancel()
        with suppress(asyncio.CancelledError):
            await sender_task


async def dump_board_log(link):
    async def sender():
        while True:
            link.send(DUMP_LOG)
            await asyncio.sleep(0.5)

    sender_task = asyncio.create_task(sender())
    data = bytearray()
    dropped = 0
    try:
        async with asyncio.timeout(5):
            async for kind, payload in link.frames():
                if kind == LOG:
                    data.extend(payload)
                elif kind == LOG_END:
                    if len(payload) >= 4:
                        dropped, = struct.unpack("<I", payload[:4])
                    break
    except TimeoutError:
        print("开发板未响应日志读取请求", flush=True)
        return
    finally:
        sender_task.cancel()
        with suppress(asyncio.CancelledError):
            await sender_task
    if data:
        sys.stdout.write(data.decode(errors="replace"))
        if not data.endswith(b"\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
    else:
        print("板端 RAM 日志为空", flush=True)
    if dropped:
        print(f"（RAM 日志缓冲已覆盖 {dropped} 字节较早内容）", flush=True)


async def dial_when_ready(link, number, state):
    while not (link.status is not None and (link.status & 3) == 3):
        await asyncio.sleep(0.05)
    state["done"] = True
    link.direction = "outbound"
    link.send(DIAL, number.encode())
    print(f"正在拨打 {number}", flush=True)
    await asyncio.Event().wait()


async def console_dial(link):
    print("可在终端输入号码并回车主动外呼", flush=True)
    while True:
        try:
            line = await asyncio.to_thread(sys.stdin.readline)
        except (EOFError, OSError):
            line = ""
        if not line:
            await asyncio.Event().wait()
        line = line.strip()
        if not line:
            continue
        if line.startswith("call "):
            line = line[5:].strip()
        if not line or any(char not in "0123456789+*#" for char in line):
            print("请输入有效的电话号码，例如 10010", flush=True)
            continue
        while not (link.status is not None and (link.status & 3) == 3):
            await asyncio.sleep(0.05)
        link.direction = "outbound"
        link.send(DIAL, line.encode())
        print(f"正在拨打 {line}", flush=True)


async def serve(link, args, key, provider):
    instructions = INSTRUCTIONS
    greeting = GREETING
    outbound_instructions = build_outbound_instructions(args.purpose or DEFAULT_OUTBOUND_PURPOSE)
    outbound_greeting = OUTBOUND_GREETING
    inbound_greet_instruction = "现在用一句简短的中文开场白介绍你是 AI 电话助手，并询问来意。"
    outbound_greet_instruction = "现在用一句简短的中文说明你是 AI 电话助手，并询问对方能否听到。"
    dial_state = {"done": False}
    console_task = asyncio.create_task(console_dial(link)) if sys.stdin.isatty() else None
    try:
        if provider in ("minimax", "bailian"):
            call_class = MiniMaxCall if provider == "minimax" else BailianCall
            provider_label = call_class.provider_name
            local_asr = None
            if args.asr in ("auto", "local"):
                try:
                    model_path, tokens_path = resolve_sensevoice_paths(
                        args.sensevoice_model, args.sensevoice_tokens
                    )
                    local_asr = LocalSenseVoiceAsr(model_path, tokens_path)
                    await local_asr.start()
                    print("本地 ASR 已就绪（SenseVoice）", flush=True)
                except Exception as error:
                    local_asr = None
                    if args.asr == "local":
                        raise RuntimeError(f"本地 ASR 启动失败：{error}") from error
                    print(f"本地 ASR 不可用，使用{provider_label} ASR：{error}", flush=True)
            try:
                while True:
                    call = call_class(
                        link, key, args.model, args.voice, args.tts_model, args.asr_model,
                        greet=True, record_dir=args.record,
                        instructions=instructions, greeting=greeting,
                        outbound_instructions=outbound_instructions, outbound_greeting=outbound_greeting,
                        silence_ms=args.silence_ms, local_asr=local_asr,
                    )
                    call.spawn(call.prewarm())
                    dial_tasks = (
                        [dial_when_ready(link, args.call, dial_state)]
                        if args.call and not dial_state["done"]
                        else []
                    )
                    ready = "MiniMax 语音已就绪" if provider == "minimax" else "阿里云百炼语音已就绪"
                    print(ready, flush=True)
                    try:
                        await run_until_first(
                            link.heartbeat(True), call.read_phone(link.frames()), call.play_model(), *dial_tasks
                        )
                    finally:
                        await call.close()
                        link.send(ARM, b"\0")
                    if args.call and not args.auto_answer:
                        return
            finally:
                if local_asr:
                    await local_asr.close()
        url = "wss://api.openai.com/v1/realtime?" + urlencode({"model": args.model})
        while True:
            dial_tasks = (
                [dial_when_ready(link, args.call, dial_state)]
                if args.call and not dial_state["done"]
                else []
            )
            async with connect(url, additional_headers={"Authorization": f"Bearer {key}"}) as websocket:
                call = RealtimeCall(
                    link, websocket, greet=True,
                    greet_instruction=inbound_greet_instruction,
                    outbound_greet_instruction=outbound_greet_instruction,
                )
                await call.prepare(args.voice, instructions)
                print("实时语音已就绪", flush=True)
                try:
                    await run_until_first(
                        link.heartbeat(True),
                        call.read_phone(link.frames()),
                        call.read_model(),
                        call.play_model(),
                        *dial_tasks,
                    )
                finally:
                    link.send(ARM, b"\0")
            if args.call and not args.auto_answer:
                return
    finally:
        if console_task:
            console_task.cancel()
            with suppress(asyncio.CancelledError):
                await console_task


def run_phone(args, key, provider):
    device = args.port
    usb_serial = next((port.serial_number for port in comports() if port.device == device), None)
    opened = False
    waiting = False
    while True:
        if waiting and usb_serial:
            device = next((port.device for port in comports() if port.serial_number == usb_serial), device)
        link = None
        try:
            link = PhoneLink(device)
            if waiting:
                print(f"串口已重连：{device}", flush=True)
            opened = True
            waiting = False
            if args.dump_log:
                asyncio.run(dump_board_log(link))
                return
            if args.bonds or args.clear_bonds:
                asyncio.run(manage_bonds(link, clear=args.clear_bonds))
                return
            if args.auto_answer or args.call:
                asyncio.run(serve(link, args, key, provider))
                if args.call and not args.auto_answer:
                    return
            else:
                asyncio.run(diagnostics(link, args.mode))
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
                    link.send(ARM, b"\0")
                with suppress(OSError, termios.error):
                    link.port.close()
        time.sleep(1.5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", required=True, help="ESP32 serial port, e.g. /dev/cu.usbserial-140")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", dest="mode", action="store_const", const=DISABLED, help="check pairing without answering")
    mode.add_argument("--echo", dest="mode", action="store_const", const=HOST_AUDIO, help="answer and echo audio locally")
    mode.add_argument("--board-echo", dest="mode", action="store_const", const=BOARD_ECHO, help="answer one call and echo audio on the ESP32")
    mode.add_argument("--board-listen", dest="mode", action="store_const", const=BOARD_LISTEN, help="detect downlink audio during one manually dialed call")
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
        choices=("openai", "minimax", "bailian"),
        default=None,
        help="voice AI provider (default: auto-detect from API keys)",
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
    parser.add_argument("--sensevoice-model", default=None, help="SenseVoice ONNX 模型路径（默认读取 SENSEVOICE_MODEL 或 ~/.cache/sensevoice/）")
    parser.add_argument("--sensevoice-tokens", default=None, help="SenseVoice tokens.txt 路径（默认读取 SENSEVOICE_TOKENS 或 ~/.cache/sensevoice/）")
    parser.add_argument("--purpose", metavar="TEXT", help="outbound call purpose included in the AI prompt")
    parser.add_argument(
        "--silence-ms",
        type=int,
        default=VAD_SILENCE_MS,
        metavar="MS",
        help=f"silence duration that ends a caller turn (default: {VAD_SILENCE_MS} ms)",
    )
    parser.add_argument("--record", metavar="DIR", help="save call audio as WAV files in DIR (MiniMax/百炼模式)")
    args = parser.parse_args()
    if args.call and args.mode is not None:
        parser.error("--call 不能与诊断模式同时使用")
    if (not args.auto_answer and args.call is None and args.mode is None and
            not args.bonds and not args.clear_bonds and not args.dump_log):
        parser.error("请指定运行模式，例如 --auto-answer 或 --call NUMBER")
    provider = args.provider
    if provider is None:
        provider = (
            "openai" if os.getenv("OPENAI_API_KEY")
            else "minimax" if os.getenv("MINIMAX_API_KEY")
            else "bailian" if os.getenv("DASHSCOPE_API_KEY")
            else "openai"
        )
    if provider == "minimax" and args.asr == "bailian":
        parser.error("--asr bailian 只能与 --provider bailian 一起使用")
    if provider == "bailian" and args.asr == "minimax":
        parser.error("--asr minimax 只能与 --provider minimax 一起使用")
    key_name = {
        "openai": "OPENAI_API_KEY",
        "minimax": "MINIMAX_API_KEY",
        "bailian": "DASHSCOPE_API_KEY",
    }[provider]
    key = os.getenv(key_name)
    if (args.auto_answer or args.call) and not key:
        parser.error(f"启动 AI 通话前，请在本机设置 {key_name}")
    if args.model is None:
        if provider == "openai":
            args.model = os.getenv("OPENAI_REALTIME_MODEL", "gpt-realtime-2.1")
        elif provider == "minimax":
            args.model = os.getenv("MINIMAX_MODEL", "DeepSeek-Flash")
        else:
            args.model = os.getenv("BAILIAN_MODEL", "qwen-flash")
    if args.voice is None:
        if provider == "openai":
            args.voice = "marin"
        elif provider == "minimax":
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
    except (RuntimeError, OSError, WebSocketException) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
