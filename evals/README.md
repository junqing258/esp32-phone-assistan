# 语音智能体评测（evals）

无开发板回放评测：把脚本化的来电方语音经 `EvalLink` 喂给真实的 Pipecat 流水线
（`host/phone_assistant_pipecat.py` 的 VAD → ASR → LLM → TTS → 打断逻辑），
记录逐轮时间戳事件，计算延迟/内容/挂断检查并输出 Markdown 报告。

## 快速开始

```sh
# 运行全部用例（默认使用本地 SenseVoice ASR）
.venv-pipecat/bin/python evals/run_eval.py --provider bailian --asr local

# 只跑匹配名称的用例
.venv-pipecat/bin/python evals/run_eval.py --case barge_in --case outbound

# 列出用例
.venv-pipecat/bin/python evals/run_eval.py --list

# 对比关闭打断（半双工）的行为
.venv-pipecat/bin/python evals/run_eval.py --no-barge-in --case incoming_basic

# 指标/检查函数的单元测试（不需要网络和 Key）
.venv-pipecat/bin/python -m unittest discover -s evals/tests -v
```

结果默认写到 `evals/results/<时间戳>/`：

- `report.md`：汇总表 + 每个用例的逐轮对话与延迟
- `summary.json`：机器可读的完整结果
- `<用例>/result.json`、`<用例>/events.jsonl`、`<用例>/uplink.wav`（助手回传音频，便于试听杂音/截断）

所有用例通过时退出码为 0，否则为 1，可直接用于 CI 发布门槛。

## 指标口径

事件由 `host/phone_assistant_pipecat.py` 在各阶段打点写入 JSONL，`evals/metrics.py` 只做纯计算：

| 指标 | 口径 |
|---|---|
| `ttfa_ms`（首响） | `user_speech_end`（VAD 判定对方说完）→ `first_audio_out`（第一块音频发给板端） |
| `llm_first_token_ms` | `user_speech_end` → 首个 `LLMTextFrame` |
| `tts_first_audio_ms` | `user_speech_end` → 首个 `TTSAudioRawFrame` |
| `barge_in_ms`（打断延迟） | `user_speech_start`（VAD 检测到对方开口）→ `InterruptionFrame` 到达输出 transport 并 `FLUSH` |
| `turn_count` | 检测到的用户轮次数（VAD 切句过多会体现在这里） |
| `hangup` | 是否发出 `hangup_call` 并实际发送 `HANGUP` |
| 聚合延迟 | 逐轮 `ttfa_ms` 的 P50 / P95 / max |

报告还记录 `llm_response` 文本（被中途打断的部分会标记 `interrupted`）、`transcription`
文本和 `pipeline_error` 事件；出现任何流水线错误该用例直接失败。

## 用例格式

用例是 `evals/cases/*.yaml`：

```yaml
name: incoming_example
description: 用例说明（显示在报告里）
call_type: incoming          # incoming | outbound
purpose: "外呼目的"           # 仅 outbound 使用
barge_in: true               # 默认 true；可用 --barge-in/--no-barge-in 全局覆盖
vad_silence_ms: 500          # 可选，覆盖 VAD 静音阈值
greeting_timeout_ms: 10000   # 可选，等待开场白结束的超时
reply_timeout_ms: 15000      # 可选，等待回复的超时
bot_quiet_ms: 800            # 可选，判定回复结束的静默时间
tail_silence_ms: 0           # 可选，最后一句回复后的额外静默（测“沉默不挂断”）
turns:
  - say: "你好，请问你是谁？"       # 用 macOS say 合成，缓存于 evals/.cache/audio
    lead_ms: 600                   # 可选，开口前静音
  - wav: audio/custom.wav          # 或使用 16 kHz 单声道 16-bit WAV（相对用例文件）
  - segments:                      # 或分段拼接（可精确控制句内停顿，测 VAD 切句）
      - say: "我想问一下"
      - pause_ms: 700
      - say: "你们明天几点上班？"
  - say: "等一下，不用讲了，我要挂了。"
    barge_in_after_ms: 500         # 等上一条助手回复开始播放 500ms 后插入这句话（测打断）
expect:
  min_turns: 2
  max_turns: 3
  hangup: true                     # true | false | any
  must_contain_any: ["三点", "会议"]
  must_contain_all: ["AI", "助手"]
  must_not_contain: ["已转告", "已记录"]
  max_ttfa_ms: 3000                # 逐轮最大首响阈值
  barge_in_triggered: true         # true | false
  max_barge_in_ms: 800             # 逐次最大打断响应阈值
```

说明：

- 合成文本时会把 `say` 在逗号处的长停顿压缩到约 140 ms，避免测试素材被 VAD 误切；
  需要测长停顿时请用 `segments` + `pause_ms`（不做压缩）。
- 带口音、噪声、真实通话录音的样本建议先转成 16 kHz 单声道 WAV 后用 `wav:` 引用；
  线上 badcase 的 `call-*-up.wav` 也可以直接这样回放。
- 用例失败时保留 `events.jsonl` 与 `uplink.wav`，可直接复现和归档为回归用例。

## 真实通话的事件日志

`host/phone_assistant_pipecat.py` 新增了 `--events PATH`，真实通话同样会写逐轮事件的
JSONL（可用于线上 badcase 分析，或用 `evals/metrics.py` 离线计算指标）：

```sh
.venv-pipecat/bin/python host/phone_assistant_pipecat.py --port /dev/cu.usbserial-130 \
  --auto-answer --provider bailian --events logs/events.jsonl
```

事件字段：`ts`（墙钟）、`call_ts_ms`（本通电话内毫秒）、`event`、`turn`，以及各事件
附加字段（`text`、`latency_ms`、`playing`、`llm_first_token_ms`、`tts_first_audio_ms` 等）。

## 目录

```text
evals/
├── README.md
├── audio.py          # say 合成/缓存、WAV 读取、静音压缩、分段解析
├── metrics.py        # 事件 → 逐轮指标/汇总/检查/报告（纯函数）
├── run_eval.py       # EvalLink 无板回放驱动 + CLI
├── cases/*.yaml      # 评测用例
├── tests/            # metrics 单元测试
├── .cache/           # 合成音频缓存（gitignore）
└── results/          # 运行结果（gitignore）
```
