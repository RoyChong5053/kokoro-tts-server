# 多设备部署与调优脚本

本目录保存各设备实际使用的 `kokoro-tts.sh` 启动脚本、modeldeck `entries.yaml` 片段，
以及 m64 one-api 的渠道配置说明。**不包含任何 API key / DECK_TOKEN / access_token**；
渠道 key 必须在 m64 one-api 管理界面/API 中单独填入对应设备的 modeldeck token。

## 设备与入口一览

| 设备 | 系统 / 硬件 | 启动脚本（部署路径） | modeldeck entry / 端口 | 线程与特殊调优 | one-api channel（默认 CPU 池） |
|---|---|---|---|---|---|
| LOQ | CachyOS x86_64，Ryzen 7 7435HS 16T + RTX 4060 8G | `~/LLM/kokoro-tts.sh`（CPU）<br>`~/LLM/kokoro-tts-cuda.sh`（GPU） | `kokoro-tts` / 11440<br>`kokoro-tts-cuda` / 11441 | CPU/CUDA 均 `--threads $(nproc --all)`；CUDA 走 ONNX Runtime CUDA EP | 80 `TTS-LOQ`（CPU，priority 1，weight 8）+ priority 2 的 `TTS-LOQ-CUDA` |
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
resources: { vram_mb: 1200, ram_mb: 1400 }
manual_resources: true       # 防止首跑采样偏低导致后续 OOM
on_no_fit: reject            # 放不下就立即 503，不排队等待
evict_others: false          # 不驱逐正在占用 GPU 的 LLM（VRAM 留给 LLM）
```

这依赖 modeldeck 的按 entry 策略字段 `on_no_fit` 与 `evict_others`（2026-12-20 增加，
默认行为仍是 `budgets.on_no_fit: queue` 且允许驱逐空闲模型）。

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
| config | `{"auth_type":"personal_access_token","api_format":"chat_completion","local_model":true,"supported_endpoints":["audio_speech"]}` |

CPU 渠道 80~85 保持 priority 1（80 LOQ weight 8、81 m64 1、82 d3180 1、83 gt20 5、
84 lgv35 4、85 mate10 1）。`local_model: true` 保证 503 不会自动停用渠道。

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
