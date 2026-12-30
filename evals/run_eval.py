"""Run voice-agent eval cases without the ESP32 board.

Each case replays scripted caller utterances through a FakeLink into the real
Pipecat pipeline (phone_assistant_pipecat.py), so the same ASR / LLM / TTS and
barge-in logic is exercised. Per-turn timing events are written as JSONL and
turned into latency metrics, expectation checks and a Markdown report.

Example:
    .venv-pipecat/bin/python evals/run_eval.py --provider bailian --asr local
    .venv-pipecat/bin/python evals/run_eval.py --case incoming_basic
    .venv-pipecat/bin/python evals/run_eval.py --list
"""

import argparse
import asyncio
import glob
import json
import os
import struct
import sys
import time
from contextlib import suppress
from types import SimpleNamespace

import yaml

EVALS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(EVALS_DIR)
sys.path.insert(0, EVALS_DIR)
sys.path.insert(0, os.path.join(ROOT_DIR, "host"))

import audio  # noqa: E402
import metrics as metrics_mod  # noqa: E402
import phone_assistant as core  # noqa: E402
import phone_assistant_pipecat as pp  # noqa: E402

DEFAULT_CASES_DIR = os.path.join(EVALS_DIR, "cases")
DEFAULT_CACHE_DIR = os.path.join(EVALS_DIR, ".cache", "audio")
DEFAULT_RESULTS_DIR = os.path.join(EVALS_DIR, "results")


class EvalLink:
    """PhoneLink stand-in that scripts a caller and records PLAY/FLUSH/HANGUP."""

    def __init__(
        self,
        turns,
        *,
        rate=audio.SAMPLE_RATE,
        direction="incoming",
        greeting_timeout_ms=10000,
        reply_timeout_ms=15000,
        quiet_ms=800,
        tail_silence_ms=0,
    ):
        self.rate = rate
        self.status = 3
        self.direction = direction
        self.turns = turns
        self.greeting_timeout_ms = greeting_timeout_ms
        self.reply_timeout_ms = reply_timeout_ms
        self.quiet_ms = quiet_ms
        self.tail_silence_ms = tail_silence_ms
        self.chunk = audio.SAMPLE_RATE // 50 * audio.SAMPLE_WIDTH
        self.silent = b"\x00" * self.chunk
        self.play = bytearray()
        self.last_play_time = 0.0
        self.hangup = asyncio.Event()
        self.flushes = []
        self.dialed = None
        self.frames_log = []
        self.barge_in_attempts = []
        self._markers = []
        self._started_at = time.monotonic()
        self.greeting_done_at = None

    # -- PhoneLink surface used by phone_assistant_pipecat.serve --

    def send(self, kind, payload=b""):
        now = time.monotonic()
        if kind == core.PLAY:
            if not payload:
                return
            self.play.extend(payload)
            self.last_play_time = now
        elif kind == core.FLUSH:
            self.flushes.append(now)
            self.frames_log.append({"type": "FLUSH", "call_ts_ms": int((now - self._started_at) * 1000)})
        elif kind == core.HANGUP:
            self.frames_log.append({"type": "HANGUP", "call_ts_ms": int((now - self._started_at) * 1000)})
            self.hangup.set()
        elif kind == core.DIAL:
            self.dialed = payload.decode("utf-8", "ignore")
            self.frames_log.append({"type": "DIAL", "number": self.dialed})
        elif kind == core.ARM:
            pass
        else:
            self.frames_log.append({"type": f"frame:{kind}"})

    async def heartbeat(self, armed):
        while True:
            await asyncio.sleep(0.35)
            self.send(core.ARM, bytes([1 if armed else 0]))

    # -- scripted caller driving the serve() frame loop --

    async def _sleep_pump(self, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not self.hangup.is_set():
            yield core.CAPTURE, self.silent
            await asyncio.sleep(0.02)

    async def _stream(self, pcm):
        for offset in range(0, len(pcm), self.chunk):
            if self.hangup.is_set():
                return
            piece = pcm[offset : offset + self.chunk]
            if len(piece) < self.chunk:
                piece += b"\x00" * (self.chunk - len(piece))
            yield core.CAPTURE, piece
            await asyncio.sleep(0.02)

    async def _wait_play_start(self, marker, timeout_s):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not self.hangup.is_set():
            if len(self.play) > marker:
                return
            yield core.CAPTURE, self.silent
            await asyncio.sleep(0.02)

    async def _wait_reply_done(self, marker, timeout_s, quiet_s):
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not self.hangup.is_set():
            yield core.CAPTURE, self.silent
            await asyncio.sleep(0.02)
            if len(self.play) > marker and time.monotonic() - self.last_play_time >= quiet_s:
                return

    async def frames(self):
        yield core.START, struct.pack("<H", self.rate)
        quiet_s = self.quiet_ms / 1000.0
        reply_timeout_s = self.reply_timeout_ms / 1000.0

        # Wait for the greeting (TTSSpeakFrame) to finish playing.
        async for item in self._wait_reply_done(0, self.greeting_timeout_ms / 1000.0, quiet_s):
            yield item
        self.greeting_done_at = time.monotonic()

        for index, turn in enumerate(self.turns):
            if self.hangup.is_set():
                break
            if index > 0:
                marker = self._markers[index - 1]
                barge_ms = turn.get("barge_in_after_ms")
                if barge_ms is not None:
                    async for item in self._wait_play_start(marker, reply_timeout_s):
                        yield item
                    self.barge_in_attempts.append(
                        {
                            "turn": index + 1,
                            "bot_started": len(self.play) > marker,
                            "call_ts_ms": int((time.monotonic() - self._started_at) * 1000),
                        }
                    )
                    if int(barge_ms) > 0:
                        async for item in self._sleep_pump(int(barge_ms) / 1000.0):
                            yield item
                else:
                    async for item in self._wait_reply_done(marker, reply_timeout_s, quiet_s):
                        yield item
                    if self.hangup.is_set():
                        break
                    lead_s = int(turn.get("lead_ms", 600)) / 1000.0
                    if lead_s > 0:
                        async for item in self._sleep_pump(lead_s):
                            yield item
            else:
                lead_s = int(turn.get("lead_ms", 600)) / 1000.0
                if lead_s > 0:
                    async for item in self._sleep_pump(lead_s):
                        yield item

            for segment in turn["segments"]:
                async for item in self._stream(segment):
                    yield item
            self._markers.append(len(self.play))

        if not self.hangup.is_set():
            if self.turns:
                async for item in self._wait_reply_done(
                    self._markers[-1], reply_timeout_s, quiet_s
                ):
                    yield item
            # The hangup flow sends HANGUP ~0.8 s after the bot stops speaking;
            # give it time to fire before ending the simulated call.
            if not self.hangup.is_set():
                async for item in self._sleep_pump(1.0):
                    yield item
            if self.tail_silence_ms > 0 and not self.hangup.is_set():
                async for item in self._sleep_pump(self.tail_silence_ms / 1000.0):
                    yield item
        async for item in self._sleep_pump(0.15):
            yield item
        yield core.STOP, b""


def load_cases(paths, filters):
    files = []
    for path in paths:
        if os.path.isdir(path):
            files.extend(sorted(glob.glob(os.path.join(path, "*.yaml"))))
            files.extend(sorted(glob.glob(os.path.join(path, "*.yml"))))
        else:
            files.extend(sorted(glob.glob(path)))
    cases = []
    for path in files:
        with open(path, "r", encoding="utf-8") as handle:
            case = yaml.safe_load(handle) or {}
        if not case.get("turns"):
            raise SystemExit(f"{path}: 缺少 turns")
        case.setdefault("name", os.path.splitext(os.path.basename(path))[0])
        case["_path"] = path
        if filters and not any(f == case["name"] or f in case["name"] for f in filters):
            continue
        cases.append(case)
    if not cases:
        raise SystemExit("没有匹配的评测用例")
    return cases


def resolve_provider(opts):
    if opts.provider:
        provider = opts.provider
    elif os.getenv("DASHSCOPE_API_KEY"):
        provider = "bailian"
    elif os.getenv("MINIMAX_API_KEY"):
        provider = "minimax"
    else:
        raise SystemExit("请先设置 DASHSCOPE_API_KEY 或 MINIMAX_API_KEY，或用 --provider 指定")
    key_name = {"minimax": "MINIMAX_API_KEY", "bailian": "DASHSCOPE_API_KEY"}[provider]
    key = os.getenv(key_name)
    if not key:
        raise SystemExit(f"缺少环境变量 {key_name}")
    if provider == "minimax" and opts.asr == "bailian":
        raise SystemExit("--asr bailian 只能与 --provider bailian 一起使用")
    if provider == "bailian" and opts.asr == "minimax":
        raise SystemExit("--asr minimax 只能与 --provider minimax 一起使用")
    return provider, key


def build_args(opts, case, provider, event_path):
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
    args.silence_ms = int(case.get("vad_silence_ms", core.VAD_SILENCE_MS))
    if opts.barge_in is not None:
        args.barge_in = opts.barge_in
    else:
        args.barge_in = bool(case.get("barge_in", True))
    args.purpose = case.get("purpose")
    outbound = case.get("call_type", "incoming") == "outbound"
    args.call = case.get("call", "eval-outbound") if outbound else None
    args.record = None
    args.auto_answer = True
    args.events_path = event_path
    return args


def prepare_turns(case, opts):
    case_dir = os.path.dirname(case["_path"])
    turns = []
    for raw in case["turns"]:
        if not isinstance(raw, dict):
            raise SystemExit(f"{case['name']}: turn 必须是对象：{raw!r}")
        turns.append(
            {
                "segments": audio.turn_segments(
                    raw,
                    case_dir,
                    voice=opts.say_voice,
                    cache_dir=DEFAULT_CACHE_DIR,
                ),
                "lead_ms": raw.get("lead_ms", 600),
                "barge_in_after_ms": raw.get("barge_in_after_ms"),
            }
        )
    return turns


async def run_case(case, opts, provider, key, out_dir, semaphore):
    async with semaphore:
        name = case["name"]
        case_dir = os.path.join(out_dir, name)
        os.makedirs(case_dir, exist_ok=True)
        event_path = os.path.join(case_dir, "events.jsonl")
        if os.path.exists(event_path):
            os.remove(event_path)
        started_iso = time.strftime("%Y-%m-%d %H:%M:%S")
        started = time.monotonic()
        turns = prepare_turns(case, opts)
        outbound = case.get("call_type", "incoming") == "outbound"
        link = EvalLink(
            turns,
            direction="outbound" if outbound else "incoming",
            greeting_timeout_ms=int(case.get("greeting_timeout_ms", 10000)),
            reply_timeout_ms=int(case.get("reply_timeout_ms", 15000)),
            quiet_ms=int(case.get("bot_quiet_ms", 800)),
            tail_silence_ms=int(case.get("tail_silence_ms", 0)),
        )
        args = build_args(opts, case, provider, event_path)
        print(f"\n=== [{name}] 开始（{provider} / {opts.asr} / barge_in={args.barge_in}） ===", flush=True)
        error = None
        completed = False
        serve_task = asyncio.create_task(pp.serve(link, args, key, provider))
        try:
            await asyncio.wait_for(serve_task, timeout=opts.case_timeout)
            completed = True
        except asyncio.TimeoutError:
            error = f"用例超时（{opts.case_timeout}s）"
            serve_task.cancel()
            with suppress(asyncio.CancelledError):
                await serve_task
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
            if not serve_task.done():
                serve_task.cancel()
                with suppress(asyncio.CancelledError):
                    await serve_task
        duration = time.monotonic() - started

        if link.play:
            core.write_wav(os.path.join(case_dir, "uplink.wav"), bytes(link.play), link.rate)
        events = metrics_mod.load_events(event_path) if os.path.exists(event_path) else []
        computed = metrics_mod.compute_metrics(events)
        checks = metrics_mod.evaluate_checks(computed, case.get("expect") or {})
        if completed and error is None:
            checks.insert(0, {"name": "completed", "passed": True, "detail": f"正常结束（{duration:.1f}s）"})
        else:
            checks.insert(0, {"name": "completed", "passed": False, "detail": error or "未正常结束"})
        result = {
            "name": name,
            "description": case.get("description", ""),
            "file": os.path.relpath(case["_path"], ROOT_DIR),
            "provider": provider,
            "asr": opts.asr,
            "barge_in": args.barge_in,
            "started_at": started_iso,
            "duration_s": round(duration, 1),
            "completed": completed and error is None,
            "error": error,
            "pass": all(check["passed"] for check in checks),
            "checks": checks,
            "summary": computed["summary"],
            "turns": computed["turns"],
            "link": {
                "hangup": link.hangup.is_set(),
                "flushes": len(link.flushes),
                "dialed": link.dialed,
                "play_bytes": len(link.play),
                "frames": link.frames_log,
                "barge_in_attempts": link.barge_in_attempts,
            },
            "events_file": os.path.relpath(event_path, out_dir),
        }
        with open(os.path.join(case_dir, "result.json"), "w", encoding="utf-8") as handle:
            json.dump(result, handle, ensure_ascii=False, indent=2)
        status = "PASS" if result["pass"] else "FAIL"
        failed = [c["name"] for c in checks if not c["passed"]]
        print(
            f"=== [{name}] {status} | 轮数={computed['summary']['turn_count']} "
            f"TTFA P50={computed['summary']['ttfa_ms']['p50']}ms "
            f"P95={computed['summary']['ttfa_ms']['p95']}ms "
            f"挂断={'是' if computed['summary']['hangup'] else '否'}"
            + (f" | 失败: {', '.join(failed)}" if failed else ""),
            flush=True,
        )
        return result


def print_list(cases):
    for case in cases:
        print(f"{case['name']:<32} {case.get('description', '')}")
    print(f"\n共 {len(cases)} 个用例（{len(cases)} cases）")


async def run_all(cases, opts, provider, key, out_dir):
    semaphore = asyncio.Semaphore(max(1, opts.jobs))
    tasks = [asyncio.create_task(run_case(case, opts, provider, key, out_dir, semaphore)) for case in cases]
    results = []
    for task in asyncio.as_completed(tasks):
        results.append(await task)
    order = {case["name"]: i for i, case in enumerate(cases)}
    results.sort(key=lambda r: order.get(r["name"], 0))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", nargs="+", default=[DEFAULT_CASES_DIR], help="用例目录、YAML 文件或 glob（默认 evals/cases）")
    parser.add_argument("--case", action="append", default=[], help="按名称过滤（可重复，子串匹配）")
    parser.add_argument("--list", action="store_true", help="只列出用例")
    parser.add_argument("--provider", choices=("minimax", "bailian"), default=None)
    parser.add_argument("--asr", choices=("auto", "minimax", "bailian", "local"), default="local")
    parser.add_argument("--barge-in", action=argparse.BooleanOptionalAction, default=None, help="覆盖所有用例的打断开关")
    parser.add_argument("--say-voice", default=audio.DEFAULT_SAY_VOICE, help="文本用例的 macOS say 语音")
    parser.add_argument("--out", default=None, help="结果目录（默认 evals/results/<时间戳>）")
    parser.add_argument("--case-timeout", type=int, default=120, help="单个用例最长运行秒数")
    parser.add_argument("--jobs", type=int, default=1, help="并行用例数（注意 API 限流）")
    opts = parser.parse_args(argv)

    # Avoid serve() starting the console dialer and reading from a real tty.
    sys.stdin = open(os.devnull, "r")

    cases = load_cases(opts.cases, opts.case)
    if opts.list:
        print_list(cases)
        return 0

    provider, key = resolve_provider(opts)
    out_dir = opts.out or os.path.join(DEFAULT_RESULTS_DIR, time.strftime("%Y%m%d-%H%M%S"))
    os.makedirs(out_dir, exist_ok=True)
    started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    results = asyncio.run(run_all(cases, opts, provider, key, out_dir))

    meta = {
        "started_at": started_at,
        "provider": provider,
        "asr": opts.asr,
        "barge_in": opts.barge_in,
        "barge_in_label": "按用例设置"
        if opts.barge_in is None
        else ("开启" if opts.barge_in else "关闭"),
    }
    passed = sum(1 for r in results if r["pass"])
    summary = {
        "meta": meta,
        "passed": passed,
        "total": len(results),
        "results": results,
    }
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)
    report = metrics_mod.build_report(results, meta)
    report_path = os.path.join(out_dir, "report.md")
    with open(report_path, "w", encoding="utf-8") as handle:
        handle.write(report)

    print("\n" + "=" * 60)
    print(f"评测完成：通过 {passed}/{len(results)}，报告：{report_path}")
    for result in results:
        failed = [c["name"] for c in result["checks"] if not c["passed"]]
        print(
            f"  {'PASS' if result['pass'] else 'FAIL'}  {result['name']:<32}"
            + (f" 失败: {', '.join(failed)}" if failed else "")
        )
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
