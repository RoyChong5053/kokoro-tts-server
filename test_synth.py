#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Kokoro-82M-v1.1-zh ONNX 冒烟测试 + 基准
用法: .venv/bin/python test_synth.py [模型路径] [音色] [模式]
  模式: batch(默认) | continuous
"""
import os
import resource
import sys
import time
import wave

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)

from kokoro_onnx import Kokoro  # noqa: E402
from misaki import zh  # noqa: E402

MODEL = sys.argv[1] if len(sys.argv) > 1 else "models/kokoro-v1.1-zh.onnx"
VOICE = sys.argv[2] if len(sys.argv) > 2 else "zf_094"
MODE = sys.argv[3] if len(sys.argv) > 3 else "batch"

TEXT = "千里之行，始于足下。这是本地部署的中文语音合成测试，用来测量推理速度。"


def peak_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def save_wav(path: str, samples, sr: int) -> None:
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2").tobytes()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm)


def main() -> int:
    t_load = time.time()
    kokoro = Kokoro(MODEL, "models/voices-v1.1-zh.bin", vocab_config="models/config.json")
    load_dt = time.time() - t_load
    print(f"[load ] {MODEL}  {load_dt:.2f}s  rss={peak_mb():.0f}MB")
    print(f"[voice] available={len(kokoro.voices)}  has zf_094={'zf_094' in kokoro.voices}")
    print(f"[timing] model exposes durations: {kokoro.has_timings}")

    g2p = zh.ZHG2P(version="1.1")
    phonemes, _ = g2p(TEXT)
    print(f"[g2p  ] {len(phonemes)} phonemes")
    print(f"[g2p  ] {phonemes[:80]}...")

    t0 = time.time()
    samples, sr = kokoro.create(
        phonemes, voice=VOICE, speed=1.0, is_phonemes=True, continuous=(MODE == "continuous")
    )
    dt = time.time() - t0
    dur = len(samples) / sr
    print(
        f"[synth] mode={MODE} audio={dur:.2f}s wall={dt:.2f}s "
        f"RTF={dt / dur:.2f} peakRSS={peak_mb():.0f}MB sr={sr}"
    )

    os.makedirs("out", exist_ok=True)
    out = f"out/test-{os.path.basename(MODEL).replace('.onnx', '')}-{MODE}.wav"
    save_wav(out, samples, sr)
    print(f"[wav  ] {out}  {os.path.getsize(out) / 1024:.0f}KB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
