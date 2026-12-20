# Kokoro-82M-v1.1-zh 本地 TTS 服务

OpenAI 兼容的**离线**中文语音合成服务（纯 API 服务），附带零依赖离线 WebUI 测试台。
默认监听 `0.0.0.0:11438`，采样率 24000 Hz / 单声道 / PCM16LE。

- 模型：`models/kokoro-v1.1-zh.onnx`（fp32 主力，311 MB）+ `models/voices-v1.1-zh.bin`（52 MB，**103 个音色**）+ `models/config.json`
- 运行时：Python 3.12（本机 `.venv`）+ `kokoro-onnx 0.6.1` + `misaki[zh] 0.9.4` + ONNX Runtime CPU
- 兼容性：DeskSpirit 直接改 Base URL 即可使用；默认仍返回裸 PCM
  `Content-Type: audio/pcm;rate=24000;channels=1`，原有 JSON 字段和错误码保持不变
- 融合能力：声线混合（N 声线权重）、`trim`、`uniform_style`、`chunk`、
  `GET /v1/audio/options`、内置 WebUI（`GET /` 或 `GET /ui`）

> 📄 历史性能调研见 [PERF-INVESTIGATION.md](PERF-INVESTIGATION.md)（d3180 实测与 ORT 结论）。

---

## 环境与启动

> ⚠️ 本机系统 Python 3.14 与依赖不兼容（`kokoro-onnx 0.6.1` 要求 `<3.14`，
> `misaki 0.9.4` 要求 `<3.13`），**必须使用 `.venv` 的 Python 3.12**。

> 可选依赖：`ffmpeg` 仅用于 mp3/opus/aac/wav/flac 转码与长文 jobs。缺失时服务仍可启动，
> `/v1/audio/speech` 裸 PCM（听书 App 默认格式）与流式接口正常工作，转码/长文任务返回 503。

```bash
cd ~/app/kokoro-tts-server

# 首次准备环境（只需一次）
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt

# 前台启动（默认 11438 端口，2 线程）
./run.sh
# 或自定义
./run.sh -p 11500 --threads 4 --verbose

# 冒烟测试（curl + python3）
./test_webui_api.sh

# 浏览器打开 WebUI
#   http://<本机IP>:11438/ui
```

`run.sh` 启动优先级：`$PYTHON` → `.venv/bin/python` → `venv/bin/python`。

### 关于 d3180 旧部署

本目录原在 d3180 上运行（Python 3.14 旧 `venv/`，路径 `/mnt/sdcard/app/kokoro-tts-server`）。
本次已清理旧运行产物（`venv/`、`__pycache__/`、`log/`、`out/`、`voice_probe/`），
保留 `models/`（约 471 MB），并在本机新建 `.venv/`。`systemd/kokoro-tts.service`
保持 d3180 原路径不动，仅作历史部署参考；在新机器部署时应改用新路径与 `.venv/bin/python`。

---

## 目录结构

```
~/app/kokoro-tts-server/
├── koko_server.py            主服务（标准库 + venv 依赖，单文件）
├── run.sh                    前台启动脚本（自动选择 .venv/venv）
├── requirements.txt          Python 3.12 依赖（uv pip 安装）
├── .venv/                    本机 Python 3.12 虚拟环境（git 忽略）
├── models/
│   ├── kokoro-v1.1-zh.onnx        fp32 主力模型（311 MB）
│   ├── kokoro-v1.1-zh.int8.onnx   int8 模型（109 MB，可加载但更慢）
│   ├── voices-v1.1-zh.bin         103 个音色（52 MB）
│   └── config.json                词表配置（171 个 token）
├── webui/
│   ├── index.html            离线 WebUI（无 CDN、无构建）
│   ├── app.js                Vanilla JS
│   └── style.css             响应式样式
├── out/jobs/<id>/            长文任务成品 audio.* / timings.json / job.json（git 忽略）
├── test_webui_api.sh         WebUI + API 冒烟/回归（23 项）
├── test_multibatch.sh        旧版多批时间轴回归
├── test_synth.py             单句模型冒烟/基准
├── inspect_timings.py        时间轴检查工具
├── voice_probe.py            声学特征/音色评分源码
├── bench2.py / diag*.py      历史诊断脚本
├── fetch_models.sh           重新下载模型资产
├── deploy/                   各设备启动脚本 / modeldeck 片段 / one-api 渠道说明
├── systemd/                  d3180 历史部署单元
└── PERF-INVESTIGATION.md     d3180 性能调研记录
```

---

## WebUI（`GET /`、`GET /ui`）

由 `koko_server.py` 直接托管 `webui/` 静态文件，无外部 CDN，断网可用；手机浏览器可访问。

- **顶部状态**：轮询 `/healthz`，显示模型、声线数、线程、RTF、队列深度
- **左侧参数**：单声线/混合声线切换、103 音色搜索与男女/中英筛选、
  声线混合权重编辑（任意 N 个声线）、语速、格式、停顿、`chunk`、
  `continuous` / `trim` / `uniform_style`、可选 API Key（存 localStorage）
- **Tab 单句合成**：内置测试文本（短句/数字标点/中英混读/长文）、
  同步合成播放/下载、流式 PCM Web Audio 播放、最近历史
- **Tab 时间轴 KTV**：调用 `/v1/audio/speech/timings`，按词/字级时间轴高亮，点击跳转
- **Tab 长文任务**：提交 `/v1/audio/jobs`、轮询进度、取消/删除、下载音频与 timings
- **Tab 批量测试**：多声线 × 多语速顺序请求、进度表、停止、导出 `report.json`
  （共 103 声线，全选时会有耗时提示）
- 若请求格式选 `pcm`，前端会自动补 44 字节 WAV 头以便 `<audio>` 试听/下载

---

## API

### `GET /healthz`（`/health` 同）

```json
{"status":"ok","backend":"kokoro-onnx","model":"kokoro-v1.1-zh.onnx",
 "default_voice":"zf_094","voice_count":103,"sample_rate":24000,
 "threads":2,"uniform_style":false,"timings":true,"queue_depth":0,
 "rtf_last":0.26,"error":null,
 "stats":{"requests":0,"batches":0,"audio_seconds":0.0,"synth_seconds":0.0}}
```

`status=loading` 表示模型仍在加载（本机约 3 秒，N3060 约 20 秒）。

### `GET /v1/audio/options`

返回服务能力表，供客户端/WebUI 自适应：

```json
{"object":"audio.options","ready":true,"model":"kokoro-v1.1-zh.onnx",
 "default_voice":"zf_094","male_voice":"zm_009","voice_count":103,
 "sample_rate":24000,"speed":{"min":0.5,"max":2.0,"default":1.0},
 "formats":["pcm","wav","mp3","opus","aac","flac"],
 "pauses":{"sentence_default":0.25,"clause_default":0.1},
 "limits":{"sync_chars":1000,"stream_chars":20000,"job_chars":100000},
 "supports":{"timings":true,"continuous":true,"blend":true,
             "uniform_style":true,"trim":true,"chunk":true},
 "uniform_style_default":false,"job_chunk_default":0,"threads":2,
 "models":["kokoro","kokoro-82m-v1.1-zh","tts-1","qwen3-tts","edge-tts"],
 "api_key_required":false}
```

### `GET /v1/audio/voices`（`/v1/voices` 同）

```json
{"object":"list","default":"zf_094","sample_rate":24000,
 "data":[{"id":"zf_043","name":"zf_043","gender":"Female","language":"zh-CN"}, ...]}
```

共 103 个：55 个 `zf_*` 中文女声、45 个 `zm_*` 中文男声，
以及 `af_maple` / `af_sol` / `bf_vale` 英文声线。

### `POST /v1/audio/speech` —— 同步合成

请求体（OpenAI 风格，只有 `input` 必填）：

```json
{
  "model": "qwen3-tts",
  "input": "要合成的话",
  "voice": "zf_043",
  "speed": 1.0,
  "response_format": "pcm",
  "continuous": false,
  "sentence_pause": 0.25,
  "clause_pause": 0.1,
  "trim": true,
  "uniform_style": false,
  "chunk": 0
}
```

- `voice`：
  - 单声线 id（如 `zf_043`）、OpenAI 别名（`alloy`/`nova`/…）或性别别名
    （`female`/`male`/`女声`/`男声`）；未知单声线回退默认音色，不报错（兼容 DeskSpirit 的 `serena`）
  - **混合声线语法**（融合自上游 `kokoro-tts`，扩展为 N 声线）：
    `"zf_043:60,zm_009:40"` 或 `"zf_043:60,zm_009:30,af_sol:10"`；
    权重自动归一化，必须为正数；只有一个声线时等价单声线。
    非法权重/未知组合按兼容策略回退默认音色
- `speed`：请求值按 Kokoro 支持范围夹到 `0.5–2.0`；省略时用服务端 `--speed` 默认值
- `response_format`：默认 `pcm`（裸 PCM16LE / 24k / 单声道，
  `audio/pcm;rate=24000;channels=1`），也支持 `wav` `mp3` `opus` `aac` `flac`
- `continuous`：`true` 时整段用滑动窗口合成（连贯性更好，约慢 1.4 倍）
- `trim`（默认 `true`）：去掉首尾静音
- `uniform_style`：省略时用服务端 `--uniform-style` 默认；`true` 强制所有批次用同一风格行
- `chunk`：音素批大小，`0`/省略 = 模型默认 510；范围 `1–510`（建议不要小于 200）
- 响应头：`X-Duration`、`X-Synth-RTF`、`X-Voice`、`X-Queue-Depth`

```bash
# 默认裸 PCM（DeskSpirit 兼容）
curl -X POST http://127.0.0.1:11438/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好，世界。","voice":"zf_094"}' -o a.pcm

# 混合声线 + 1.2 倍速 + mp3
curl -X POST http://127.0.0.1:11438/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好，世界。","voice":"zf_043:60,zm_009:40","speed":1.2,"response_format":"mp3"}' -o a.mp3
```

同步接口上限默认 **1000 字**（`--max-sync-chars`），超过返回 400 并提示用任务接口。

### `POST /v1/audio/speech/stream` —— 流式 PCM

`chunked` 编码，边合成边发裸 PCM（24k / 单声道 / s16le），上限默认 2 万字
（`--max-stream-chars`）。同样支持 `voice` 混合、`trim`、`uniform_style`、`chunk`。

```bash
curl -N -X POST http://127.0.0.1:11438/v1/audio/speech/stream \
  -H 'Content-Type: application/json' \
  -d '{"input":"第一句。第二句。第三句。"}' \
  | ffplay -f s16le -ar 24000 -ac 1 -nodisp -
```

### `POST /v1/audio/speech/timings` —— 时间轴（KTV 字幕）

返回 JSON（含 base64 裸 PCM）：

```json
{
  "duration": 3.454,
  "sample_rate": 24000,
  "format": "pcm",
  "words": [{"text":"你好","start":0.09,"end":0.59}, ...],
  "chars": [{"text":"你","start":0.09,"end":0.315}, ...],
  "audio_base64": "...."
}
```

- `words`：jieba 分词级时间轴，覆盖全文（G2P 归一化后的文本）
- `chars`：汉字级时间轴，只在整词为汉字且字数 == 音节数时输出，宁缺毋滥
- 支持 `voice` 混合与 `trim`/`uniform_style`/`chunk`；时间轴按实际参与合成的音素序列对齐
- 数字会转中文读法（`67` → `六十七`），全角标点转半角，英文单词整体作为一个单元

### 长文任务 API

```
POST   /v1/audio/jobs               提交，返回 202 + {id, status:"queued"}
GET    /v1/audio/jobs               任务列表（新的在前）
GET    /v1/audio/jobs/{id}          状态 + 进度
GET    /v1/audio/jobs/{id}/audio    下载成品
GET    /v1/audio/jobs/{id}/timings  下载时间轴 JSON
DELETE /v1/audio/jobs/{id}          排队中=取消，已完成=删除
```

提交参数：`input`（必填）、`voice`（支持混合）、`speed`、`format`/`response_format`
（默认 mp3）、`timings`（默认 2 万字以内为 true）、`continuous`、`sentence_pause`、
`clause_pause`、`trim`、`uniform_style`、`chunk`（省略/0 用 `--job-chunk` 默认 0=510）。

```bash
JOB=$(curl -s -X POST http://127.0.0.1:11438/v1/audio/jobs \
  -H 'Content-Type: application/json' \
  -d '{"input":"<整篇文章>","voice":"zf_043:70,zm_009:30","format":"wav","timings":true,"chunk":200}')
ID=$(echo "$JOB" | python3 -c 'import json,sys;print(json.load(sys.stdin)["id"])')

curl -s http://127.0.0.1:11438/v1/audio/jobs/$ID
curl -s -o article.wav http://127.0.0.1:11438/v1/audio/jobs/$ID/audio
curl -s -o article.json http://127.0.0.1:11438/v1/audio/jobs/$ID/timings
curl -s -X DELETE http://127.0.0.1:11438/v1/audio/jobs/$ID
```

- **交互优先**：任务在批次之间让路，有交互请求等待时暂停抢锁
- 已完成任务从磁盘恢复；进行中任务重启丢失（`out/jobs` 默认保留最近 `--jobs-keep` 个）
- `chunk` 调小可缩短单批占用、让交互请求更快插队，但批次边界会额外插入静音，
  建议不要小于 200

---

## DeskSpirit 配置

```
Base URL : http://<本机IP>:11438/v1
model    : kokoro          （或 qwen3-tts）
voice    : zf_043          （或留空；未知值自动回退默认）
合成超时 : 1500 秒
```

## 已知限制

1. 同步接口只适合短句（≤1000 字），长文请走任务队列。
2. 中英混读为"能用"级别：英文走 spacy `en_core_web_sm` + espeak 兜底，生僻词可能不准。
3. `chars` 时间轴可能缺字（严格对齐策略）。
4. 默认无鉴权；暴露到公网前请加 `--api-key`（请求头 `Authorization: Bearer <key>`）。
5. 任务不持久化进行中进度；重启后会丢失未完成任务。
6. int8 模型虽可加载，但实测比 fp32 慢，默认仍使用 fp32。

## 后续规划

更完整的开发记录、one-api（m64）接入、多设备（Termux/其他电脑）与按 chunk 分流的
高可用架构规划见 [AGENT.md](AGENT.md)。
