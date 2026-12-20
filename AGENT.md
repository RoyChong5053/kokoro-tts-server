# AGENT.md — 开发记录与后续高可用规划

本文档记录 `~/app/kokoro-tts-server` 本轮改造的开发流程、当前架构、验证方式，
以及 2026-12-17 已落地的多设备部署知识（modeldeck + one-api + 手机 App 接入）。
原第 4 节的 broker 规划为历史方案，实际落地方式与踩坑见第 5 节。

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

> 状态：**历史规划（broker 方案未采用）**。实际落地是「手机 App 按 chunk 请求 →
> m64 one-api 多渠道分流 → 各设备 modeldeck → koko_server」，多设备部署与实测知识见第 5 节。
> 原规划中关于整次请求粒度、broker 拆分/拼接的讨论仍可作为后续演进参考。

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

---

## 5. 多设备部署知识（2026-12-17 已落地）

### 5.1 实际架构与请求链路

```
手机听书 App（按 80 字 chunk 并发预取 2 路）
  │ OpenAI 兼容 /v1/audio/speech（不发送 speed，本地播放端变速）
  ▼
m64 one-api :3000（统一 API Key / 渠道分流 / 日志）
  │ 每个 chunk 一次 HTTP 请求；priority 分层 + 同层 weight 随机
  ▼
各设备 modeldeck :12688（entries.yaml 管理子进程 TTL/健康检查）
  │ 仅监听 127.0.0.1，由 modeldeck 拉起/复用
  ▼
koko_server.py（单进程串行推理，fp32 模型，统一参数）
```

- 不做 EPUB/PDF/CLI；服务保持纯 API；继续用 `~/app/kokoro-tts-server`。
- 各设备统一合成参数：`--speed 1.0 --voice zf_043 --uniform-style`。
  手机 App 不发送 `speed`（one-api / 某些 TTS 会 400），语速在 App 本地 AudioPlayer 处理；
  默认语速不一致会导致逐 chunk 变调/变速。
- 模型统一用 fp32：int8 在旧 onnxruntime 上报 `ConvInteger(10)` 未实现
  （`Could not find an implementation for ConvInteger`），不要启用 int8。

### 5.2 设备清单（2026-12-17 实测）

| 设备 | 角色 / 系统 | modeldeck 地址 | one-api channel | priority / weight | 11435/koko 端口 | 线程 | 实测 76~84 字耗时 |
|---|---|---|---|---|---|---|---|
| 本机 LOQ | x86_64 主力 | `http://192.168.10.1:12688` | 80 `TTS-LOQ` | 2 / 1 | 11440 | 2 | ~6–10s |
| m64 | x86_64（也跑 one-api） | `http://192.168.10.2:12688` | 81 `TTS-M64` | 1 / 1 | 11440 | 2 | ~52s |
| d3180 | x86_64 Celeron N3060 2核 | `http://192.168.100.38:12688` | 82 `TTS-D3180` | 1 / 1 | 11438 | 2 | ~90–140s |
| gt20 | Termux 8核 | `http://192.168.100.242:12688` | 83 `TTS-GT20` | 2 / 1 | 11435 | 4 | ~11–19s（并发时偶到 25s） |
| lgv35 | Termux 6核 | `http://192.168.100.252:12688` | 84 `TTS-LGV35` | 1 / 1 | 11435 | 4 | ~44s |
| mate10 | Termux uid u0_a206 | `http://192.168.100.22:12688` | 85 `TTS-MATE10` | 1 / 1 | 11435 | 4 | ~44s（冷启动 21s） |

- **分流策略**：快节点 80/83 `priority=2` 主用；慢节点 81/82/84/85 `priority=1` 作为
  fallback（快节点都不可用/被排除时才命中）。原因：慢节点单块 44–140s 远超一块音频
  15–20s 的播放时长，同优先级随机命中必然导致 App 缓冲耗尽停播。
- one-api 选择逻辑：先在最高 priority 层内按 weight 随机；失败重试时排除已失败渠道，
  再取剩余渠道中的最高 priority 层，层级内按 weight 随机。
- 维护时避免在手机播放中重启 one-api：在途请求会 `unexpected end of stream`，App 会
  显示朗读失败，重新点 ▶ 可续播（已合成 chunk 有磁盘缓存）。

### 5.3 modeldeck 部署模板

每个设备一个 `~/LLM/kokoro-tts.sh`（Termux 路径为
`/data/data/com.termux/files/home/...`；executable 权限 + 必要时 chcon）：

```bash
#!/data/data/com.termux/files/usr/bin/bash
set -euo pipefail
cd /data/data/com.termux/files/home/kokoro-tts-server
export PYTHONUNBUFFERED=1
exec ./venv/bin/python koko_server.py \
    --host 127.0.0.1 -p 11435 --threads 4 --jobs-keep 30 \
    --speed 1.0 --voice zf_043 --uniform-style "$@"
```

x86 设备把解释器换成对应 venv/系统 python 与端口（本机 11440，d3180 11438，m64 11440）。
`entries.yaml` 追加（先备份 `.bak-<日期>`）：

```yaml
    - id: kokoro-tts
      name: Kokoro 82M TTS
      aliases: [tts, speech, kokoro, kokoro-tts, kokoro-82m-v1.1-zh, tts-1]
      script: /data/data/com.termux/files/home/LLM/kokoro-tts.sh
      mode: server
      host: 127.0.0.1
      port: 11435
      ready:
        type: http
        path: /healthz
        pattern: '"status": "ok"'
        timeout: 600
      placement: cpu
      ttl: 120
      tags: [tts, speech]
```

- modeldeck 即使 `entries.yaml` 里 `token: ""`，调用仍需
  `Authorization: Bearer <本机 ~/modeldeck/.env 的 DECK_TOKEN>`；不要把 token 写进日志/回复。
- 新版本支持 `POST /api/config/reload`（返回 `reloaded:true`）热加载；m64 旧版没有该路由，
  需 `systemctl --user restart modeldeck`（并在 `/v1/models` 确认出现 `kokoro-tts`）。
- 验证：`/healthz` 返回 `status ok`，经 modeldeck `/v1/audio/speech` 返回 200 且
  `Content-Type: audio/pcm;rate=24000;channels=1`（可写 `$HOME/...pcm`，Termux 没有 `/tmp`，
  临时文件用 `$HOME/` 或 `$PREFIX/tmp/`）。

### 5.4 Termux / 设备环境坑

- **Python/venv**：Termux 系统 Python 3.14；在设备上用
  `python3 -m venv --system-site-packages venv`，再从 gt20/lgv35 拷贝
  `venv/lib/python3.14/site-packages`（约 47 项/202MB）即可运行
  `kokoro_onnx 0.6.1` / `misaki 0.9.4`；系统包提供 `onnxruntime`（1.31/1.32）。
  本机则用 `uv venv --python 3.12 .venv` + `requirements.txt`。
- **espeak**：Termux 需要 `pkg install -y espeak`（提供 `espeak`/`espeak-ng`）；
  lgv35 的默认 apt 源异常时切到 `ro.mirror.flokinet.net`（备份 sources.list.bak-20261217）。
- **ffmpeg 可选**：`koko_server.py` 启动时找不到 ffmpeg 只 warning，裸 PCM 同步合成正常；
  mp3/opus/aac/wav/flac 等非 PCM 格式与 `/v1/audio/jobs` 返回 503（`unavailable_error`）。
  手机听书走裸 PCM，因此 Termux 无 ffmpeg 也能部署。`test_webui_api.sh` 23 项全过；
  无 ffmpeg 模式用 `--ffmpeg /nonexistent/ffmpeg` 验证过 PCM 200 / mp3+jobs 503。
- **SELinux**：lgv35 的 ssh shell 是 magisk 上下文，新建文件缺少 app data categories，
  modeldeck（untrusted_app 上下文）无法读取/执行，需：
  `chcon -R u:object_r:app_data_file:s0:c185,c256,c512,c768 ~/kokoro-tts-server ~/LLM/kokoro-tts.sh ~/.config/modeldeck`
  （类别按设备 uid 调整）。mate10 ssh 与 modeldeck 同为
  `u:r:untrusted_app_27:s0:c206,c256,c512,c768`，无需 chcon。
- **mate10**：`pkg upgrade` 修复 onnxruntime 后曾导致 Termux sshd 连接 reset；
  重启 sshd/设备后恢复。设备 IP 可由 `ip -4 addr` 确认（当前 192.168.100.22）。

### 5.5 one-api 运维要点（m64）

- 路径：`~/app/one-api`（Laisky fork），DB `data/one-api.db`，环境文件 `.env`
  （备份 `.env.bak-20261217-kokoro`）。
- `RELAY_TIMEOUT` 由 120 调到 **300**（one-api 音频转发只读全局 RelayTimeout）。
  修改后 `sudo -n systemctl restart one-api`，等约 5–8s `/api/status` 返回 200；
  日志 `journalctl -u one-api`。
- 音频 channel 规范（80–85 相同）：
  - `type=50`、`models="kokoro-tts,kokoro"`、`model_mapping={"kokoro":"kokoro-tts"}`
  - `config` JSON：`{"auth_type":"personal_access_token","api_format":"chat_completion","supported_endpoints":["audio_speech"],"local_model":true}`
  - `local_model:true`：本地模型失败不会被 one-api 自动停用，必须依靠 priority/健康探测。
  - channel 的 `key` 必须是对应设备的 modeldeck DECK_TOKEN（各设备不同），不能复用别的设备 key。
- `SYNC_FREQUENCY` 默认 **120s**：直接改 SQLite 的 weight/priority 后需等 2 分钟或
  （暂停手机播放后）重启 one-api 才生效；改完用非敏感查询确认。
- 管理 API：`Authorization: Bearer <users.id=1 的 access_token>`；
  `POST /api/channel/` 新增、`PUT /api/channel/` 更新（**PUT 响应会回显 key，输出务必过滤**）、
  `GET /api/channel/test/:id` 对 kokoro 会请求 `/v1/chat/completions`，返回
  “未找到路径: /v1/chat/completions” 表示鉴权/连通通过（不是失败）。
- 安全查询：**禁止 `select * from channels`**（含 key）；只查
  `id,name,type,status,priority,weight,base_url,models,model_mapping,group,config,used_quota`。
  `logs` 表字段是 `model_name`（不是 `model`），常用
  `select id,channel_id,model_name,type,elapsed_time,created_at from logs where id>... order by id;`
- 已修安全/功能问题：`relay/controller/audio.go` 不再透传上游 `Set-Cookie`
  （避免泄露 modeldeck 会话），commit `1ee5e75e` 已 push；旧二进制备份
  `build/bin/one-api.bak-20261217-kokoro`。
- 故障转移已实测：占用 lgv35 11435 端口模拟失败时 one-api 收到 502 后自动重试其他 channel，
  8/8 客户端请求最终 200；清理占位后恢复。

### 5.6 手机 App（audio-book-tts）缓冲与接入知识

- profile：`one-api-kokoro`，base 为 m64 one-api 的 Tailscale 地址
  `http://100.116.75.51:3000/v1`，model `kokoro-tts`，voice `zf_043`；
  局域网直连 `http://192.168.10.2:3000`。App 按 `base+model+voice+文本` 缓存音频
  （磁盘 `Android/media/com.roychong.audiobook/books/<bookId>/chunks/`）。
- 旧版停播根因：单预取线程串行 + 播放通道只提前 1 块；慢设备（44–140s/块）随机命中后
  堵住后续全部预取，而一块音频仅约 15–20s，缓冲耗尽即停。
- 已实现（commit `2966a7d` 已 push）：
  - `ReadingController.kt`：2 个并行预取 worker（`nextFetch` 分配，`completed` 集合推进
    连续 `synthIndex`，预取窗口 `plannedBufferMs` 计入在途估算）；播放通道提前垫最多
    4 块/45s；每块最多 3 次尝试（退避 600ms）；watchdog 兜底取消 + 换 channel 重试
    （urgent 45s+300ms/字，约 69s@80 字；relaxed 90s+350ms/字，约 118s@80 字）；
    所有在途 canceller 统一取消。
  - `TtsClient.kt`：`Canceller.isCancelled`，取消后不触发传输层自动重试。
- 构建/安装：`./gradlew :app:assembleDebug`，APK 在
  `app/build/outputs/apk/debug/app-debug.apk`。本机 Gradle 默认用
  `~/.android/debug.keystore`，但手机已装版本用 `~/.config/.android/debug.keystore`
  （SHA256 `480ad94f...`），直接 `adb install -r` 会 `INSTALL_FAILED_UPDATE_INCOMPATIBLE`；
  需用 apksigner 以旧 keystore 重签（`--ks ~/.config/.android/debug.keystore --ks-pass pass:android
  --key-pass pass:android --ks-key-alias androiddebugkey`）再 `adb install -r`，可保留书库/prefs。
- 实测验收（第九章新文本）：播放进度 8/275→27/275 连续前进，无缓冲/失败提示；
  25 个请求只命中 80（16 次，均 7.4s，max 12s）与 83（9 次，均 15.0s，max 25s）；
  logcat `ReadingController` 无 hedge/失败日志。
- 排查命令：`adb logcat -d | grep -E "ReadingController|AudioPlayer|TtsClient"`；
  勿直接打印手机 prefs（含 API key）。

### 5.7 验证与提交记录

```bash
cd ~/app/kokoro-tts-server
.venv/bin/python -m py_compile koko_server.py
./test_webui_api.sh                       # ALL 23 CHECKS PASSED
BASE_URL=http://127.0.0.1:<port> ./test_webui_api.sh

# 无 ffmpeg 模式（Termux 设备等价场景）
.venv/bin/python koko_server.py -p 11995 --ffmpeg /nonexistent/ffmpeg
# PCM 200；response_format=mp3 503；/v1/audio/jobs 503
```

- `kokoro-tts-server`：`7dfdfb8`（ffmpeg 可选）已 push。
- `one-api`（m64）：`1ee5e75e`（音频响应过滤 Set-Cookie）已 push。
- `audio-book-tts`：`2966a7d`（并行预取/缓冲/重试）已 push。
- 计划与实测流水：`/tmp/opencode/tts-ha-plan.md`（临时文件，部署事实以本文档为准）。
- 安全红线：不打印/写入 `~/.git-credentials`、one-api key/token、modeldeck DECK_TOKEN、
  手机 prefs 里的 API key；不 `select * from channels`。

### 5.8 音频格式压缩：Opus 32k（2026-12-17 已实施）

**动机**：默认裸 PCM16 24 kHz 单声道 = 48 KB/s（384 kbps），一个 80 字块约 700 KB，
10 小时的书约 1.6 GB。App 已有永久 chunk 缓存，只有首次听新文本走网络。

**服务端能力**：`koko_server.py` 已有 `response_format` / `format` 参数，支持
`pcm / wav / mp3 / opus / aac / flac`，由 ffmpeg 转码（`opus` 固定 `-ar 48000 -b:a 32k`，
Content-Type `audio/ogg`）。缺 ffmpeg 时非 PCM 返回 503。
- 2026-12-17 已确认 6 台设备全部有 ffmpeg + libopus/libmp3lame/aac/flac；
  **lgv35 原先没有 ffmpeg**，且 `pkg install -y ffmpeg` 后 `ffmpeg` 报缺 `libssl.so.4`
  （openssl 3.6.5，需 4.1.1）与 `libjxl.so.0.13`。修复方法：Termux 非交互处理 conffile
  `export DEBIAN_FRONTEND=noninteractive; pkg install -y -o Dpkg::Options::="--force-confold" openssl`,
  再 `pkg install -y --reinstall libjxl`，最后 `dpkg --configure -a`；验证
  `ffmpeg -encoders | grep libopus`。
- one-api `relay/controller/audio.go` 用 `common.GetRequestBody` 取原始 body 再转发，
  **请求体里的 `response_format` 会原样透传**到 modeldeck → koko_server，无需改 one-api。
- 实测同一段 8.2s 语音：PCM 约 393 KB，Opus 32k 约 32 KB（~12×）；App 实际缓存块
  52–70 KB（对应 15–20s PCM 约 700–960 KB）。

**手机 App（commit `7ba6a1d`，`~/mycode/audio-book-tts`，已 push）**：
- 设置 → 音频格式（`TtsFormat`: AUTO/OPUS/FLAC/MP3/AAC，保存在 `tts_format`，
  默认 AUTO 不带参数）；手机 profile `one-api-kokoro` 已选 **Opus 32k**。
- `TtsClient` 在非空时给请求体加 `"response_format": <format>`。
- 新增 `tts/AudioDecode.kt`：把压缩块写临时文件 → `MediaExtractor` + `MediaCodec`
  解码为 PCM16 单声道 → 48 kHz 降采样到 24 kHz（相邻两采样取平均），与原有 24 kHz
  PCM 缓存保持同采样率，避免相邻块切换 AudioTrack 采样率导致重建/中断。
  - 坑：`dequeueInputBuffer/dequeueOutputBuffer` 的 timeout 不要用 10ms——Ogg Opus
    一包 20ms，每个包白等 10ms 会让 8s 音频解码拖到 11s；改成 0 超时 + 无进展时
    `Thread.yield()` 后约 0.7–2.1s/块（旧手机 MediaCodec 每包 binder 开销为主）。
- `ReadingController` 在 `fetchChunk` / `getCached` 统一经 `playableEntry()` 解码；
  磁盘缓存仍存压缩原始字节（chunkKey 未改，旧 PCM 缓存与新 Opus 缓存可共存，
  `contentType` 自描述）；`decodedCache` LRU(16) 复用已解码 PCM，避免预取线程
  （算时长）与播放线程重复解码。
- 实测（第十章新文本 341 字）：进度 4/341→49/341 连续前进，无“缓冲中/合成中/朗读失败”；
  12 个 one-api 请求仍只命中 channel 80/83；logcat 无 ReadingController 失败日志；
  暂停再续播可从缓存恢复（首块解码约 1–2s 后起播）。
- 提示：`AudioDecode` 的 `Media Quality Service not found` 是系统 MediaCodec 的
  benign 日志；每次解码会打一条 `I AudioDecode: decoded ... in ...ms` 便于排查。

### 5.9 预取/慢设备缓冲策略重构（2026-12-17，commit `a5ab94d`）

**背景**：手动关掉快 channel（80/83 置 status=2）让慢设备扛时，旧版 App 会因
watchdog hedge 超时主动 `disconnect()` 慢请求（报 `Socket closed`）、重试 3 次后
`朗读失败`；而且预取只在点播放后才启动，暂停就取消，30 分钟预读形同虚设。

**新行为（`~/mycode/audio-book-tts`，已 push）**：
- **删除 hedge/watchdog 强制取消**：慢请求只受 HTTP 连接自身影响，不再被 App 定时掐断；
  `timeoutFor` 下限提到 600s（封顶 1800s），超时也只会走自动重试而非报错。
- **无限重试**：`fetchChunkWithRetry` 对超时、`Socket closed`、HTTP 408/409/429/5xx
  等无限退避重试（1s 起线性增至 10s），并置 `s.trouble=true` 供 UI 提示“可能算力不足或
  网络问题”；只有未配置或 HTTP 4xx（除 408/409/429）等配置错误才 `fail()` 报错。
- **打开书籍即后台预取**：`createSession()` 在 `openBook`/`moveTo` 时就创建并启动
  3 个预取线程（`PREFETCH_THREADS=3`），即使没按播放也按 `preloadMinutes()`（1–60，
  手机现设 30 分钟）填缓存；手动暂停只停播放线程/扬声器，**预取会话保留继续填充**；
  `stop()`（通知栏停止）/换书/切章/`release()` 才取消会话。
- **预取不再解码**：预取阶段只检查/落盘原始压缩字节，时长用 Opus 码率换算
  （bytes/4 ms，32kbps≈4000B/s）或字数估算；真正喂给扬声器前才 `AudioDecode` 解码并
  用实际时长修正（避免打开书就把 30 分钟缓存全部解码一遍）。
- **缓冲不足自动暂停/恢复**：`AudioPlayer.Speaker` 在真正 underrun 时先
  `report(force=true)` 对齐播放头，再回调 `onBuffering(true)`；`ReadingController`
  进入 `buffering` 状态：停扬声器/播放线程但保留预取，弹出全屏缓冲提示（呼吸灯动画），
  等待 `bufferAheadMs >= min(5 分钟, preloadTarget)` 或剩余全部就绪
  （`resumeThresholdMs()`，下限 30s）后**自动从断点续播**；不报错、不杀请求。
  等待期间用户可点“暂停等待”（`pause()`）取消自动恢复但预取继续。
- **UI**：`PlayerState` 新增 `prefetching / retrying / resumeTargetMs`；ReaderActivity
  播放前/暂停时用 `tvStatus` 以主题 accent 色显示“缓冲中… 已预读 mm:ss / 目标”并做
  1.8s 呼吸 alpha 动画；`preloading`（按播放后等首块）与 `buffering`（自动暂停等缓冲）
  用全屏遮罩（`overlayPreload` + `overlayContent` 呼吸动画、ProgressBar），文案区分
  “正在缓冲…准备就绪后自动开始”/“缓冲中…播放已暂停 已缓冲 x/5:00 + 算力/网络提示”，
  按钮文案“取消”/“暂停等待”。
- **实测（手机，80/83 已手动 status=2，仅 81/84/85 慢设备在扛）**：
  - 打开书籍未按播放：`tvStatus` 显示“缓冲中… 已预读 0:01 / 30:00”（呼吸动画）；
    one-api 日志只命中 channel 81/84/85，单块 58–85s（偶到 123s）。
  - 点播放：遮罩显示“正在缓冲… 已缓冲 0:01 / 30:00 准备就绪后自动开始播放”，
    首块约 62s 就绪后开始播放，进度连续到 276/341。
  - 慢设备跟不上再次见底：**未报错**，自动弹出“缓冲中… 播放已暂停 已缓冲 0:00 / 5:00
    正在预读后面的内容，达到目标后自动继续播放”，缓冲继续涨到 0:47 / 5:00。
  - 点“暂停等待”：遮罩消失，回到“缓冲中… 已预读 0:47 / 30:00”静默预读；
    force-stop App 后 one-api 不再新增请求。
- 注意：手机设置里的预读取是 30 分钟；缓冲暂停后的自动恢复目标是 5 分钟（可在
  `ReadingController.RESUME_BUFFER_MS` 调整），若 preload 设得小于 5 分钟则按 preload 目标。

---

## 6. 设备特调脚本归档与 LOQ CUDA 双入口（2026-12-20）

- 仓库新增 `deploy/`：`deploy/README.md` 汇总全部设备参数；`deploy/devices/<device>/`
  保存各设备实际运行的 `kokoro-tts.sh` 与 modeldeck `entries.yaml` 片段；
  `deploy/one-api/kokoro-tts-cuda-channel.template.json` 是 m64 one-api 新渠道模板
  （key 为占位符，不含任何真实 token）。
- 调优差异：LOQ/gt20/lgv35 `--threads $(nproc --all)`；lgv35 额外 `KOKO_ORT_SPIN=1`；
  m64 `--threads 2`；d3180 `OMP_NUM_THREADS=2 --threads 2 --nice 10`；mate10
  `--threads 4`（cpuset 限制）；d3180 不做核显加速。
- LOQ 双 entry：
  - `kokoro-tts`（CPU，`~/LLM/kokoro-tts.sh`，11440）保留共享 alias，作为 one-api
    priority 1 的 `TTS-LOQ` fallback。
  - `kokoro-tts-cuda`（GPU，`~/LLM/kokoro-tts-cuda.sh`，11441）设置
    `KOKO_ORT_EP=cuda`，`LD_LIBRARY_PATH=/opt/cuda/lib64:$HOME/.local/lib/kokoro-cuda`；
    modeldeck `resources: {vram_mb: 1200, ram_mb: 1400}`、`manual_resources: true`、
    `on_no_fit: reject`、`evict_others: false`。CUDA 实测冷启动约 4.6s，稳态约 0.29s，
    显存约 1184 MiB（复用 `/opt/resolve/libs` 的 cuDNN 9.8，经专用软链目录暴露）。
- modeldeck 新增 per-entry 策略字段 `on_no_fit: queue|reject` 与 `evict_others: false`
  （默认行为不变；`evict_others: false` 则不为该 entry 驱逐其他空闲模型）。
- m64 one-api 新增 priority 2 渠道 `TTS-LOQ-CUDA`：models `kokoro-tts,kokoro`，
  model_mapping 把两者都映射到上游 `kokoro-tts-cuda`；当 LOQ modeldeck 因 VRAM 不足
  返回 503 时 one-api 自动重试 priority 1 的 6 个 CPU TTS 渠道（80~85）。
- one-api `relay/controller/audio.go` 修复：`/v1/audio/speech` 转发前按 model_mapping
  改写 JSON body 的 `model` 字段（其余字段原样保留），否则 TTS 上游映射不生效。
- 验证注意：one-api 重启前确认手机未在播放；查询渠道禁止 `select * from channels`
  （包含 key）；modeldeck/one-api 日志与响应可能回显 token/key，必须过滤。
