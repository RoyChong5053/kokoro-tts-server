# AGENT.md — 开发记录与后续高可用规划

本文档记录 `~/app/kokoro-tts-server` 本轮改造的开发流程、当前架构与验证方式，
以及下一阶段接入 m64 的 one-api、多设备（Termux/其他电脑）按 chunk 分流的高可用规划。
**规划部分尚未实现**，落地时请更新本文档。

---

## 1. 背景与目标

- 仓库位置：`~/app/kokoro-tts-server`（继续沿用，不新建统一仓库）。
- 定位：**纯 API TTS 服务**，供手机 App（DeskSpirit 等）和 Web 客户端访问；
  **不做 EPUB/PDF/CLI**。
- 模型：仅本地 `v1.1-zh`（`models/kokoro-v1.1-zh.onnx` fp32 与
  `models/kokoro-v1.1-zh.int8.onnx`，`voices-v1.1-zh.bin` 共 103 音色，
  `config.json` 171 token）。
- 融合范围：从上游 `kokoro-tts` **只融合声线混合语法**并扩展为 N 声线；
  其余 EPUB/PDF/CLI 能力不搬。
- 兼容性：DeskSpirit 零改动接入；默认仍返回裸 PCM
  (`audio/pcm;rate=24000;channels=1`)，现有 JSON 字段/错误码不变。
- 测试工具必须是 **WebUI**，不是 CLI 脚本。

## 2. 本轮开发流程（已完成）

### 2.1 清理 d3180 遗留产物

原项目从 d3180（`/mnt/sdcard/app/kokoro-tts-server`，Python 3.14）迁来。
已删除旧运行产物，保留模型：

- 删除：`venv/`、`__pycache__/`、`log/`、`out/`、`voice_probe/`
- 保留：`models/`（约 471 MB）
- `systemd/kokoro-tts.service` 保持 d3180 原路径不动，仅作为历史部署参考

### 2.2 建立本机 Python 3.12 环境

系统 Python 3.14 与依赖冲突：`kokoro-onnx 0.6.1` 要求 Python `<3.14`，
`misaki 0.9.4` 要求 `<3.13`。使用 `uv` 安装 Python 3.12 并建 `.venv`：

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
```

`requirements.txt` 固定：`kokoro-onnx==0.6.1`、`misaki[zh]==0.9.4`、
`spacy==3.8.21`、`num2words==0.5.14`、`en_core_web_sm==3.8.0`。
实测 `.venv/bin/python`（3.12.13）可加载模型：`voices=103`、`has_timings=True`、
中文 `misaki.zh.ZHG2P(version="1.1")` 与英文 G2P 可用、ONNX Runtime 1.32.0 CPU。

### 2.3 服务端改造（`koko_server.py`）

- **声线解析**：`Engine.resolve_voice_spec()` 返回 `(style_or_name, label)`；
  支持单声线/别名与 N 声线混合 `zf_043:60,zm_009:40`，权重自动归一化；
  非法输入回退默认音色以保持兼容。`resolve_voice()` 保留旧接口。
- **批处理统一**：
  - `Engine.prepare()` 支持 `str | np.ndarray` 风格向量，支持 `uniform_style` 覆盖
  - `Engine.synth_batch(..., trim=True)` 支持关闭去静音
  - 新增 `synth_full_with_known()` 返回 `(audio, sr, spoken, known_seq)`，
    供 `_post_timings` 跨批次对齐；`synth_full()` 保留旧签名
  - `_parse_speech_body` 新增可选字段 `trim`（默认 true）、`uniform_style`、
    `chunk`（0/省略=510，1..510）
- **同步 / 流式 / timings / 任务** 全部透传 `trim`、`uniform_style`、`chunk`
- **任务队列**：`Job` 保存显示标签 `voice` 与解析后的 `voice_style`，
  支持混合声线；`job.json` 记录新增字段；任务列表/详情返回 `voice` 标签
- **新增/扩展接口**：
  - `GET /v1/audio/options`：能力表（格式、语速范围、字数上限、supports 等）
  - `GET /v1/audio/voices` 增加 `language` 字段
  - `GET /healthz` 增加 `timings`、`voice_count`、`model`、`error`
  - 修复 `flac` 转码缺 `-f flac` 导致 500 的问题
- **WebUI 托管**：`GET /`、`GET /ui`、`GET /ui/*` 直接由 `koko_server.py`
  托管 `webui/`，带 `realpath` 路径穿越防护、正确 Content-Type、`Cache-Control: no-store`

### 2.4 WebUI（`webui/`，Vanilla JS/CSS，无构建、无 CDN、离线可用）

- `index.html`：响应式布局，手机可用
- `app.js`：
  - 顶部轮询 `/healthz` 状态
  - 单声线/混合声线切换、103 音色搜索/性别/语言筛选、预设声线、任意 N 声线权重
  - 参数：语速、格式（默认 wav 试听；pcm 时前端自动补 WAV 头）、停顿、`chunk`、
    `continuous`、`trim`、`uniform_style`、可选 API Key（localStorage + Bearer）
  - 单句合成播放/下载、历史记录、流式 PCM Web Audio 播放
  - 时间轴 KTV：词级/字级高亮、点击跳转
  - 长文任务：提交、轮询进度、取消/删除、下载音频与 timings
  - 批量测试：多声线 × 多语速顺序请求、进度表、停止、导出 `report.json`
- `style.css`：深色主题，窄屏单列

### 2.5 启动脚本与辅助工具

- `run.sh`：优先 `.venv/bin/python`，回退 `venv/bin/python`
- `test_webui_api.sh`：23 项 curl/Python 标准库冒烟测试，覆盖 health/options/voices、
  WebUI 静态托管与路径穿越、默认 PCM、混合声线、六种格式（含 magic 校验）、
  timings、stream、任务提交/轮询/下载/删除、400 错误处理
- `fetch_models.sh`、`test_multibatch.sh`、`test_synth.py` 改为相对路径与
  `.venv`/`venv` 兼容；`test_synth.py` 默认 fp32 并自动创建 `out/`

### 2.6 本轮验证结果

```bash
.venv/bin/python -m py_compile koko_server.py
./test_webui_api.sh        # ALL 23 CHECKS PASSED
```

- 六种格式 `pcm/wav/mp3/opus/aac/flac` 均 HTTP 200 且文件头正确
- Headless Chrome 实测 WebUI：无 JS 报错；合成/播放/下载、timings KTV、
  混合声线预览、长文任务、批量测试均通过

---

## 3. 当前架构速览

```
手机 App / 浏览器 WebUI
        │  HTTP (OpenAI 风格 + 可选 Bearer key)
        ▼
koko_server.py (:11438)
  ├─ Handler: /healthz /v1/audio/{speech,stream,timings,jobs,voices,options} /ui
  ├─ JobManager: 单 worker 线程，交互优先让路，磁盘持久化 out/jobs
  └─ Engine: ORT 单会话 + misaki G2P + style 向量混合（单进程串行推理）
        └─ models/kokoro-v1.1-zh.onnx + voices-v1.1-zh.bin
```

关键约束：

- ORT 已吃满 CPU，**单实例内部并发无收益**；任务与交互共享一个引擎锁
- `chunk` 当前是**音素批大小**（模型批上限 510），会影响长文批次边界与停顿
- 已完成任务落盘；进行中任务重启丢失
- 默认无鉴权，可用 `--api-key` 开启 Bearer 校验

---

## 4. 后续规划：m64 one-api + 多设备按 chunk 分流

> 状态：**规划，未实现**。m64 上已部署 one-api；接入前先检查其版本、渠道配置、
> 是否支持自定义 TTS 路径/超时，以及 m64 与各设备之间的网络连通方式。

### 4.1 目标

1. 以 m64 的 one-api 作为统一入口：API Key、额度、模型名映射、日志与计费。
2. 接入多台合成设备（Termux 手机、其他电脑、本机等），统一暴露同一个
   OpenAI 兼容 `kokoro`/`qwen3-tts` 模型名。
3. 长文本按**句/段 chunk** 拆分到多设备并行合成，再按顺序拼接/流式返回，
   提升吞吐并实现单设备故障自动重试/切换，提高可用性。
4. 保持现有 DeskSpirit/WebUI 请求格式与默认裸 PCM 兼容。

### 4.2 为什么不能只靠 one-api 渠道轮询

one-api 的负载均衡粒度是**整次 HTTP 请求**（渠道级轮询/权重），无法把**同一段长文**
拆成多个 chunk 分给不同设备，也无法合并多个设备的音频/时间轴。因此建议：

```
客户端 / WebUI
      │  Bearer key (one-api 发放)
      ▼
m64: one-api  ── model=kokoro/tts-1/qwen3-tts 映射到渠道 ──►  m64: kokoro-broker
                                                              │  设备注册 / 健康检查 / chunk 调度
                                                              │  合并 PCM / timings / 任务状态
                              ┌───────────────────────────────┼───────────────────────────────┐
                              ▼                               ▼                               ▼
                     worker: 本机电脑                 worker: Termux 手机 A            worker: Termux 手机 B
                     koko_server --api-key            koko_server --api-key            koko_server --api-key
```

- **one-api**：对外统一鉴权、额度、日志、模型名映射；渠道指向 `kokoro-broker`
  （短请求可直接指向单个 worker，但为了 chunk 分流与透明故障切换，建议统一走 broker）。
- **kokoro-broker**（新组件，部署在 m64 或能访问所有 worker 的机器）：
  - 对外提供与 `koko_server.py` 兼容的 `/v1/audio/speech`、`/stream`、`/timings`、
    `/v1/audio/jobs*` 子集
  - 内部维护设备注册表、健康状态、队列深度、能力（模型 hash、音色表版本、格式支持、采样率）
  - 负责文本切分、chunk 调度、重试、排序、拼接、时间轴偏移、任务状态持久化
- **worker**：现有 `koko_server.py`（尽量少改），开启 `--api-key`，只暴露在内网/VPN。

### 4.3 设备注册与发现

建议 broker 增加内部管理 API（仅内网/管理 key 可访问）：

```
POST /internal/workers/register   {id, url, api_key?, models, model_hash, voice_hash,
                                   sample_rate, max_concurrency, max_chars, weight, tags}
POST /internal/workers/{id}/heartbeat  {queue_depth, rtf_ema, cpu?, mem?}
GET  /internal/workers            设备列表与健康状态
DELETE /internal/workers/{id}     摘除设备
```

- 启动时静态配置（JSON/YAML）优先，后续可加心跳自动摘除/恢复。
- 每台设备 `max_concurrency=1`（Kokoro/ORT 吃满 CPU，并发只会拖慢）；调度按
  “健康 + 队列深度 + 权重/实测 RTF”选路。
- 强校验 `model_hash`/`voice_hash`/`sample_rate` 一致，避免不同版本模型混拼导致音色/电平跳变。
- Termux 注意：Python 3.12、`onnxruntime` aarch64 wheel 可用性、线程数按核心数限制
  （通常 1–2）、保持前台服务/唤醒锁、限制内存，必要时降级只接短 chunk。

### 4.4 按 chunk 分流的切分与调度

这里需要区分两个“chunk”概念，避免混淆：

| 概念 | 层级 | 说明 |
|---|---|---|
| `chunk`（现有字段） | 单 worker 内部 | 音素批大小 1..510，默认 510；影响单批推理时长与批间停顿 |
| `segment`（规划） | broker 分布式层 | 把长文按句/段切成的可独立合成片段，分发到不同 worker |

- **切分策略**：
  - 优先在句末标点（。！？；换行）切，其次逗号；不切数字、英文单词、URL、引号内部
  - 每个 segment 控制在目标字符数（例如 60–200 字，或音素数上限），过短片段合并，
    过长再细分；保留原始标点与相邻停顿计算
  - 需要 timings 时保留原文 offset 映射，最终把 segment 时间轴整体平移
    `offset += 前序音频时长`，并补上拼接停顿；词/字级对齐逻辑复用现有 `Aligner`
- **一致性要求**：
  - 同一任务的 `voice`（含混合表达式）、`speed`、`sentence_pause`、`clause_pause`、
    `trim`、`uniform_style` 必须传给所有 segment
  - 同一 segment 可重试到不同 worker；不同 worker 的模型/音色文件必须哈希一致
  - 在句末切分并显式插入 `sentence_pause`，减少跨设备音色/韵律不一致感
  - 格式最好由各 worker 统一输出 **裸 PCM**，由 broker 最终统一编码一次（避免
    mp3/aac 等有损编码拼接产生帧边界问题）；opus/ogg 流式需额外封装器，首期可不做
- **调度**：
  - 任务队列（长文）与同步请求分开优先级；长文按 segment 派发，worker 本地可继续用
    默认 `chunk=510`（或 200 供交互让路）
  - 支持按设备权重派发；某设备失败自动重试其他健康设备（幂等：segment 级结果缓存）
  - 同步请求在总 segment 数较少时仍可单设备完成，避免不必要的跨设备切换；
    超过阈值才并行分流
- **拼接与流式**：
  - 非流式：按 segment 序号收集 PCM → 顺序拼接 → 统一转码（一次 ffmpeg）→ 返回
  - 流式：完成顺序可能乱序，用**重排序缓冲**（reorder buffer）按序下发；
    若某段长期未完成，可回退重试到其他设备或降级单设备重合成
  - 每段记录 `duration`、`rtf`、`worker_id`，写入任务元数据便于排查

### 4.5 高可用与容错

- **健康检查**：broker 定期 GET `/healthz`（超时/连续失败摘除，恢复后探测加回）；
  检查 `status=ok`、模型 hash、voice_count。
- **超时与重试**：短句同步请求快速超时并尝试备用设备；长文 job 以 segment 为单位超时重试；
  单段失败超过阈值任务标 `error` 并保留已完成中间结果（可选续做）。
- **熔断**：设备连续失败进入熔断冷却，避免把任务持续派给坏节点。
- **降级**：所有远端不可用时，fallback 到 m64 本地或指定主设备；保证至少单点可用。
- **幂等/去重**：segment 任务带 `job_id + segment_index + attempt`，worker 结果缓存，
  避免重试导致重复音频片段。
- **持久化**：broker 保存任务/segment 状态到磁盘（SQLite 或 JSON 文件），
  broker 重启后可恢复已完成 segment 与排队元数据；进行中 segment 重新派发。
- **观测**：`/healthz` 汇总设备数/在线数/队列深度/各设备 RTF；
  可选 `/metrics`（Prometheus 文本）记录 job/segment 耗时、失败率、重试数。
- **安全**：one-api 对外发 token；broker 与 worker 仅监听内网或 Tailscale/WireGuard，
  worker 强制 `--api-key`；如公网暴露需 TLS 反代与限流。

### 4.6 分阶段落地与验收

| 阶段 | 内容 | 验收 |
|---|---|---|
| P0（已完成） | 本地 v1.1-zh 服务 + 混合声线 + WebUI + 冒烟 | `test_webui_api.sh` 全绿 |
| P1 | m64 部署 `kokoro-broker` 单设备代理，one-api 建渠道指向 broker | DeskSpirit 经 one-api 合成成功，默认 PCM 兼容 |
| P2 | worker 注册/健康检查/多设备整段轮询（先不拆文） | 停掉一个 worker 请求自动切换，无 5xx |
| P3 | 句级 segment 切分 + 并行调度 + 顺序拼接 + timings 偏移 | 长文在 2+ 设备并行，输出时长/时间轴与单设备一致（误差在 1 帧内） |
| P4 | 流式重排序、重试/幂等、熔断降级、任务持久化 | 故障注入测试通过；broker 重启可续跑/查询 |
| P5 | 指标、设备权重、缓存、Termux 真机调优 | 压测 RTF/吞吐提升，日志可定位每段来源 |

建议先写 broker 的 segment 切分与拼接单元测试（固定 PCM 假 worker），再接真机；
所有新接口保持现有字段兼容，新增字段一律可选。

### 4.7 接入前 checklist（m64 / one-api）

- [ ] m64 上 one-api 版本、数据库/配置路径、现有渠道与超时设置
- [ ] one-api 是否允许自定义 TTS 渠道（或需用 OpenAI 兼容 channel 指向 broker）
- [ ] m64 到各 worker 的网络（局域网/Tailscale）、端口与防火墙
- [ ] 各 worker 硬件/模型文件一致性（sha256）、Python 3.12 环境可运行
- [ ] one-api/ broker / worker 的 API Key 管理与日志脱敏
- [ ] 长文任务超时（现有 DeskSpirit 1500s）与 one-api 请求超时对齐
