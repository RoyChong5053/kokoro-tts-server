#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
线程/会话参数调优基准。

onnxruntime 的 CPU EP 默认线程数 = 物理核数，但 ORT 自己也在自旋等待上烧 CPU，
这台 N3060 只有 2 核、还同时跑着别的服务，值得实测一下。

用法: venv/bin/python bench2.py <模型> <intra线程数> [spin|nospin] [continuous|batch]
"""
import os
import resource
import sys
import time
import wave

import numpy as np
import onnxruntime as ort

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

from kokoro_onnx import Kokoro  # noqa: E402
from misaki import zh  # noqa: E402

MODEL = sys.argv[1]
THREADS = int(sys.argv[2])
SPIN = (sys.argv[3] if len(sys.argv) > 3 else "spin") == "spin"
MODE = sys.argv[4] if len(sys.argv) > 4 else "batch"

TEXT = "千里之行，始于足下。这是本地部署的中文语音合成测试，用来测量推理速度。"


def save_wav(path, samples, sr):
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


so = ort.SessionOptions()
so.intra_op_num_threads = THREADS
so.inter_op_num_threads = 1
so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
if not SPIN:
    so.add_session_config_entry("session.intra_op.allow_spinning", "0")

t0 = time.time()
sess = ort.InferenceSession(MODEL, sess_options=so, providers=["CPUExecutionProvider"])
sess._model_path = MODEL
kokoro = Kokoro.from_session(sess, "models/voices-v1.1-zh.bin", vocab_config="models/config.json")
load_dt = time.time() - t0

g2p = zh.ZHG2P(version="1.1")
phonemes, _ = g2p(TEXT)

ru0 = resource.getrusage(resource.RUSAGE_SELF)
t0 = time.time()
samples, sr = kokoro.create(
    phonemes, voice="zf_094", speed=1.0, is_phonemes=True, continuous=(MODE == "continuous")
)
wall = time.time() - t0
ru1 = resource.getrusage(resource.RUSAGE_SELF)

cpu = (ru1.ru_utime - ru0.ru_utime) + (ru1.ru_stime - ru0.ru_stime)
dur = len(samples) / sr
peak = ru1.ru_maxrss / 1024

tag = f"{os.path.basename(MODEL)} intra={THREADS} {sys.argv[3] if len(sys.argv) > 3 else 'spin'} {MODE}"
print(
    f"[RESULT] {tag} | load={load_dt:.1f}s | audio={dur:.2f}s wall={wall:.2f}s "
    f"RTF={wall / dur:.2f} | cpu={cpu:.1f}s parallel={cpu / wall:.2f}x | peakRSS={peak:.0f}MB"
)

out = f"out/bench-{os.path.basename(MODEL)}-t{THREADS}-{'spin' if SPIN else 'nospin'}-{MODE}.wav"
save_wav(out, samples, sr)
