"""Pure metrics/check functions for eval event logs (no audio, no network).

Event logs are JSONL written by host/phone_assistant_pipecat.py (`--events`).
Each event looks like:
    {"ts": 1767..., "call_ts_ms": 1234, "event": "first_audio_out", "turn": 1, ...}
"""

import json


def load_events(path):
    events = []
    with open(path, "r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


def percentile(values, pct):
    """Linear-interpolated percentile; returns None for empty input."""
    ordered = sorted(float(v) for v in values if v is not None)
    if not ordered:
        return None
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * pct / 100.0
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _round(value):
    return None if value is None else int(round(value))


def compute_metrics(events):
    """Aggregate per-turn latency, transcripts and barge-in metrics."""
    turns = {}
    hangup_sent = False
    hangup_requested = False
    pipeline_errors = []
    call_start = None

    for event in events:
        name = event.get("event")
        turn_id = event.get("turn")
        if name == "call_start":
            call_start = event
        elif name == "hangup_sent":
            hangup_sent = True
        elif name == "hangup_requested":
            hangup_requested = True
        elif name == "pipeline_error":
            pipeline_errors.append(event.get("error") or "unknown")
        if turn_id is None or turn_id < 1:
            continue
        turn = turns.setdefault(
            turn_id,
            {
                "turn": turn_id,
                "user_texts": [],
                "assistant_texts": [],
                "speech_start_ms": None,
                "speech_end_ms": None,
                "transcription_ms": None,
                "ttfa_ms": None,
                "llm_first_token_ms": None,
                "tts_first_audio_ms": None,
                "barge_in_ms": None,
                "barge_in_playing": False,
                "interrupted": False,
            },
        )
        if name == "user_speech_start":
            if turn["speech_start_ms"] is None:
                turn["speech_start_ms"] = event.get("call_ts_ms")
        elif name == "user_speech_end":
            turn["speech_end_ms"] = event.get("call_ts_ms")
        elif name == "transcription":
            text = (event.get("text") or "").strip()
            if text:
                turn["user_texts"].append(text)
            if turn["transcription_ms"] is None:
                turn["transcription_ms"] = event.get("call_ts_ms")
        elif name == "llm_first_token":
            if turn["llm_first_token_ms"] is None:
                turn["llm_first_token_ms"] = event.get("latency_ms")
        elif name == "llm_response":
            text = (event.get("text") or "").strip()
            if text:
                turn["assistant_texts"].append(text)
            if event.get("interrupted"):
                turn["interrupted"] = True
        elif name == "tts_first_audio":
            if turn["tts_first_audio_ms"] is None:
                turn["tts_first_audio_ms"] = event.get("latency_ms")
        elif name == "first_audio_out":
            if turn["ttfa_ms"] is None:
                turn["ttfa_ms"] = event.get("latency_ms")
            if turn["llm_first_token_ms"] is None:
                turn["llm_first_token_ms"] = event.get("llm_first_token_ms")
            if turn["tts_first_audio_ms"] is None:
                turn["tts_first_audio_ms"] = event.get("tts_first_audio_ms")
        elif name == "barge_in":
            if event.get("playing"):
                turn["barge_in_playing"] = True
                turn["barge_in_ms"] = event.get("latency_ms")

    ordered_turns = []
    for turn_id in sorted(turns):
        raw = turns[turn_id]
        speech_duration = None
        if raw["speech_start_ms"] is not None and raw["speech_end_ms"] is not None:
            speech_duration = raw["speech_end_ms"] - raw["speech_start_ms"]
        asr_after_end = None
        if raw["transcription_ms"] is not None and raw["speech_end_ms"] is not None:
            asr_after_end = raw["transcription_ms"] - raw["speech_end_ms"]
        user_text = " ".join(raw["user_texts"]).strip()
        assistant_text = "\n".join(raw["assistant_texts"]).strip()
        detected = raw["speech_start_ms"] is not None or bool(user_text)
        ordered_turns.append(
            {
                "turn": turn_id,
                "detected": detected,
                "user_text": user_text,
                "assistant_text": assistant_text,
                "interrupted": raw["interrupted"],
                "speech_duration_ms": _round(speech_duration),
                "asr_after_speech_end_ms": _round(asr_after_end),
                "ttfa_ms": _round(raw["ttfa_ms"]),
                "llm_first_token_ms": _round(raw["llm_first_token_ms"]),
                "tts_first_audio_ms": _round(raw["tts_first_audio_ms"]),
                "barge_in_playing": raw["barge_in_playing"],
                "barge_in_ms": _round(raw["barge_in_ms"]),
            }
        )

    ttfa_values = [t["ttfa_ms"] for t in ordered_turns if t["ttfa_ms"] is not None]
    barge_values = [t["barge_in_ms"] for t in ordered_turns if t["barge_in_ms"] is not None]
    detected_turns = [t for t in ordered_turns if t["detected"]]

    summary = {
        "turn_count": len(detected_turns),
        "detected_turn_ids": [t["turn"] for t in detected_turns],
        "ttfa_ms": {
            "count": len(ttfa_values),
            "p50": _round(percentile(ttfa_values, 50)),
            "p95": _round(percentile(ttfa_values, 95)),
            "max": _round(max(ttfa_values) if ttfa_values else None),
        },
        "llm_first_token_ms": {
            "p50": _round(percentile([t["llm_first_token_ms"] for t in ordered_turns], 50)),
            "p95": _round(percentile([t["llm_first_token_ms"] for t in ordered_turns], 95)),
        },
        "tts_first_audio_ms": {
            "p50": _round(percentile([t["tts_first_audio_ms"] for t in ordered_turns], 50)),
            "p95": _round(percentile([t["tts_first_audio_ms"] for t in ordered_turns], 95)),
        },
        "barge_in_count": len(barge_values),
        "barge_in_ms": {"max": _round(max(barge_values) if barge_values else None)},
        "interrupted_turns": sum(1 for t in ordered_turns if t["interrupted"]),
        "hangup": hangup_sent,
        "hangup_requested": hangup_requested,
        "pipeline_errors": pipeline_errors,
        "user_text": " ".join(t["user_text"] for t in ordered_turns if t["user_text"]).strip(),
        "assistant_text": "\n".join(t["assistant_text"] for t in ordered_turns if t["assistant_text"]).strip(),
        "call_start": call_start,
        "event_count": len(events),
    }
    return {"turns": ordered_turns, "summary": summary}


def _contains_any(haystack, needles, casefold=True):
    text = haystack.casefold() if casefold else haystack
    return [n for n in needles if (n.casefold() if casefold else n) in text]


def evaluate_checks(metrics, expect):
    """Compare computed metrics with a case's `expect` block."""
    summary = metrics["summary"]
    turns = metrics["turns"]
    assistant = summary["assistant_text"] or ""
    checks = []

    def add(name, passed, detail):
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    if summary.get("pipeline_errors"):
        add(
            "no_pipeline_error",
            False,
            "流水线错误：" + "; ".join(summary["pipeline_errors"][:3]),
        )
    else:
        add("no_pipeline_error", True, "无流水线错误")

    if expect.get("min_turns") is not None:
        target = int(expect["min_turns"])
        add("min_turns", summary["turn_count"] >= target, f"检测到 {summary['turn_count']} 轮，要求 >= {target}")
    if expect.get("max_turns") is not None:
        target = int(expect["max_turns"])
        add("max_turns", summary["turn_count"] <= target, f"检测到 {summary['turn_count']} 轮，要求 <= {target}")

    if expect.get("hangup") is not None and expect.get("hangup") != "any":
        want = bool(expect["hangup"])
        got = summary["hangup"]
        add("hangup", got == want, f"挂断={got}，期望 {want}")

    must_any = expect.get("must_contain_any") or []
    if must_any:
        hits = _contains_any(assistant, must_any)
        add("must_contain_any", bool(hits), f"命中 {hits} / 期望任一 {must_any}")
    must_all = expect.get("must_contain_all") or []
    if must_all:
        hits = _contains_any(assistant, must_all)
        missing = [n for n in must_all if n not in hits]
        add("must_contain_all", not missing, f"缺少 {missing}" if missing else f"全部命中 {must_all}")
    must_not = expect.get("must_not_contain") or []
    if must_not:
        hits = _contains_any(assistant, must_not)
        add("must_not_contain", not hits, f"出现禁语 {hits}" if hits else "未出现禁语")

    if expect.get("max_ttfa_ms") is not None:
        limit = int(expect["max_ttfa_ms"])
        values = [t["ttfa_ms"] for t in turns if t["ttfa_ms"] is not None]
        if values:
            worst = max(values)
            add("max_ttfa_ms", worst <= limit, f"最慢首响 {worst} ms，阈值 {limit} ms")
        else:
            add("max_ttfa_ms", False, "未测到首响延迟（没有 first_audio_out 事件）")

    if expect.get("barge_in_triggered") is not None:
        want = bool(expect["barge_in_triggered"])
        count = summary["barge_in_count"]
        add(
            "barge_in_triggered",
            (count > 0) == want,
            f"检测到 {count} 次播放中打断，期望 {'有' if want else '无'}",
        )
    if expect.get("max_barge_in_ms") is not None:
        limit = int(expect["max_barge_in_ms"])
        values = [t["barge_in_ms"] for t in turns if t["barge_in_ms"] is not None]
        if values:
            worst = max(values)
            add("max_barge_in_ms", worst <= limit, f"最慢打断响应 {worst} ms，阈值 {limit} ms")
        else:
            add("max_barge_in_ms", False, "未测到打断响应延迟")

    return checks


def build_report(results, meta):
    """Render a Markdown report for a batch of case results."""
    passed = sum(1 for r in results if r["pass"])
    lines = [
        "# 语音智能体评测报告",
        "",
        f"- 时间：{meta.get('started_at', '')}",
        f"- 服务商：{meta.get('provider', '')}，ASR：{meta.get('asr', '')}，打断："
        f"{meta.get('barge_in_label') or ('开启' if meta.get('barge_in') else '关闭')}",
        f"- 通过：{passed} / {len(results)}",
        "",
        "## 汇总",
        "",
        "| 用例 | 结果 | 轮数 | TTFA P50 | TTFA P95 | 打断次数 | 打断延迟 | 挂断 | 失败项 |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for result in results:
        summary = result["summary"]
        ttfa = summary["ttfa_ms"]
        failed = [c["name"] for c in result["checks"] if not c["passed"]]
        if not result.get("completed", True):
            failed.append("completed")
        lines.append(
            "| {name} | {status} | {turns} | {p50} | {p95} | {barge} | {barge_ms} | {hangup} | {failed} |".format(
                name=result["name"],
                status="✅" if result["pass"] else "❌",
                turns=summary["turn_count"],
                p50=f"{ttfa['p50']} ms" if ttfa["p50"] is not None else "-",
                p95=f"{ttfa['p95']} ms" if ttfa["p95"] is not None else "-",
                barge=summary["barge_in_count"],
                barge_ms=(
                    f"{summary['barge_in_ms']['max']} ms"
                    if summary["barge_in_ms"]["max"] is not None
                    else "-"
                ),
                hangup="是" if summary["hangup"] else "否",
                failed=", ".join(failed) if failed else "-",
            )
        )
    lines.append("")
    lines.append("## 明细")
    for result in results:
        lines.append("")
        lines.append(f"### {result['name']} — {'通过' if result['pass'] else '未通过'}")
        if result.get("description"):
            lines.append("")
            lines.append(result["description"])
        if result.get("error"):
            lines.append("")
            lines.append(f"**运行错误**：{result['error']}")
        if result["checks"]:
            lines.append("")
            lines.append("| 检查项 | 结果 | 详情 |")
            lines.append("|---|---|---|")
            for check in result["checks"]:
                lines.append(
                    f"| {check['name']} | {'✅' if check['passed'] else '❌'} | {check['detail']} |"
                )
        if result["turns"]:
            lines.append("")
            lines.append("| 轮次 | 对方 | 助手 | 首响 | LLM首字 | TTS首包 | 打断 |")
            lines.append("|---|---|---|---|---|---|---|")
            for turn in result["turns"]:
                lines.append(
                    "| {turn} | {user} | {assistant} | {ttfa} | {llm} | {tts} | {barge} |".format(
                        turn=turn["turn"],
                        user=(turn["user_text"] or "-").replace("|", "\\|").replace("\n", " "),
                        assistant=(turn["assistant_text"] or "-")
                        .replace("|", "\\|")
                        .replace("\n", " "),
                        ttfa=f"{turn['ttfa_ms']} ms" if turn["ttfa_ms"] is not None else "-",
                        llm=f"{turn['llm_first_token_ms']} ms"
                        if turn["llm_first_token_ms"] is not None
                        else "-",
                        tts=f"{turn['tts_first_audio_ms']} ms"
                        if turn["tts_first_audio_ms"] is not None
                        else "-",
                        barge=f"{turn['barge_in_ms']} ms" if turn["barge_in_ms"] is not None else "-",
                    )
                )
    lines.append("")
    return "\n".join(lines)
