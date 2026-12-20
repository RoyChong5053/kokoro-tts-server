# 多设备部署与调优脚本

本目录保存各设备实际使用的 `kokoro-tts.sh` 启动脚本、modeldeck `entries.yaml` 片段，
以及 m64 one-api 的渠道配置说明。**不包含任何 API key / DECK_TOKEN / access_token**；
渠道 key 必须在 m64 one-api 管理界面/API 中单独填入对应设备的 modeldeck token。

## 设备与入口一览

| 设备 | 系统 / 硬件 | 启动脚本（部署路径） | modeldeck entry / 端口 | 线程与特殊调优 | one-api channel（默认 CPU 池） |
|---|---|---|---|---|---|
| LOQ | CachyOS x86_64，Ryzen 7 7435HS 16T + RTX 4060 8G | `~/LLM/kokoro-tts.sh`（CPU）<br>`~/LLM/kokoro-tts-cuda.sh`（GPU） | `kokoro-tts` / 11440<br>`kokoro-tts-cuda` / 11441 | CPU/CUDA 均 `--threads $(nproc --all)`；CUDA 走 ONNX Runtime CUDA EP | 80 `TTS-LOQ`（CPU，priority 1，weight 8）+ priority 2 的 `TTS-LOQ-CUDA`（503 自动回退 CPU） |
| m64 | Ubuntu x86_64，Core2 Duo T9600 2T（同时跑 one-api + modeldeck） | `~/LLM/kokoro-tts.sh` | `kokoro-tts` / 11440 | `--threads 2`，`nice -n 10` | 81 `TTS-M64` |
| d3180 | Kali x86_64，Celeron N3060 2T | `~/LLM/kokoro-tts.sh` | `kokoro-tts` / 11438 | `OMP_NUM_THREADS=2 --threads 2`，`nice -n 10`；**不用核显**（WebGPU/Vulkan 实测不可行） | 82 `TTS-D3180` |
| gt20 | Termux aarch64 8T | `~/LLM/kokoro-tts.sh` | `kokoro-tts` / 11435 | `--threads $(nproc --all)` | 83 `TTS-GT20` |
| lgv35 | Termux aarch64 8T | `~/LLM/kokoro-tts.sh` | `kokoro-tts` / 11435 | `--threads $(nproc --all)` + `KOKO_ORT_SPIN=1`（~53s → ~39s） | 84 `TTS-LGV35` |
| mate10 | Termux aarch64 4T | `~/LLM/kokoro-tts.sh` | `kokoro-tts` / 11435 | `--threads 4`（cgroup cpuset 锁 cpu0-3） | 85 `TTS-MATE10` |

所有设备统一合成参数：`--speed 1.0 --voice zf_043 --uniform-style`，模型固定 fp32
（int8 在旧 onnxruntime 不支持 `ConvInteger`，不要启用）；Termux 项目路径是
`/data/data/com.termux/files/home/kokoro-tts-server`，d3180 是
`/mnt/sdcard/app/kokoro-tts-server`。

## LOQ 双入口：CPU + CUDA

LOQ 同时保留两个 modeldeck entry，互不共享模型名：

- `kokoro-tts`（CPU，11440，脚本 `kokoro-tts.sh`）：保留原有 `tts/speech/kokoro/...`
  alias，供 one-api 的 priority 1 CPU 渠道 `TTS-LOQ` 以及旧客户端调用。
- `kokoro-tts-cuda`（GPU，11441，脚本 `kokoro-tts-cuda.sh`）：只由显式上游模型名
  `kokoro-tts-cuda` 触发，供 one-api priority 2 渠道调用。

CUDA 依赖（LOQ 本机已配置）：

- `.venv` 安装 `onnxruntime-gpu==1.32.0`；`koko_server.py` 用 `KOKO_ORT_EP=cuda`
  开启 CUDA EP（默认 cpu，初始化失败自动回退 CPU，日志打印 `ORT providers`）。
- CUDA 13.5 位于 `/opt/cuda`；cuDNN 9.8.0 复用 DaVinci Resolve 的
  `/opt/resolve/libs`，通过专用软链目录 `~/.local/lib/kokoro-cuda` 暴露
  `libcudnn*.so.9`、`libcublasLt.so.12`、`libcublas.so.12`、`libnvrtc.so.12`、
  `libnvrtc-builtins.so.12.8`。**不要**把 `/opt/resolve/libs` 整个加入
  `LD_LIBRARY_PATH`。
- 实测 42~46 字文本（539008 字节 PCM）：CUDA 冷启动约 4.6s，稳态约 0.29s；
  CPU 冷启动约 5.5s（稳态约 3~3.5s/80 字）。CUDA 进程显存约 1184 MiB，
  RSS 约 1.2 GB。

`kokoro-tts-cuda` entry 的调度配置（见 `devices/loq/modeldeck-entries.yaml`）：

```yaml
tier: secondary              # 次级入口：不能驱逐 primary（LLM）
resources: { vram_mb: 1200, ram_mb: 1400 }
manual_resources: true       # 防止首跑采样偏低导致后续 OOM
on_no_fit: reject            # 放不下就立即 503，不排队等待
evict_others: false          # 不驱逐正在占用 GPU 的 LLM（VRAM 留给 LLM）
```

CPU entry 同样标记为 `tier: secondary`，并设 `on_no_fit: reject`、`evict_others: false`
（纯 CPU entry 不受 GPU VRAM 预算影响，只受 RAM 预算约束）。这依赖 modeldeck 的
`tier`、按 entry 策略字段 `on_no_fit`、`evict_others` 与 `POST /api/release`
（2026-12-20 增加；默认行为仍是 `budgets.on_no_fit: queue` 且允许驱逐空闲模型）。
LLM/primary 默认不会被 secondary 请求驱逐，除非该 primary 显式设置了
`evict_after_idle_s` 且空闲超时。详见 modeldeck `README.md` 的 “Tiers: primary vs
secondary” 一节。

## one-api 渠道与自动回退（m64）

请求链路：

```
客户端 model=kokoro / kokoro-tts
  -> one-api (m64:3000) 选最高 priority 渠道
  -> priority 2: TTS-LOQ-CUDA -> POST LOQ modeldeck model=kokoro-tts-cuda
        ├─ RTX 4060 放得下：返回 PCM（稳态 ~0.3s）
        └─ modeldeck 放不下（VRAM 被 LLM 占用/保留）-> 503
              -> one-api 自动重试 priority 1 的 6 个 CPU TTS 渠道（80~85，按 weight 随机）
```

新渠道字段（key 不写入仓库）：

| 字段 | 值 |
|---|---|
| name | `TTS-LOQ-CUDA` |
| type | `50` |
| priority / weight | `2` / `1` |
| base_url | `http://192.168.10.1:12688` |
| models | `kokoro-tts,kokoro` |
| model_mapping | `{"kokoro":"kokoro-tts-cuda","kokoro-tts":"kokoro-tts-cuda"}` |
| group | `default` |
| config | `{"auth_type":"personal_access_token","api_format":"chat_completion","supported_endpoints":["audio_speech"],"relay_timeout_sec":120}` |

CPU 渠道 80~85 保持 priority 1（80 LOQ weight 8、81 m64 1、82 d3180 1、83 gt20 5、
84 lgv35 4、85 mate10 1）。CUDA 渠道**不加** `local_model: true`：modeldeck 放不下时
返回 503，one-api 会先短暂 suspend 该 ability 并立即重试 CPU 渠道；连续失败达到阈值后
走现有 auto-disable，随后由每小时探活测试自动恢复（`AutomaticEnableChannelEnabled` +
`CHANNEL_TEST_FREQUENCY=60`）。`relay_timeout_sec: 120` 覆盖该渠道的上游总超时。

### LOQ embedding / rerank 的 GPU 档位与四级优先级

LOQ 的 6 个 jina entry（`~/.config/modeldeck/entries.yaml`）全部标记为
`tier: secondary`、`on_no_fit: reject`、`evict_others: false`，并为每个 entry 固定
`resources` 与 `manual_resources: true`：

| entry id | 脚本 / 端口 | 资源（vram / ram MB） | 用途 |
|---|---|---|---|
| `jina-v5-embed` | `jina-v5-embed.sh` / 11436 | 300 / 700 | 全量 GPU embedding（p4） |
| `jina-v5-embed-low-vram-gpu` | `jina-v5-embed-low-VRAM-GPU.sh` / 11443 | 165 / 800 | low-vram（`-ngl 0`）embedding（p3） |
| `jina-v5-embed-cpu` | `jina-v5-embed-CPU.sh` / 11536 | 0 / 380 | LOQ CPU embedding（p2） |
| `jina-rerank` | `jina-rerank.sh` / 11437 | 240 / 950 | 全量 GPU reranker（p4） |
| `jina-rerank-low-vram-gpu` | `jina-rerank-low-VRAM-GPU.sh` / 11444 | 140 / 950 | low-vram（`-ngl 0`）reranker（p3） |
| `jina-rerank-cpu` | `jina-rerank-CPU.sh` / 11537 | 0 / 520 | LOQ CPU reranker（p2） |

m64 one-api 的对应渠道（priority 从高到低，key 不写入仓库）：

| 模型 | priority 4 | priority 3 | priority 2 | priority 1 |
|---|---|---|---|---|
| embedding | 88 `Embedding-LOQ-GPU-FULL` → `jina-v5-embed` | 74 `Embedding-LOQ-LowVRAM` → `jina-v5-embed-low-vram-gpu` | 77 `Embedding-LOQ-CPU` → `jina-v5-embed-cpu` | 43/44/48/51/58 等其他设备 CPU |
| reranker | 89 `Reranker-LOQ-GPU-FULL` → `jina-rerank` | 73 `Reranker-LOQ-LowVRAM` → `jina-rerank-low-vram-gpu` | 79 `Reranker-LOQ-CPU` → `jina-rerank-cpu` | 43/49/50/56 等其他设备 CPU |

- 旧“no-vram”入口已重命名为 low-vram，脚本参数仅改名，仍保留 `-ngl 0` 与独立优先级层。
- GPU 渠道不加 `local_model: true`；VRAM 不够时 modeldeck 立即返回 503（不排队），
  one-api 依次回退到下一级渠道。CPU 渠道同样设 `relay_timeout_sec: 120`。
- 需要立即腾出显存时，可点 modeldeck WebUI 顶部 **Release VRAM**（调用
  `POST /api/release {"include_pinned":true}`），只停止空闲 entry，不打断在途请求。
- 备份：m64 `~/app/one-api/data/one-api.db.bak-20261220-sched`；LOQ
  `~/.config/modeldeck/entries.yaml.bak-20261220-sched`、`~/LLM/backup-20261220-sched/`。

**one-api 代码修正**：`relay/controller/audio.go` 之前只把映射后的模型名用于日志/计费，
转发 `/v1/audio/speech` 时仍原样发送请求体里的 `model`，导致 `model_mapping` 对 TTS
不生效。现转发前会把 JSON body 的 `model` 改写为映射后的上游模型名（保留其余字段），
因此 CUDA 渠道可把 `kokoro*` 映射到 LOQ 的 `kokoro-tts-cuda`，回退到 CPU 渠道时又
映射回 `kokoro-tts`。

部署/验证命令（不打印 token）：

```bash
# LOQ
systemctl --user restart modeldeck
# 直接验证两个 modeldeck entry
#   model=kokoro-tts       -> CPU 200
#   model=kokoro-tts-cuda  -> CUDA 200（稳态 <1s）

# m64
cd ~/app/one-api && git pull && go build -trimpath -ldflags "-s -w" -o build/bin/one-api .
sudo -n systemctl restart one-api
# 暂停手机播放后再重启，避免在途音频流断开
# 用精简字段查询渠道，禁止 select * from channels（包含 key）
```

回退/备份：

- LOQ `entries.yaml` 备份：`~/.config/modeldeck/entries.yaml.bak-20261220-kokoro-dual`；
  LOQ 旧 CPU 脚本备份 `~/LLM/kokoro-tts.sh.bak-20261220`，旧 CUDA 脚本备份
  `~/LLM/kokoro-tts.sh.bak-20261220-gpu`。
- 若要停用 CUDA 优先：one-api 将 `TTS-LOQ-CUDA` 置 `status=2`（或 priority 降为 0）
  即可，CPU 池不受影响。
- 若 CUDA 依赖异常：`koko_server.py` 会回退 CPU（但入口仍占 11441）；也可直接把
  LOQ CUDA entry 停用/改 `KOKO_ORT_EP=cpu` 排查。
