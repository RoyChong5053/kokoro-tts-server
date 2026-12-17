# 性能调研：Vulkan / int8 / fp16 可行性

> **调研日期**：2026-10-20　**机器**：d3180（Intel Celeron N3060，2 核，**无 AVX**）
> **一句话结论**：三条替代路线全部实测**更慢或直接坏掉**。
> 现在的 **fp32 + Debian ORT + CPU EP** 就是这台机器上的最快配置，**不要换**。
>
> 本文只是调研记录，**生产配置没有改动**（生产 venv 仍是 Debian ORT 1.23，模型仍是 fp32）。
> 本文末尾有两处对 `README.md` 既有说法的更正。

---

## 0. TL;DR

测试文本「你好，世界。今天天气很好。」（36 音素 / 2.45s 音频），`--threads 2`，voice `zf_043`，speed 1.33：

| 方案 | 能跑吗 | RTF | 判定 |
|---|---|---|---|
| **fp32 + Debian ORT 1.23 + CPU EP**（现状） | ✅ | **7.56 ~ 7.70** | 🏆 最快，保持不动 |
| fp32 + 官方 ORT 1.31 + CPU EP | ✅ | 7.60 ~ 7.66 | 无差别 |
| int8 + 官方 ORT 1.31 + CPU EP | ✅（换 wheel 后） | 8.75 ~ 8.79 | **慢 16%** |
| fp16 + 官方 ORT 1.31 + CPU EP | ✅ | 7.62 ~ 7.71 | 无差别（白转 fp32） |
| fp32 + WebGPU EP（Vulkan / Intel iGPU） | ⚠️ 间歇 GPU HANG | 7.74 ~ 8.22 | 慢 + 不稳定 |
| int8 + WebGPU EP（Vulkan / Intel iGPU） | ⚠️ | 12.58 ~ 14.92 | 慢 1.7 倍 |
| fp16 + WebGPU EP（Vulkan / Intel iGPU） | ❌ | —— | **输出空音频，坏掉** |

RTF 越低越好（RTF 7.6 = 合成 1 秒音频要 7.6 秒算力）。
换另外两句验证，结论一致：

| 文本 | 音素 | CPU RTF | Vulkan RTF |
|---|---|---|---|
| 「你好。」 | 7 | 6.27 / 6.51 | 7.15 / 8.83 |
| 「你好，世界。今天天气很好。」 | 36 | 7.56 / 7.67 | 7.74 / 8.22 |
| 「你好，世界。今天天气很好，我们出去走走吧。」 | 61 | 6.97 / 7.01 | 6.89 / 7.70 |

---

## 1. 机器与软件前提

| 项目 | 实际情况 |
|---|---|
| CPU | Intel Celeron N3060 @1.6GHz，2 核 2 线程，max 2.48GHz |
| CPU 指令集 | **只有 SSE4.2 / AES-NI**，**无 AVX / AVX2 / FMA / VNNI**，无 FP16 算术单元 |
| 内存 | 3.8GB（+8GB swap），服务常驻 1.0~1.3GB |
| GPU | **只有 Intel HD Graphics 400 iGPU**（Braswell，Gen9，18 EU，2015 年架构），i915 驱动 |
| NVIDIA | 无（`nvidia-smi` 不存在） |
| Vulkan 栈 | Mesa 26.1.6-1 + ANV，Vulkan 1.4.357；`libvulkan-dev` / `vulkan-tools` 已装 |
| Vulkan 设备 | GPU0 = Intel HD Graphics 400（`INTEGRATED_GPU`，有 `QUEUE_COMPUTE_BIT`，`present support = false`）<br>GPU1 = llvmpipe / lavapipe（`PHYSICAL_DEVICE_TYPE_CPU`，软件实现） |
| iGPU FP16 | `shaderFloat16 = true`，但 Gen9 无原生 FP16，Mesa 用 fp32 模拟 |

关键限制：
- **没有 NVIDIA** → `onnxruntime-gpu`（CUDA）完全用不上
- **iGPU 太弱**（18 EU）→ 算力和 CPU 同一量级，且与 CPU 共用内存带宽

---

## 2. 问题一：ONNX Runtime 到底有没有 Vulkan EP

### 2.1 官方构建里从来没有

查了 microsoft/onnxruntime 的仓库树，**所有版本都没有 `onnxruntime/core/providers/vulkan`**：
`v1.8.0` / `v1.10.0` / `v1.12.0` / `v1.14.0` / `v1.16.0` / `v1.20.0` / `v1.23.0` / `main`。

以 v1.16.0 的 providers 目录为准（完整枚举）：

```
acl armnn azure cann coreml cpu cuda dml dnnl js migraphx nnapi openvino
qnn rknpu rocm shared shared_library snpe tensorrt tvm vitisai webnn winml xnnpack
```

——**没有 vulkan**。

发行版侧也一样：
- PyPI `onnxruntime` / `onnxruntime-gpu`：**只有 CPU 和 CUDA**，无 Vulkan 预编译包
- Debian `libonnxruntime-providers`：只有 `libonnxruntime_providers_dnnl.so` + `_shared.so`
- 本机 `onnxruntime.get_available_providers()` = `['DnnlExecutionProvider', 'XnnpackExecutionProvider', 'CPUExecutionProvider']`

> 所以「让 kokoro 跑在 Vulkan 模式」这件事，**不能靠官方 ORT 做到**。

### 2.2 唯一的 Vulkan 通路：WebGPU EP（Dawn → Vulkan）

ORT 的 **WebGPU EP** 走 Dawn，Linux 上 Dawn 的后端就是 Vulkan。PyPI 上有单独打包的
`onnxruntime-webgpu`（本机 Python 3.14 有 cp314 wheel）：

```bash
pip install --target /tmp/ortwg --no-deps onnxruntime-webgpu==1.27.0
```

用法：

```python
providers = [("WebGpuExecutionProvider", {"device_type": "gpu"})]
```

**初始化成功**，日志里能看到 Mesa Intel ANV 的痕迹，说明确实走的是 Vulkan：

```
MESA-INTEL: warning: ../src/intel/vulkan_hasvk/anv_device.c:1304: ...
Warning: maxDynamicUniformBuffersPerPipelineLayout artificially reduced ...
providers: ['WebGpuExecutionProvider', 'CPUExecutionProvider']
```

> 补充：`llama.cpp` 那条现成的 Vulkan 路线（`build_VULKAN`，用于 rerank/embed 的 GGUF 模型）
> **用不上**——Kokoro 是 ONNX，而且上游没有 Kokoro 的 GGUF。
> `llama.cpp` 的 `tools/tts` 只支持 Qwen3-TTS / PocketTTS，没有 Kokoro 转换器。

### 2.3 但它比 CPU 慢，而且会 GPU HANG

**慢**（同一文本，RTF 见 §0）。

**间歇性 GPU 挂死**——这是比慢更致命的问题。内核日志实证：

```
i915 0000:00:02.0: [drm] GPU HANG: ecode 8:1:8ed9fff2, in python [3672585]
i915 0000:00:02.0: [drm] Resetting rcs0 for stopped heartbeat on rcs0
i915 0000:00:02.0: [drm] python[3672585] context reset due to GPU hang
```

ORT 侧对应报错：

```
FAIL : buffer_manager.cc:553 BufferManager::Download(...)
status == wgpu::MapAsyncStatus::Success was false.
Failed to download data from buffer: [Device] is lost.
```

i915 驱动判定渲染引擎心跳超时 → 重置上下文 → 整个 EP 挂掉。
复现是**间歇性**的（同样文本重跑能过），但生产服务不能赌这个。

### 2.4 GPU 为什么打不过 CPU（profiling）

ORT profiling 拆分（短文本「你好。」）：

| | CPU EP | WebGPU EP |
|---|---|---|
| 节点总数 | 2051 | 2348 |
| 节点时间合计 | 6100 ms | 8304 ms |
| 落在 GPU 的时间 | —— | 8229 ms（99.1%，1813 个节点） |
| 回退 CPU 的时间 | 6100 ms（100%） | 75 ms（0.9%，535 个节点） |

GPU 侧最贵的几项：

| 项 | 耗时 | 占 GPU 总时间 |
|---|---|---|
| `MemcpyFromHost`（权重上传等） | 691 ms | 8.3% |
| `noise_res.1` 子图（合计） | 1320 ms | 15.9% |
| `LSTM`（`/shared/LSTM`） | 207 ms | 2.5% |

原因拆解：

1. **权重上传开销**：311MB 权重每轮都要搬到 GPU，`MemcpyFromHost` 白吃掉 691ms
2. **模型结构对 GPU 不友好**（共 4543 个节点）：
   - 控制流类：`LSTM` 6 个、`Loop` 1 个、`If` 2 个、`SplitToSequence` 2 个 → GPU EP 只能回退 CPU
   - 算子类：`InstanceNormalization` 70、`Pow` 62、`Where` 62、`Sin` 51、`Reciprocal` 48 → 生成慢 shader 或反复回退
   - 常量节点 1365 个 → 图很「碎」
3. **iGPU 本身太弱**：18 EU 的 2015 年核显，共享内存带宽

---

## 3. 问题二：int8 模型为什么「下载了但用不了」

### 3.1 真正的原因：Debian 的 ORT 是裁剪构建

模型**早就下好了**：`models/kokoro-v1.1-zh.int8.onnx`（109MB），
`fetch_models.sh` 里 fp32 和 int8 两个都下了，上游官方也**只有这一个** int8 版本。

拦路虎不是模型，而是 **Debian 的 ORT 构建裁掉了 contrib 算子**：

```
NOT_IMPLEMENTED : Could not find an implementation for ConvInteger(10)
```

`ConvInteger` / `MatMulInteger` / `DynamicQuantizeLinear` 都属于 contrib 算子，
Debian 的 `python3-onnxruntime 1.23.2+dfsg-6+b5` 没编进去。

**换官方 PyPI wheel 后 int8 真的能跑**：

```bash
pip install --target /tmp/ortoff --no-deps onnxruntime==1.31.0
```

### 3.2 但跑起来更慢

| | RTF |
|---|---|
| fp32 + 官方 ORT 1.31 | 7.60 ~ 7.66 |
| int8 + 官方 ORT 1.31 | 8.75 ~ 8.79 |

**慢 16%。** 原因有二：

**(1) 这个 int8 模型是「手工量化」，不是标准 QLinearConv。**
图里的模式是：

```
DynamicQuantizeLinear → ConvInteger（输出 int32 累加器）→ Mul(float scale) → float
```

也就是 conv 出来是 **int32**，**后面还得转回 float 再乘 scale**。
这条 fp32 的 epilogue 链把 int8 省下来的算力又吃回去了。

量化算子统计：

| 算子 | 数量 |
|---|---|
| `ConvInteger` | 90（全部 **per-tensor** 量化） |
| `DynamicQuantizeLinear` | 98 |
| `MatMulInteger` | 83 |
| `DynamicQuantizeLSTM` | 6 |
| `DequantizeLinear` | 4 |

**(2) N3060 没有 AVX2 / VNNI。**
MLAS 的 int8 GEMM（u8s8）主要靠 AVX2/VNNI 提速；纯 SSE 环境下 int8 相对 fp32 几乎没有优势，
再叠加 int32→float 转换开销，反而更慢。**int8 要 AVX2 起步的 CPU 才有意义。**

**(3) 内存本来也不是瓶颈**：311MB → 109MB 省不出来，因为常驻才 1.0~1.3GB / 3.8GB。

> 顺带：`fetch_models.sh` 里那句注释「无 AVX 的 CPU 上 int8 未必更快，实测再选」——**实测结果是不快**。

### 3.3 附：int8 模型在 Vulkan 上更糟

| | RTF | 备注 |
|---|---|---|
| int8 + WebGPU EP | 12.58 / 14.92 | 慢 1.7 倍；且两次迭代音频长度不一致（1.94s vs 1.62s），**输出不可靠** |

iGPU 没有 int8 加速（Gen9 的 `shaderInt8` 只是存储格式，不是算力），
WebGPU EP 走的是「反量化回 fp32 再算」，等于白折腾。

---

## 4. 问题三：fp16 值不值得

上游**有** fp16 版：`kokoro-v1.1-zh.fp16.onnx`（156MB）。
实测内容：443 个 `FLOAT16` initializer，81,148,592 参数 × 2B = 162MB（体积确实减半）。

但**没有速度收益**：

| 路径 | 结果 |
|---|---|
| CPU EP | RTF 7.62 / 7.71，与 fp32 无差别。ORT 的 CPU EP **没有 fp16 kernel**，日志：`Could not find a CPU kernel and hence can't constant fold` —— 它会转回 fp32 再算，纯多一次转换 |
| WebGPU EP（Vulkan） | **直接输出空音频**（`ValueError: zero-size array to reduction operation maximum`），模型结果坏掉 |

原因：N3060 无 FP16 算术单元；Gen9 iGPU 虽有 `shaderFloat16 = true`，但无原生 FP16，Mesa 用 fp32 模拟。
fp16 在这里唯一的用处是**省磁盘**（311MB → 156MB），而磁盘不是瓶颈。

---

## 5. 完整实测数据汇总

### 5.1 模型基本信息

| | fp32 | int8 | fp16 |
|---|---|---|---|
| 文件 | `kokoro-v1.1-zh.onnx` | `kokoro-v1.1-zh.int8.onnx` | `kokoro-v1.1-zh.fp16.onnx`（上游有，需自行下载） |
| 体积 | 311 MB | 109 MB | 156 MB |
| initializer 类型 | 443 × FLOAT | 449 FLOAT / 370 INT8 / 8 UINT8 | 443 × FLOAT16 |
| 参数量 | 81,148,592 | 86,654,261 | 81,148,592 |
| 图节点数 | 4543 | —— | —— |

输入输出（三个版本一致）：

```
INPUTS : input_ids [1, N] / style [1, 256] / speed [1]
OUTPUTS: waveform [num_samples] / duration [1]
```

主要算子：`Conv` 90、`MatMul` 102、`Gemm` 73、`InstanceNormalization` 70、`Pow` 62、
`Where` 62、`Sin` 51、`Reciprocal` 48、`Constant` 1365、`LSTM` 6、`Loop` 1、`If` 2。

### 5.2 RTF 全表

见 §0 与 §2.3 / §3.2 / §4。

### 5.3 时间到底花在哪（CPU EP profiling，合计 6100 ms）

| 项 | 耗时 | 占比 |
|---|---|---|
| **`noise_res.1` 子图（合计）** | **1493 ms** | **24.5%** |
| `resblocks.5/convs1.1/Conv` | 250 ms | 4.1% |
| `resblocks.5/convs1.0/Conv` | 243 ms | 4.0% |
| `resblocks.5/convs2.2/Conv` | 182 ms | 3.0% |
| `noise_res.1/convs2.1/Conv` | 169 ms | 2.8% |
| `noise_res.1/convs1.0/Conv` | 158 ms | 2.6% |
| `bert/encoder/albert` | 177 ms | 2.9% |

时间**分散在几十个 Conv 上**，没有单一大热点；最大的一块是 `noise_res.1` 整个子图。

---

## 6. 下一步能做什么

### 6.1 在这台机器上唯一还有空间的：把 noise 生成挪出图

依据：`noise_res.1` 子图占 CPU 总时间 **24.5%**。

模型里噪声是内部生成的（`RandomNormalLike` / `RandomUniformLike`），
可以改成 **numpy 预生成 → 当输入喂进去**，或改图把随机算子挪出热路径。

**但要注意**：这会改变噪声的随机性，直接影响听感，**必须做 A/B 音频对比**后再上。
另外 `noise_res.1` 里主要是 Conv（`noise_res.1/convs*`），不全是随机算子本身——
所以真正的收益点要再细拆，不能想当然。

### 6.2 真正的大头：换机器

**int8 和 GPU 都只在有 AVX2/VNNI 的 CPU 或独显上才有意义。**
现在的瓶颈是硬件，不是软件配置。

### 6.3 保持现状

继续用 fp32 + Debian ORT + 2 线程，靠任务队列消化长文（见 `README.md` 的「性能与容量规划」）。

---

## 7. 复现方法

### 7.1 装 WebGPU（Vulkan）版 ONNX Runtime

```bash
cd /mnt/sdcard/app/kokoro-tts-server
pip install --target /tmp/ortwg --no-deps onnxruntime-webgpu==1.27.0
```

### 7.2 基准脚本

```python
# bench.py —— 复制到项目目录即可用
import sys, time, numpy as np, onnxruntime as ort
from kokoro_onnx import Kokoro

BASE = "/mnt/sdcard/app/kokoro-tts-server"
MODEL = sys.argv[1] if len(sys.argv) > 1 else BASE + "/models/kokoro-v1.1-zh.onnx"
MODE = sys.argv[2] if len(sys.argv) > 2 else "cpu"      # cpu | gpu
TEXT = sys.argv[3] if len(sys.argv) > 3 else "你好，世界。今天天气很好。"

from misaki import zh
g2p = zh.ZHG2P(version="1.1")
ph = g2p(TEXT)
phon = ph[0] if isinstance(ph, tuple) else ph

opts = ort.SessionOptions()
opts.intra_op_num_threads = 2
opts.inter_op_num_threads = 1
opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
opts.add_session_config_entry("session.intra_op.allow_spinning", "0")

providers = [("WebGpuExecutionProvider", {"device_type": "gpu"})] if MODE == "gpu" \
            else ["CPUExecutionProvider"]

sess = ort.InferenceSession(MODEL, sess_options=opts, providers=providers)
sess._model_path = MODEL
k = Kokoro.from_session(sess, BASE + "/models/voices-v1.1-zh.bin",
                        vocab_config=BASE + "/models/config.json")

for i in range(2):
    t = time.time()
    audio, sr, _ = k.create_timed(phon, voice="zf_043", speed=1.33,
                                  is_phonemes=True, trim=True)
    dt = time.time() - t
    dur = len(audio) / sr
    print("iter%d: synth=%.2fs audio=%.2fs RTF=%.2f" % (i, dt, dur, dt / dur))
```

跑法：

```bash
# CPU（现状）
./venv/bin/python bench.py models/kokoro-v1.1-zh.onnx cpu

# Vulkan / iGPU
PYTHONPATH=/tmp/ortwg ./venv/bin/python bench.py models/kokoro-v1.1-zh.onnx gpu

# int8（需要官方 wheel）
pip install --target /tmp/ortoff --no-deps onnxruntime==1.31.0
PYTHONPATH=/tmp/ortoff ./venv/bin/python bench.py models/kokoro-v1.1-zh.int8.onnx cpu
```

### 7.3 查看 GPU HANG 证据

```bash
dmesg | grep -iE "GPU HANG|Resetting rcs|context reset"
```

### 7.4 查看 ORT profiling

```python
opts.enable_profiling = True
opts.profile_file_prefix = "/tmp/prof"
...
p = sess.end_profiling()   # 生成 /tmp/prof_<时间戳>.json
```

---

## 附：本文对 `README.md` 的两处更正

### 更正 1：「为什么必须用 Debian 的 onnxruntime……一跑就 SIGILL」

**实测：官方 PyPI wheel（`onnxruntime` 1.31.0，cp314）在这台没有 AVX 的 N3060 上跑得动，
没有 SIGILL。**

验证方式：同一个 fp32 模型、同一句话，官方 wheel 与 Debian 版输出对齐：

```
debian  ort=1.23    synth=18.85 dur=2.450 RTF=7.70 rms=0.051298 peak=0.439146
official ort=1.31.0 synth=18.62 dur=2.450 RTF=7.60 rms=0.051402 peak=0.448354
max abs diff: 0.1259     corr: 0.9908
```

（波形差异来自模型内部 `RandomNormalLike` 的随机性，不是数值误差。）

**机制**：官方 wheel 里**确实含 AVX2/FMA 指令**（objdump 数到 9096 条 `vfmadd231ps`），
但 MLAS 是**运行时按 CPUID 分发**的（.so 里带 `avx` / `avx2` / `AVX512F` 特性表），
没有 AVX2 时会自动走 SSE 版本的 kernel。

**结论不变**：官方 wheel 并没有更快（RTF 7.60 vs 7.70，差异在噪声内），
所以**目前仍保持 Debian 版**；但「换 wheel 会 SIGILL」这个说法已经不成立，
以后想换（尤其是为了跑 int8）是安全的。

### 更正 2：「为什么 int8 用不了」

**原因不是「这个 int8 模型不行」，而是 Debian 的 ORT 裁剪掉了 contrib 算子
（`ConvInteger` 等）。换官方 wheel 后 int8 能正常跑通。**

但**能跑 ≠ 更快**：int8 RTF 8.75 vs fp32 7.56，慢 16%。
原因是手工量化模式（`ConvInteger` 出 int32 → 后面 Mul 乘 scale 转回 float）
+ N3060 无 AVX2/VNNI。

**结论不变**（继续用 fp32），但**理由要改**。

### 附带更正：`fetch_models.sh` 的注释

```
# fp32 (310M) 与 int8 (109M) 都下：无 AVX 的 CPU 上 int8 未必更快，实测再选
```

**实测结果：确实不快**（慢 16%）。int8 文件可以留着（不占运行时资源），但别指望它提速。

---

## 变更记录

| 日期 | 内容 |
|---|---|
| 2026-10-20 | 首次调研：Vulkan（WebGPU EP）、int8、fp16 三条路线全部实测；结论为保持现状 |
