"""Simulate a phone call against phone_assistant_pipecat.py without the board.

Feeds one or more 16 kHz mono WAV utterances into a fake PhoneLink, paced in
real time, and records the PLAY audio written back by the Pipecat transport.
Uses the real ASR / LLM / TTS services configured via the usual API keys.

Example:
    .venv-pipecat/bin/python host/pipecat_sim.py turn1.wav turn2.wav --provider minimax
"""

import argparse
import asyncio
import os
import struct
import sys
import tempfile
import time
import wave
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import phone_assistant as core
import phone_assistant_pipecat as pp


class FakeLink:
    def __init__(self, pcms, rate=16000, label="incoming"):
        self.rate = rate
        self.pcms = pcms
        self.status = 3
        self.direction = label
        self.play = bytearray()
        self.events = []
        self.hangup = asyncio.Event()
        self.last_play_time = 0.0
        self.done_streaming = asyncio.Event()

    def send(self, kind, payload=b""):
        if kind == core.PLAY:
            self.play.extend(payload)
            self.last_play_time = time.monotonic()
        elif kind == core.HANGUP:
            self.events.append("HANGUP")
            self.hangup.set()
        elif kind != core.ARM:
            self.events.append(f"frame:{kind}")

    async def heartbeat(self, armed):
        while True:
            await asyncio.sleep(0.35)
            self.send(core.ARM, bytes([1 if armed else 0]))

    async def frames(self):
        rate = self.rate
        chunk = rate // 50 * 2  # 20 ms
        silence = b"\x00" * chunk
        yield core.START, struct.pack("<H", rate)

        # Wait for the greeting to play out before the caller speaks.
        t0 = time.monotonic()
        played_before = 0
        while time.monotonic() - t0 < 9:
            yield core.CAPTURE, silence
            await asyncio.sleep(0.02)
            if len(self.play) > played_before and time.monotonic() - self.last_play_time > 0.6:
                break
        print(f"[sim] greeting bytes={len(self.play)}", flush=True)

        for pcm in self.pcms:
            if self.hangup.is_set():
                break
            for _ in range(15):
                yield core.CAPTURE, silence
                await asyncio.sleep(0.02)
            for i in range(0, len(pcm), chunk):
                if self.hangup.is_set():
                    break
                yield core.CAPTURE, pcm[i : i + chunk]
                await asyncio.sleep(0.02)

            # Wait for the bot's reply (or hangup) while sending silence.
            speech_end = time.monotonic()
            after_bytes = len(self.play)
            while time.monotonic() - speech_end < 12:
                if self.hangup.is_set():
                    break
                yield core.CAPTURE, silence
                await asyncio.sleep(0.02)
                if len(self.play) > after_bytes and time.monotonic() - self.last_play_time > 1.0:
                    break
        if self.hangup.is_set():
            for _ in range(20):
                yield core.CAPTURE, silence
                await asyncio.sleep(0.02)
        yield core.STOP, b""
        self.done_streaming.set()
        await asyncio.Event().wait()


def read_wav(path):
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise SystemExit(f"{path}: expected mono 16-bit PCM WAV")
        return w.readframes(w.getnframes()), w.getframerate()


async def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("wav", nargs="+", help="16 kHz mono WAV utterances to play as the caller")
    ap.add_argument("--provider", choices=("minimax", "bailian"), default="minimax")
    ap.add_argument("--asr", choices=("auto", "minimax", "bailian", "local"), default="local")
    ap.add_argument("--barge-in", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--purpose", default=None)
    ap.add_argument("--call", default=None, help="simulate an outbound call")
    ap.add_argument("--record", default=None)
    ap.add_argument("--out", default=None, help="directory for the recorded uplink WAV")
    opts = ap.parse_args()

    pcms = []
    rate = 16000
    for wav in opts.wav:
        pcm, rate = read_wav(wav)
        if rate != 16000:
            raise SystemExit(f"expected 16 kHz wav, got {rate}")
        pcms.append(pcm)

    provider = opts.provider
    key = os.getenv("MINIMAX_API_KEY" if provider == "minimax" else "DASHSCOPE_API_KEY")
    if not key:
        raise SystemExit("missing API key for selected provider")
    if provider == "minimax":
        args = SimpleNamespace(
            model=os.getenv("MINIMAX_MODEL", "DeepSeek-Flash"),
            voice=os.getenv("MINIMAX_VOICE", "Chinese (Mandarin)_Wise_Women"),
            tts_model="speech-2.8-turbo",
            asr_model="asr-1.0",
        )
    else:
        args = SimpleNamespace(
            model=os.getenv("BAILIAN_MODEL", "qwen-flash"),
            voice=os.getenv("BAILIAN_VOICE", "Katerina"),
            tts_model=os.getenv("BAILIAN_TTS_MODEL", "qwen3-tts-flash-realtime"),
            asr_model=os.getenv("BAILIAN_ASR_MODEL", "qwen3-asr-flash"),
        )
    args.asr = opts.asr
    args.sensevoice_model = None
    args.sensevoice_tokens = None
    args.silence_ms = core.VAD_SILENCE_MS
    args.barge_in = opts.barge_in
    args.purpose = opts.purpose
    args.call = opts.call
    args.record = opts.record
    args.auto_answer = True

    link = FakeLink(pcms, rate, label="outbound" if opts.call else "incoming")
    serve_task = asyncio.create_task(pp.serve(link, args, key, provider))
    try:
        await asyncio.wait_for(link.done_streaming.wait(), timeout=60 * (1 + len(pcms)))
    finally:
        await asyncio.sleep(0.3)
        serve_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass

    out_dir = opts.out or tempfile.gettempdir()
    os.makedirs(out_dir, exist_ok=True)
    played_path = os.path.join(out_dir, "uplink_played.wav")
    if link.play:
        core.write_wav(played_path, bytes(link.play), rate)
    print(
        f"[sim] PLAY total={len(link.play)} bytes, "
        f"HANGUP={'yes' if link.hangup.is_set() else 'no'}, events={link.events}",
        flush=True,
    )
    if link.play:
        print(f"[sim] played uplink saved to {played_path}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
