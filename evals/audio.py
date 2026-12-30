"""Audio helpers for the voice-agent eval harness.

Caller utterances in eval cases are either 16 kHz mono WAV files or text
synthesized on macOS with `say` + `afconvert` (cached by text+voice).
"""

import hashlib
import os
import shutil
import subprocess
import tempfile
import wave

SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2
CHUNK_BYTES = SAMPLE_RATE // 50 * SAMPLE_WIDTH  # 20 ms, same as the board link
DEFAULT_SAY_VOICE = "Tingting"


def read_wav(path, expected_rate=SAMPLE_RATE):
    path = str(path)
    try:
        with wave.open(path, "rb") as w:
            if w.getnchannels() != 1 or w.getsampwidth() != 2:
                raise ValueError(f"{path}: 需要单声道 16-bit PCM WAV")
            if w.getframerate() != expected_rate:
                raise ValueError(f"{path}: 需要 {expected_rate} Hz，实际 {w.getframerate()} Hz")
            return w.readframes(w.getnframes())
    except FileNotFoundError as error:
        raise ValueError(f"找不到音频文件：{path}") from error


def silence(ms, rate=SAMPLE_RATE):
    return b"\x00" * (int(rate * ms / 1000) * SAMPLE_WIDTH)


def _require_tool(name):
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"未找到 {name}：文本用例需要 macOS 的 say / afconvert，或改用 wav 音频用例")
    return path


def compact_silences(
    pcm,
    rate=SAMPLE_RATE,
    max_internal_ms=250,
    keep_internal_ms=140,
    edge_ms=100,
    threshold=180,
):
    """Shorten long pauses produced by `say` (e.g. at commas).

    VAD ends a caller turn after 500 ms of silence, so a natural comma pause
    from TTS would otherwise split one sentence into several turns. Explicit
    pauses for VAD tests belong in `segments: [{pause_ms: ...}]` and bypass
    this helper.
    """
    import array

    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    frame = max(1, int(rate * 0.01))  # 10 ms
    n_frames = len(samples) // frame
    if n_frames == 0:
        return pcm
    silent = []
    for index in range(n_frames):
        chunk = samples[index * frame : (index + 1) * frame]
        peak = max(abs(min(chunk)), abs(max(chunk)))
        silent.append(peak < threshold)

    out = array.array("h")
    start = 0
    while start < n_frames:
        end = start
        while end < n_frames and silent[end] == silent[start]:
            end += 1
        length_ms = (end - start) * 10
        is_edge = start == 0 or end == n_frames
        if not silent[start]:
            out.extend(samples[start * frame : end * frame])
        else:
            if is_edge:
                keep_ms = min(length_ms, edge_ms)
            elif length_ms > max_internal_ms:
                keep_ms = keep_internal_ms
            else:
                keep_ms = length_ms
            keep_frames = max(1, keep_ms // 10) if keep_ms > 0 else 0
            out.extend(samples[start * frame : (start + keep_frames) * frame])
        start = end
    carry = len(samples) % frame
    if carry:
        out.extend(samples[len(samples) - carry :])
    return out.tobytes()


def synthesize(text, voice=DEFAULT_SAY_VOICE, rate=SAMPLE_RATE, cache_dir=None):
    """Return 16 kHz mono 16-bit PCM for `text` (cached when cache_dir is set)."""
    text = str(text).strip()
    if not text:
        raise ValueError("空的合成文本")
    cached = None
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        key = hashlib.sha256(f"v3|{voice}|{rate}|{text}".encode("utf-8")).hexdigest()[:24]
        cached = os.path.join(cache_dir, f"{key}.wav")
        if os.path.exists(cached):
            return read_wav(cached, rate)

    _require_tool("say")
    _require_tool("afconvert")
    with tempfile.TemporaryDirectory(prefix="eval-say-") as tmp:
        aiff = os.path.join(tmp, "utterance.aiff")
        wav = os.path.join(tmp, "utterance.wav")
        said = subprocess.run(
            ["say", "-v", voice, "-o", aiff, text],
            capture_output=True,
            text=True,
        )
        if said.returncode != 0:
            raise RuntimeError(f"say 合成失败（语音 {voice!r}）：{said.stderr.strip() or said.stdout.strip()}")
        converted = subprocess.run(
            ["afconvert", "-f", "WAVE", "-d", f"LEI16@{rate}", "-c", "1", aiff, wav],
            capture_output=True,
            text=True,
        )
        if converted.returncode != 0:
            raise RuntimeError(f"afconvert 转换失败：{converted.stderr.strip()}")
        pcm = compact_silences(read_wav(wav, rate), rate)
    if cached:
        tmp_cached = cached + f".{os.getpid()}.tmp"
        with wave.open(tmp_cached, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(SAMPLE_WIDTH)
            output.setframerate(rate)
            output.writeframes(pcm)
        os.replace(tmp_cached, cached)
    return pcm


def _load_audio_spec(spec, base_dir, voice, cache_dir):
    if "say" in spec:
        return synthesize(spec["say"], voice=voice, cache_dir=cache_dir)
    if "wav" in spec:
        path = spec["wav"]
        if not os.path.isabs(path):
            path = os.path.join(base_dir, path)
        return read_wav(path)
    raise ValueError(f"音频项需要 say 或 wav：{spec!r}")


def turn_segments(turn, base_dir, voice=DEFAULT_SAY_VOICE, cache_dir=None):
    """Resolve one YAML turn into a list of PCM segments to stream in order.

    Supported forms:
      - say: "..."  /  wav: "path.wav"
      - segments: [{say: ...}, {pause_ms: 700}, {wav: ...}]
    """
    if "segments" in turn:
        segments = []
        for item in turn["segments"]:
            if "pause_ms" in item:
                ms = int(item["pause_ms"])
                if ms > 0:
                    segments.append(silence(ms))
                continue
            segments.append(_load_audio_spec(item, base_dir, voice, cache_dir))
        if not segments:
            raise ValueError("segments 不能为空")
        return segments
    return [_load_audio_spec(turn, base_dir, voice, cache_dir)]
