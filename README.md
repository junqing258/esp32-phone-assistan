# LyraT 电话助手

绑定手机 SIM 卡来电的 AI 电话助手原型。手机与 ESP32-LyraT-Mini V1.2 通过经典蓝牙 HFP 配对，开发板通过 UART 把双向通话音频交给 Mac；Mac 使用 MiniMax M Plan、阿里云百炼或 OpenAI Realtime 完成语音识别、对话和语音合成，再把回复音频送回开发板。

当前原型支持：

- 来电自动接听，AI 先自我介绍再与来电方对话
- 开发板主动拨号，用于单手机或测试号码联调
- 来电和主动外呼中，对方表示结束通话（说再见、要求挂断/关掉，或说「没事了」「不用了」等）时，AI 先道别再通过 HFP 挂断电话
- 本地回声、板上回声、拨出下行音频检测等分阶段诊断模式
- MiniMax/百炼模式保存每通电话的上下行 WAV 录音

## 系统结构

```text
手机 SIM 卡来电
      │ 经典蓝牙 HFP（SCO 音频，mSBC 16 kHz）
      ▼
ESP32-LyraT-Mini（HFP Client，HCI 音频路径）
      │ USB UART，460800 bps，自定义 PH 帧
      ▼
Mac phone_assistant.py
      ├─ MiniMax：VAD → asr-1.0 → DeepSeek-Flash → speech-2.8-turbo（PCM 流式）
      ├─ 阿里云百炼：VAD → qwen3-asr-flash → qwen-flash → qwen3-tts-flash-realtime（PCM 流式）
      └─ OpenAI Realtime（可选）
```

华硕 USB-BT500 在当前链路中未使用：手机直接与 ESP32 自带蓝牙配对，Mac 只通过 USB 串口收发音频。

## 硬件与接线

- 板子上方的 Micro-USB 口标为 `POWER`，接供电并打开板上电源开关。
- 下方的 Micro-USB 口标为 `UART`，用支持数据传输的线接 Mac。当前识别为 `/dev/cu.usbserial-130`，重新插拔后编号可能变化，可用 `ls /dev/cu.usbserial-*` 确认。
- 建议 UART 直连 Mac 的 USB 口，避免经过不稳定的 Hub；串口在 USB 层反复重新枚举时先检查线材和接口。
- 手机上的蓝牙设备名称为 **LyraT Phone Assistant**。有「通话音频」开关的手机需要开启它。板端与手机直连。
- 开发板复位或重连后，如果终端一直显示「等待手机连接 LyraT Phone Assistant」，在手机蓝牙设置里点一下该设备即可重新建立 HFP 连接。
- 开发板支持保存多个已配对设备：武装后按顺序轮询已配对设备尝试连接，并优先重连上一次连接成功的设备。可用 `--bonds` 查看配对列表，用 `--clear-bonds` 清除全部配对。

## 编译与烧录固件

固件使用 ESP-IDF **v5.4.4**，目标 `esp32`，板上闪存为 8 MB。HFP 音频走 HCI 路径，由开发板通过 UART 交给 Mac。进入已激活 ESP-IDF 工具链的终端：

```sh
cd firmware
idf.py set-target esp32
idf.py build
```

烧录前确认已备份原厂固件。本项目的备份位于 `backups/lyrat-mini-before-prototype-20261221-234036.bin`，并附带 SHA-256 校验文件。烧录和运行 Mac 助手期间关闭占用该串口的监视器：

```sh
idf.py -p /dev/cu.usbserial-130 flash
```

## Mac 端环境

以下命令在项目根目录运行：

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install -r host/requirements.txt
```

依赖包括 `pyserial`、`websockets`、`httpx`、`webrtcvad-wheels`、`sherpa-onnx`；Python 3.12 自带 `audioop`。

## 配置 AI 服务

### MiniMax M Plan

在 [MiniMax 开放平台](https://platform.minimax.cn) → 订阅管理 → M Plan 复制**订阅 Key**（`sk-cp-` 开头），设置到本机环境变量（不要提交到仓库）：

```sh
export MINIMAX_API_KEY="sk-cp-..."
```

MiniMax 模式使用：

- 语音识别：默认优先使用本机 SenseVoice（见下节）；本机不可用时回退到 MiniMax `asr-1.0`（`/v1/speech_to_text`），也可用 `--asr minimax` / `--asr local` 强制选择
- 语言模型：默认 `DeepSeek-Flash`（M Plan 内的 DeepSeek V4.1 Flash，关闭思考以降低延迟），可用 `--model` 或 `MINIMAX_MODEL` 覆盖为 `MiniMax-M3.1-Flash` / `MiniMax-M4` 等
- 语音合成：默认 `speech-2.8-turbo`，使用 WebSocket 流式接口（`wss://api.minimax.cn/ws/v1/t2a_v2`）并在整通电话内复用连接，按标点把 LLM 增量文本切成分句尽早送出，流式输出 16 kHz / 8 kHz PCM
- 音色：默认 `Chinese (Mandarin)_Wise_Women`（阅历姐姐，中年女声），可用 `--voice` 或 `MINIMAX_VOICE` 覆盖

MiniMax 目前没有端到端 Realtime 语音 API，因此采用分段式流水线。默认 VAD 静音等待为 500 ms，可用 `--silence-ms` 调整。

### 阿里云百炼

在 [阿里云百炼控制台](https://bailian.console.aliyun.com) → API-KEY 管理创建 API Key，设置到本机环境变量（不要提交到仓库）：

```sh
export DASHSCOPE_API_KEY="sk-..."
```

百炼模式使用：

- 语音识别：同样默认优先使用本机 SenseVoice；本机不可用时回退到百炼 `qwen3-asr-flash`（OpenAI 兼容 `chat/completions`），也可用 `--asr bailian` / `--asr local` 强制选择，模型可用 `--asr-model` 或 `BAILIAN_ASR_MODEL` 覆盖
- 语言模型：默认 `qwen-flash`（关闭思考以降低延迟），使用 OpenAI 兼容接口 `https://dashscope.aliyuncs.com/compatible-mode/v1`，可用 `--model` 或 `BAILIAN_MODEL` 覆盖为 `qwen-plus` 等支持工具调用的模型
- 语音合成：默认 `qwen3-tts-flash-realtime`，使用 WebSocket 实时接口（`wss://dashscope.aliyuncs.com/api-ws/v1/realtime`）并在整通电话内复用会话，按标点把 LLM 增量文本切成分句提交，流式输出 16 kHz / 8 kHz PCM，模型可用 `--tts-model` 或 `BAILIAN_TTS_MODEL` 覆盖
- 音色：默认 `Katerina`（卡捷琳娜，成熟女声），可用 `--voice` 或 `BAILIAN_VOICE` 覆盖

百炼模式与 MiniMax 一样采用分段式流水线，默认 VAD 静音等待为 500 ms，可用 `--silence-ms` 调整。

### 本地语音识别（SenseVoice）

`--asr auto`（默认）在检测到本地模型时优先使用 SenseVoice，否则回退到当前服务商的 ASR。首次使用需要安装 Python 依赖并下载 int8 ONNX 模型：

```sh
# 已随 host/requirements.txt 安装 sherpa-onnx；若手工安装：
# .venv/bin/python -m pip install sherpa-onnx

mkdir -p ~/.cache/sensevoice
curl -L -o ~/.cache/sensevoice/model.int8.onnx \
  https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/model.int8.onnx
curl -L -o ~/.cache/sensevoice/tokens.txt \
  https://huggingface.co/csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/resolve/main/tokens.txt
```

模型和 tokens 路径也可通过 `--sensevoice-model` / `--sensevoice-tokens`，或环境变量 `SENSEVOICE_MODEL` / `SENSEVOICE_TOKENS` 指定。SenseVoice 支持中文、英文、日文、韩文和粤语，单句推理约 20–120 ms；很短的英文词会自动用英文模式重试一次。

之前也测试过 whisper.cpp 的 `ggml-small` 模型：速度快，但在手机窄带语音上的中文识别错误明显偏多（例如把“能听到”识别成其他内容、短句语种判断错误），因此本地 ASR 最终选用 SenseVoice。

### OpenAI Realtime（可选）

设置 `OPENAI_API_KEY` 后可使用原有的 Realtime 语音模式。默认模型 `gpt-realtime-2.1`、音色 `marin`，可用 `--model`、`--voice` 覆盖。

服务商默认按环境变量自动选择，优先级为 `OPENAI_API_KEY` → `MINIMAX_API_KEY` → `DASHSCOPE_API_KEY`；如果同时配置了多个 Key，请显式加 `--provider minimax`、`--provider bailian` 或 `--provider openai`。

## 启动与停止

### 启动

1. 接好 `POWER` 和 `UART`，打开板上电源开关。
2. 手机蓝牙连接 `LyraT Phone Assistant`，并打开「通话音频」。
3. 确认串口：`ls /dev/cu.usbserial-*`，下面命令按实际串口替换 `/dev/cu.usbserial-130`。
4. 配置 Key（例如已写入 `~/.zshrc` 时先执行 `source ~/.zshrc`），然后选择模式启动：

```sh
# 来电自动接听
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax

# 主动外呼测试
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --call 10010 --provider minimax

# 使用阿里云百炼
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider bailian
```

启动成功后终端会显示「MiniMax 语音已就绪」「阿里云百炼语音已就绪」（或「实时语音已就绪」）以及「HFP 已连接，自动接听已启用」。需要后台运行时：

```sh
nohup .venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax \
  > phone_assistant.log 2>&1 &
```

### 停止

- 前台运行：按 `Ctrl+C`。
- 后台运行：`pkill -f "host/phone_assistant.py"`，或先找到 PID 再 `kill <PID>`。
- 停止后 Mac 不再发送心跳，开发板约 1.5 秒后自动解除武装并断开受管通话音频；串口会释放。
- `--call` 外呼模式在通话结束或被 AI 挂断后会自动退出。

## 运行模式

```sh
# 只检查配对和 HFP 状态
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --probe

# 本地回声：自动接听，把通话音频直接回传
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --echo

# 板上单次回声（90 秒测试窗口）
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --board-echo

# 手动拨出电话时检测下行音频
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --board-listen

# 来电自动接听（AI 对话）
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax

# 开发板主动拨号（AI 对话），--purpose 指定外呼来意
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --call 10010 --purpose "确认对方明天下午三点是否有空参加线上会议" --provider minimax

# 同时启用：启动后先外呼一次，通话结束后继续自动接听来电
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --call 10010 --provider minimax

# MiniMax 模式保存每通电话上下行录音
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax --record recordings

# 调整 VAD 静音阈值（默认 500 ms；调小可降低延迟，但过小可能截断句子）
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax --silence-ms 500

# 查看开发板已配对设备
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --bonds

# 断开当前连接并清除开发板全部蓝牙配对（之后需要重新配对手机）
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --clear-bonds

# 查看开发板 RAM 环形日志（不切断当前业务，可随时单独执行）
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --dump-log
```

换手机时，如果之前已经配过其他手机，可先运行 `--clear-bonds` 清除旧配对，再用新手机配对 `LyraT Phone Assistant`。安卓手机同样支持：配对后请在蓝牙设备详情中打开「通话音频 / 手机音频」开关。

`--auto-answer` 运行时也可以在终端直接输入电话号码并回车主动外呼，同时保持来电自动接听。串口是独占的，不要同时启动两个 `phone_assistant.py` 进程。

终端出现「MiniMax 语音已就绪」（或「实时语音已就绪」）和「自动接听已启用」后即可拨打电话。板端诊断信息会以 `[板端] CALL 1`、`[板端] SETUP 1`、`[板端] AUDIO 3`、`[板端] DIAL_OK`、`[板端] HANGUP_OK` 等形式输出。

## 本次测试记录（2026-12-21 至 2026-12-22）

### 1. 串口与 HFP 配对

- 确认 Mac 通过 CP2102N 识别开发板，串口为 `/dev/cu.usbserial-130`。
- 原机 8 MB 闪存已备份并通过 SHA-256 校验，随后烧录原型固件。
- 修复蓝牙控制器与 HFP 音频路径不一致的问题：蓝牙控制器改为 HCI 数据路径，与 HFP 配置一致，使通话 PCM 能经 UART 送到 Mac。
- 手机配对 `LyraT Phone Assistant` 后，终端显示「HFP 已连接」。

### 2. 拨出通话下行检测

- 运行 `--board-listen`，手机手动拨打 `10010`。
- 结果：终端输出「通话已接通，HFP 16 kHz」和「开发板检测到拨出通话的下行音频」，确认 `手机 → 蓝牙 SCO → ESP32 → USB 串口 → Mac` 下行链路打通。

### 3. MiniMax 接口与模拟通话验证

- 使用 `MINIMAX_API_KEY` 分别验证 `chat/completions`、`speech_to_text` 和 `t2a_v2` WebSocket。
- 用模拟通话音频跑通完整链路：VAD 切句 → ASR 识别 → LLM 生成回复 → TTS 流式 PCM → 写回 `PLAY` 帧。
- 测试结果示例：
  - ASR：「你好，请问是张先生吗？我想咨询一下话费套餐。」
  - 助手：「您好，我是 AI 电话助手，很高兴为您服务。请问您想咨询哪方面的资费套餐？」
- 语义理解与回复生成默认模型后续切换为 `DeepSeek-Flash`（关闭思考以降低延迟），已验证流式首字约 0.7–0.8 秒，且能正常调用 `hangup_call` 工具；需要时仍可用 `--model` 切回 `MiniMax-M3.1-Flash` 或 `MiniMax-M4`。

### 4. 开发板主动拨号 AI 对话

- 固件增加 `DIAL` 帧，Mac 通过 `--call <号码>` 在 HFP 连接后发送拨号指令。
- 首次测试发现收到 `SETUP 3`（拨号振铃）时固件误清 `managed_call`，导致音频刚连接就被断开；修正状态判断后重新烧录。
- 拨打 `10010`：接通 HFP 16 kHz，ASR 识别「你好，欢迎致电中国联通。」，AI 成功生成并回传回复语音；录音转写确认下行与上行音频内容。
- 使用测试手机号码进行真实双向通话：
  - AI 开场白成功回传：「您好，我是 AI 电话助手，这是一通测试通话，请问能听到我说话吗？」
  - 对方回复「能听到」，ASR 识别后 AI 回复「好的，测试通话目前正常，请问还有什么需要帮忙？」
  - 发现并修复 TTS 末尾不足 20 ms 的音频分片导致播放无法结束、AI 一直处于“说话中”而忽略对方的问题；修复后 AI 播报完成会继续监听。
- 主动外呼挂断测试（`--call <测试号码>`）：
  - 开发板拨出后接通 HFP 16 kHz，AI 开场白回传 179444 字节；
  - 对方说「没事了，你挂掉吧。」，AI 回复「好的，再见。」并回传 44582 字节语音；
  - 板端输出 `[板端] HANGUP_OK`，随后 `AUDIO 0`、`通话音频已断开`，外呼程序正常退出；
  - 期间一次短暂噪声被 VAD 切出并识别为空，程序输出「（未识别到语音）」后继续监听，不影响对话。
- 默认模型 `DeepSeek-Flash` 主动外呼测试：
  - 接通 HFP 16 kHz，AI 开场白回传 179444 字节；
  - 对方：「你是大模型吗」→ 助手：「是的，我是基于大语言模型的 AI 电话助手。」（约 1 秒回复）
  - 对方：「你用的什么模型？」→ 助手：「这个我不太方便透露具体型号，不过我可以正常和您对话。」
  - 对方：「OK，那你挂了吧。」→ 助手：「好的，再见。」→ 回传 47184 字节 → `[板端] HANGUP_OK` → 通话断开；
  - 每轮识别到回复约 1–2 秒，可用 `--record DIR` 保存上下行录音核对。
  - 后续提示词调整：AI 可以表明自己的 AI 身份，但不再提及「测试通话」「测试电话」「演示」等说法。
  - 外呼可通过 `--purpose TEXT` 指定通话目的；未指定时默认目的为「确认通话清晰，并询问对方有什么需要帮助」，并要求模型不要编造对方背景或过往事项。
  - `--purpose` 实测（`--purpose "确认对方明天下午三点是否有空参加线上会议"`）：
    - 助手开场：「您好，我是 AI 电话助手，请问能听到我说话吗？」（未提测试）
    - 对方：「可以听见」→ 助手：「好的，想跟您确认一下，明天下午三点方便参加线上会议吗？」（直接围绕 `--purpose`，未编造背景）
    - 对方：「嗯可以」→ 助手：「好的，谢谢您确认，那就不打扰您了。」
    - 对方：「挂掉吧。」→ 助手：「好的，再见。」→ 回传 48670 字节 → `[板端] HANGUP_OK` → 通话断开

### 5. 来电自动接听与主动挂断

- 运行 `--auto-answer --provider minimax`，用另一部手机拨打绑定 LyraT 的 SIM 卡。
- 结果：
  - 终端输出「收到手机来电」并自动接听；
  - 接通后为 HFP 16 kHz，AI 播放开场白「您好，我是 AI 电话助手，请问有什么可以帮您？」；
  - 对方说话后能完成多轮问答，例如对方说「我收到电话了，你能挂掉电话吗？」，AI 正常识别并回复。
- 增加主动挂断：
  - 固件新增 `HANGUP` 帧，发送 HFP `AT+CHUP`；
  - AI 增加 `hangup_call` 工具，仅当对方明确说再见或要求挂断时调用；
  - AI 先播报道别语，等待约 0.8 秒让板上播放缓冲播完，再发送挂断指令。
- 实测对方说「你没事了，你可以挂掉吗？」：
  - AI 回复「好的，再见。」并回传 47184 字节语音；
  - 板端输出 `[板端] HANGUP_OK`；
  - 随后 `AUDIO 0`、`通话音频已断开`，通话由开发板主动挂断，自动接听程序重新进入等待状态。

### 6. 播放杂音排查与外呼验证

安卓手机外呼测试后，对方听感中出现持续“呼呼”声和偶发“呲呲”声。排查与修复过程：

1. **定位播放欠载**
   - 检查通话录音：下行（对方语音）和上行（TTS）波形本身连续，问题不在 TTS 内容。
   - Mac 端原先每 20 ms 发一个音频块，循环调度开销使实际发送速度略低于板端实时消耗；固件 `transmit_pcm()` 在播放缓冲取不到数据时补零，造成周期性欠载。
   - 调整：Mac 端改为提前约 100 ms 发送并使用 10 ms 调度；固件播放缓冲从 8 KB 增大到 16 KB。
   - 外呼 `13120657805` 复测：用户反馈“呼呼”声明显改善，但仍有偶发“呲呲”。

2. **定位串口突发写入**
   - 继续排查发现：为填满播放预缓冲，Mac 端在每段语音开头会以约 2 倍实时速度突发写入 `PLAY` 帧（约 61 KB/s），超过 460800 bps 串口的约 46 KB/s 上限，可能撑满 ESP32 UART 接收缓冲并丢帧。
   - 调整：
     - 固件 UART 收发缓冲从 4 KB 增大到 8 KB；
     - Mac 端将预填充限速到串口容量以内（16 kHz 时约每 15 ms 发送一个 20 ms 音频块）；
     - 固件新增通话结束统计 `[板端] STAT underrun=... playdrop=... rxdrop=... resync=...`。
   - 外呼复测日志：

     ```text
     [板端] STAT underrun=2/240 playdrop=0 rxdrop=0 resync=0
     ```

     串口无丢帧或帧错位（`playdrop=0`、`rxdrop=0`、`resync=0`），“呲呲”大幅减少；剩余 2 次播放欠载共 240 字节（约 7.5 ms），出现在每段语音开头。

3. **消除开头欠载**
   - 原因：每段语音开头只发一个 20 ms 音频块，下一块要等 15 ms 加串口传输时间，板端缓冲会在开头短暂见底。
   - 调整：Mac 端每段语音开头先快速预填充约 100 ms 音频，再按串口限速平滑发送。
   - 最终外呼复测（`--call 13120657805 --purpose "确认对方明天下午三点是否有空参加线上会议"`）：
     - 对方「能听到」→ 助手确认明天下午三点线上会议（首段语音回传 1289 ms）；
     - 对方「方便」→ 助手确认并道别（首段语音回传 1216 ms）；
     - 通话结束时统计：

       ```text
       [板端] STAT underrun=0/0 playdrop=0 rxdrop=0 resync=0
       ```

     - 用户反馈“呼呼”声消失，“呲呲”声基本消失，仅「下午三点方便」附近偶发一次。分析录音对应时段（约 6.54–6.59 秒）波形连续，无断点、静音缺口或单点跳变，判断为「下 / 三 / 方」齿音经 mSBC 与安卓通话链路后的残留，当前保持现状观察。

### 测试中遇到并解决的问题

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 串口每隔几秒断开并重新枚举 | CP2102N 在 USB 层掉线，线材或 Hub 不稳定 | 更换 USB 口/线材，直连 Mac 后恢复稳定 |
| 拨出通话刚接通就断开 | `SETUP 3` 事件误清出站 `managed_call`，固件主动断开音频 | 区分出站受管通话，修正状态判断 |
| AI 说完开场白后不再响应 | TTS 尾包不足 20 ms，播放等待与发送条件互相等待 | 播放任务直接发送剩余尾包，播完再恢复监听 |
| 开发板复位后手机不自动连回 HFP | 手机端未主动重连 | 在手机蓝牙设置里点一下 `LyraT Phone Assistant` |
| 10010 语音菜单停顿较长导致轮次切分 | 固定 800 ms 静音阈值会切在 IVR 句间停顿 | 实际人工通话可用；IVR 仅用于链路验证 |
| 通话中持续“呼呼”声 | Mac 端发送速度略低于实时消耗，板端播放缓冲欠载补零 | 增大板端播放缓冲，Mac 端提前约 250 ms 预填充 |
| 通话中偶发“呲呲”声 | 预填充突发写入超过 460800 bps 串口容量，UART 接收缓冲溢出丢帧 | 每段语音开头预填充约 100 ms 后限速发送，增大 UART 缓冲并增加 `STAT` 统计 |
| 提速后“呲呲”声再次明显 | 首句拆分过短（约 2 个字）导致 TTS 频繁在短碎片处拼接，分段停顿/齿音更明显 | 改为自然分句送 TTS（逗号分句至少约 7 字、去掉开头标点），保留句尾标点即时合成 |

## 延迟优化

当前已做的优化：

- VAD 静音阈值从 800 ms 降到 500 ms（`--silence-ms` 可调），减少等待对方说完的时间
- ASR 前裁剪尾部多余静音，减少上传音频长度
- **ASR 提前启动**：检测到说话结束后约 300 ms（`silence-ms - 200`）就先用当前音频发起识别，与剩余静音等待重叠；若对方在 500 ms 内继续说话则取消这次识别并继续累积音频
- TTS 在一通电话内复用同一条 WebSocket 连接，并按标点把 LLM 增量文本切成分句尽早送出，省去每轮重连和 `task_start`
- **自然分句尽早合成**：LLM 增量文本在遇到句尾标点时立即送 TTS；逗号分句至少累积约 7 个字再送，并去掉分段开头多余标点，既让 LLM 续写与 TTS 合成并行，又避免把「好的，」「谢谢，」这类过短片段单独合成造成拼接杂音（实测把首句拆分缩短到 2 个字会明显增加“呲呲”声）
- **LLM 连接预热与请求提前启动**：通话建立时先用 `GET /v1/models` 预热到 MiniMax API 的 HTTPS 连接；本地 ASR 在静音约 300 ms 时就返回文本，此时提前发起 LLM 流式请求，与剩余 VAD 静音等待重叠；如果对方继续说话则取消该请求，不会产生重复或错乱回复
- AI 播报结束后的监听恢复等待从 250 ms 降到 100 ms
- 日志输出「首段语音回传耗时 X ms」，并附带分阶段时间戳：
  ```text
  首段语音回传耗时 810 ms（ASR完成 0 ms，LLM首字 529 ms，TTS首包 806 ms）
  ```
  各时间点均相对于 VAD 判定说完的时刻，不含前面 500 ms 的静音等待。
- **本地 SenseVoice ASR**：单句推理约 20–120 ms；配合提前 300 ms 启动识别，通常在 VAD 500 ms 静音结束前就已完成，因此日志中 `ASR完成` 为 0 ms

外呼实测（`--purpose "确认对方明天下午三点是否有空参加线上会议"`）：

- 早期版本（MiniMax ASR）：首段语音回传耗时 1484 ms、1478 ms、1414 ms、2191 ms
- 加入提前 ASR 与首句尽早合成后（MiniMax ASR）：943 ms 和 1862 ms，波动主要来自 MiniMax 文件式 ASR（0.4–1.5 秒）
- 换成本地 SenseVoice ASR 后：686 ms、810 ms、829 ms、982 ms；对方语音「可以」「不方便」「明天下午5点」「不需要」均识别正确；加上 500 ms 静音等待，体感响应约 1.2–1.5 秒。该通电话板端统计 `underrun=0/0 playdrop=0 rxdrop=0 resync=0`
- 再增加 LLM 连接预热与提前发起请求后：652 ms、760 ms、787 ms（`LLM首字` 461–618 ms，`TTS首包` 比 `LLM首字` 晚约 160–190 ms，`ASR完成` 为 0 ms）；加上静音等待，体感响应约 1.15–1.3 秒
- 调整 TTS 为自然分句（避免 2 字碎片合成导致杂音）后复测：773 ms、885 ms（`LLM首字` 504 ms、478 ms，`TTS首包` 770 ms、885 ms；第三轮遇到一次 LLM 首字 1994 ms 的服务端波动），音质明显改善，板端统计仍为 `STAT underrun=0/0 playdrop=0 rxdrop=0 resync=0`

目前剩余耗时主要是 LLM 首字（通常约 0.45–0.65 秒，偶发服务端波动可到 2 秒左右）和 TTS 首包（首字后约 0.15–0.4 秒）。

后续可继续优化的方向：

- 进一步压缩 LLM 首字耗时（更快模型、更短的 system prompt/历史，或把 ASR 提前启动时间从 300 ms 再前移）
- 更快的端点检测（如结合能量和 VAD 自适应调整静音阈值，或适当调小 `--silence-ms`）
- 支持打断（全双工）

## 音频播放与杂音排查

通话中曾出现两类播放杂音，均已定位并处理：

- **持续“呼呼”声**：Mac 端播放循环按 20 ms 计时发送，实际发送速度略低于板端实时消耗，固件 `transmit_pcm()` 在缓冲见底时补零导致周期性欠载。已把固件播放缓冲增大到 16 KB（16 kHz 下约 0.5 秒），Mac 端按时间线提前预填充约 250 ms 音频。
- **偶发“呲呲”声**：Mac 端为填满播放预缓冲会以约 2 倍实时速度突发写入 `PLAY` 帧（约 61 KB/s），超过 460800 bps 串口的约 46 KB/s 上限，可能撑满 ESP32 UART 接收缓冲并丢帧。已改为：
  - 每段语音开头先快速预填充约 100 ms，吸收串口传输延迟；
  - 之后按不高于串口容量的速率（16 kHz 时约每 15 ms 一个 20 ms 音频块）平滑发送；
  - 固件 UART 收发缓冲增大到 8 KB。

固件在通话结束时输出统计信息，便于确认链路是否干净：

```text
[板端] STAT underrun=0/0 playdrop=0 rxdrop=0 resync=0
```

- `underrun=次数/字节`：Mac 正在发送音频时，板端播放缓冲见底、被迫补零的次数与字节数
- `playdrop`：板端播放缓冲已满而拒绝的 `PLAY` 帧数
- `rxdrop`：下行音频写入缓冲时被丢弃的帧数
- `resync`：串口帧同步失败的次数

最终外呼验证（`--call 13120657805 --purpose "确认对方明天下午三点是否有空参加线上会议"`）：通话正常、首段语音回传耗时 1289 ms / 1216 ms，结束时 `STAT` 四项全部为 0，此前持续的“呼呼”和大多数“呲呲”已消失。录音分析显示剩余个别“呲”的位置（如「下午三点方便」附近）在上行 TTS 波形中并无断点，属于音色齿音经 mSBC / 安卓通话链路后的残留，当前选择保持现状观察。

## Pipecat 试验实现（自定义串口 transport）

`host/phone_assistant_pipecat.py` 用 Pipecat 框架重新实现了分段式语音通话，把现有串口 PH 帧协议封装成自定义 transport：

- `SerialInputTransport` 把板端 `CAPTURE` 下行 PCM 包成 `InputAudioRawFrame`
- `SerialOutputTransport` 把 `OutputAudioRawFrame` 按原 `play_model` 的预填充（<60 ms 突发、最多提前 250 ms）与串口限速（16 kHz 每 15 ms 一帧、8 kHz 每 8 ms）写回 `PLAY` 帧
- 流水线：serial input → SenseVoice（或远程 ASR）→ 用户聚合器（Silero VAD + `SpeechTimeoutUserTurnStopStrategy`，静音阈值与原实现一致）→ LLM（MiniMax / 百炼 OpenAI 兼容接口）→ TTS（复用原 `TtsSession` / `BailianTtsSession`，保留按标点自然分句的 `ClauseAggregator`）→ serial output
- 打断依赖本期固件新增的 `FLUSH` 帧（旧固件会忽略该帧，无法清空板端缓冲）
- 支持 MiniMax / 百炼、`--record` 录音、`hangup_call` 工具挂断、外呼 `--call`；**默认开启打断**（`--barge-in`，可用 `--no-barge-in` 回退半双工）：检测到对方说话时 host 发送 `FLUSH` 帧（固件清空播放缓冲并回 `FLUSH_OK`），同时重置发送节奏并丢弃在途的旧音频块
- 对方说话但识别不出内容时（没听清/噪声），自动追问请对方再说一遍；连续追问最多 2 次（`MAX_CLARIFY_ATTEMPTS`）。对方意思不明确时，system prompt 也要求先请对方确认而不是猜测

安装与运行：

```sh
python3.12 -m venv .venv-pipecat
.venv-pipecat/bin/python -m pip install -r host/requirements-pipecat.txt
.venv-pipecat/bin/python host/phone_assistant_pipecat.py --port /dev/cu.usbserial-130 --auto-answer --provider minimax
```

无开发板仿真（FakeLink 按实时速率喂入 16 kHz WAV，并记录回传的 PLAY 音频）：

```sh
say -v Tingting -o turn1.aiff "请问你叫什么名字"
afconvert -f WAVE -d LEI16@16000 -c 1 turn1.aiff turn1.wav
.venv-pipecat/bin/python host/pipecat_sim.py turn1.wav --provider minimax
```

2026-12-30 无开发板仿真结果（本地 SenseVoice ASR + 真实云端 LLM/TTS）：

- MiniMax：多轮对话与 `hangup_call` 挂断成功，首段语音回传约 1.0–1.3 s（LLM 首字约 0.6–1.0 s，TTS 首包约 0.17–0.26 s 后），`--record` 录音正常
- 百炼：首段语音回传约 0.46 s（LLM 首字 255 ms，TTS 首包 174 ms）

2026-12-30 真实开发板验证（`--call 15905694183 --provider bailian --record`，HFP 16 kHz）：

- 对方「可以」→ 助手回复，首段语音回传 502 ms（LLM 首字 273 ms，TTS 首包 475 ms）
- 对方「你能给我讲个故事吗？」→ 讲了一个约 30 秒的小故事，首段语音回传 474 ms（LLM 首字 208 ms，TTS 首包 459 ms）
- 对方「好了，你挂了吧？」→ 助手道别，首段语音回传 468 ms（LLM 首字 217 ms，TTS 首包 424 ms），0.8 秒后发出挂断，板端 `HANGUP_OK`
- 板端统计 `[板端] STAT underrun=0/0 playdrop=0 rxdrop=0 resync=1`（出现 1 次帧重同步，其余无欠载/丢帧）
- 上下行录音保存正常（16 kHz，约 52 s / 42 s）

2026-12-30 打断（`--barge-in`）真实开发板验证（`--call 15905694183 --provider bailian`）：

- 开场白播报中对方说「喂」→ 日志「打断：已清空板端播放缓冲」+ `[板端] FLUSH_OK`，开场白被截断，重新识别并回复，首段语音回传 696 ms
- 「可以听到。」→ 回复 471 ms；两次「讲个故事」→ 回复 458/542 ms
- 道别播报中再次打断 → `FLUSH_OK`，首段语音回传 9 ms
- 通话结束统计 `[板端] STAT underrun=10/2160 playdrop=0 rxdrop=0 resync=2`（累计约 67 ms 空心帧，来自打断/清空切换瞬间）

无开发板仿真仅用于快速回归：固定音量的测试 WAV 经 `say` 合成，句内停顿较长时会被 VAD 切句，属于测试素材问题。

## 评测（evals）

`evals/` 提供无开发板回放评测：用脚本化来电方语音驱动同一条 Pipecat 流水线，记录逐轮时间戳事件，输出延迟、内容与挂断检查结果。详见 [`evals/README.md`](evals/README.md)。

```sh
# 运行全部用例（需要 DASHSCOPE_API_KEY 或 MINIMAX_API_KEY）
.venv-pipecat/bin/python evals/run_eval.py --provider bailian --asr local

# 只跑指定用例 / 查看列表
.venv-pipecat/bin/python evals/run_eval.py --case barge_in
.venv-pipecat/bin/python evals/run_eval.py --list

# 指标与检查逻辑单元测试（无需网络）
.venv-pipecat/bin/python -m unittest discover -s evals/tests -v
```

- 指标包括：首响延迟 TTFA（对方说完 → 首个回传音频）、LLM 首字、TTS 首包、打断响应延迟（检测到对方开口 → `FLUSH`）、轮次数、是否按预期挂断、禁语/关键词检查。
- 真实通话可用 Pipecat 版的 `--events logs/events.jsonl` 落盘同样的逐轮事件，用于 badcase 分析或从线上录音积累回归用例。
- 运行结果默认写入 `evals/results/<时间戳>/`（`report.md`、`summary.json`、逐用例事件日志与回传音频），全部通过退出码为 0，适合接入 CI。
- 评测也暴露并修复了一个真实问题：打断时 `SerialTTSService.on_audio_context_interrupted` 原先同步等待 TTS WebSocket 关闭，导致 `InterruptionFrame` 延迟到达输出端（仿真中约 2 s 才 `FLUSH`）；现改为后台关闭并切换新 sink，打断响应恢复到毫秒级。

## 已知限制

- 原 `phone_assistant.py` 原型为半双工轮次对话：AI 播报时会暂停向模型上传对方音频，不支持打断；Pipecat 版默认开启打断（`--no-barge-in` 可回退半双工）。
- MiniMax 分段式流水线延迟高于 OpenAI Realtime，受 VAD 静音等待（默认 500 ms）、ASR、LLM 和 TTS 影响。
- 目前没有 DTMF 按键发送能力，无法操作需要按键的语音菜单。
- AI 在对方表示结束通话（再见、挂断、关掉、没事了、不用了等结束语）时调用 `hangup_call`，对方只是停顿或仍在提问时不会主动挂断。

## 排查

- 确认当前串口：`ls /dev/cu.usbserial-*`
- 确认手机蓝牙页中 `LyraT Phone Assistant` 已连接，并打开「通话音频」。
- 观察终端 `[板端]` 诊断信息：`SETUP 2/3` 表示拨号中，`CALL 1` 表示通话中，`AUDIO 3` 表示 mSBC 音频已连接。
- 通话结束时查看 `[板端] STAT ...`：若 `underrun`、`playdrop`、`rxdrop`、`resync` 不为 0，说明播放缓冲或串口链路仍有欠载/丢帧，应优先排查 USB 串口线材、端口和 Mac 端负载。
- MiniMax 模式加 `--record recordings`，结束后会保存 `call-<时间>-down.wav` 和 `call-<时间>-up.wav`，可用 ASR 或播放器核对双向内容。

### 板端 RAM 日志

固件在内存中维护一个 8 KB 的环形日志缓冲（`board_log()`），记录时间戳（上电后毫秒数）以及：

- 启动与复位原因（`reset_reason`）
- 蓝牙初始化、已配对设备重连尝试
- HFP 协议栈状态、连接状态、音频状态、来电/拨号/通话状态
- ARM 模式切换、自动接听、音频请求、流开始/结束、超时与断开
- 所有 `[板端] NOTICE` 事件（含 `STAT` 统计）
- 配对列表、清除配对、日志读取请求

日志缓冲满时自动覆盖最旧的完整行；可用 `--dump-log` 通过串口把当前内容取回终端：

```sh
.venv/bin/python host/phone_assistant.py --port /dev/cu.usbserial-130 --dump-log
```

输出示例：

```text
[4] boot reset_reason=1 log_ring=8192
[697] bluetooth initialized, bond_cursor=0
[703] firmware ready
[2753] arm command=1 mode=1 armed=1
[2761] connect peer 20:04:F3:CD:A7:5E (index 0/2)
[3699] connection state 2 peer 20:04:F3:CD:A7:5E
[3831] call status 0 active=0
[3879] connection state 3 peer 20:04:F3:CD:A7:5E
```

为避免每次打开串口都触发开发板复位，Mac 端串口初始化时将 DTR 置为有效、RTS 置为无效，并保持该状态；读取日志不会清空缓冲，也不会复位开发板。若发生覆盖，输出末尾会提示被覆盖的字节数。
