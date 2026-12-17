#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""给 Kokoro 中文女声打分，找出最接近 edge-tts zh-CN-XiaoxiaoNeural 的音色。

为什么这样做：音色包里没有任何"年龄/性格"元数据，而我又听不到声音。
可行的办法是拿晓晓的原声做参考，提取客观声学特征，按加权距离排序：

  - 基频均值（听感上最像"这个人"的指标：年龄/性别）
  - 基频标准差 + p10~p90 跨度（"俏皮"体现在音高起伏大）
  - 频谱包络 LTAS（音色明暗、共鸣位置）
  - 频谱质心（明亮度）

先筛出候选，再让人耳确认，避免我对着一堆匿名 id 瞎猜。
"""
import argparse
import json
import os
import subprocess
import sys
import wave

import numpy as np

SR = 24000
TEXT = "今天天气真好呀，我们一起出去玩吧！"
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "voice_probe")


# --------------------------------------------------------------------------
# 音频工具
# --------------------------------------------------------------------------

def read_wav(path):
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1:
            raise ValueError("需要单声道: %s" % path)
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0, sr


def write_wav(path, x, sr=SR):
    data = (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(data)


def to_wav(src, dst):
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", src,
         "-ar", str(SR), "-ac", "1", dst],
        check=True,
    )


def frame_it(x, sr, win_ms=40, hop_ms=10):
    n = int(sr * win_ms / 1000)
    h = int(sr * hop_ms / 1000)
    if len(x) < n:
        return np.zeros((0, n), dtype=np.float32)
    count = 1 + (len(x) - n) // h
    idx = np.arange(n)[None, :] + h * np.arange(count)[:, None]
    return x[idx]


# --------------------------------------------------------------------------
# 特征
# --------------------------------------------------------------------------

def f0_frame(f, sr):
    """FFT 自相关求基频，返回 (f0, 周期性强度)。"""
    f = f - f.mean()
    if float(np.dot(f, f)) <= 1e-9:
        return 0.0, 0.0
    n = len(f)
    spec = np.fft.rfft(f, 2 * n)
    ac = np.fft.irfft(spec * np.conj(spec))[:n]
    if ac[0] <= 0:
        return 0.0, 0.0
    ac = ac / ac[0]
    lo = max(1, int(sr / 500))
    hi = min(int(sr / 70), n - 2)
    if hi <= lo:
        return 0.0, 0.0
    seg = ac[lo:hi]
    i = int(np.argmax(seg))
    lag = lo + i
    if 0 < lag < n - 1:
        a, b, c = ac[lag - 1], ac[lag], ac[lag + 1]
        den = a - 2 * b + c
        if abs(den) > 1e-9:
            lag = lag + 0.5 * (a - c) / den
    return float(sr / lag), float(ac[int(round(min(max(lag, 1), n - 1)))])


def ltas(voiced_frames, sr, bands=24):
    if not len(voiced_frames):
        return np.zeros(bands)
    windowed = voiced_frames * np.hanning(voiced_frames.shape[1])
    spec = np.abs(np.fft.rfft(windowed, axis=1)).mean(axis=0)
    freqs = np.fft.rfftfreq(voiced_frames.shape[1], 1 / sr)
    edges = np.geomspace(80, 7800, bands + 1)
    out = np.zeros(bands)
    for i in range(bands):
        m = (freqs >= edges[i]) & (freqs < edges[i + 1])
        out[i] = spec[m].mean() if m.any() else 0.0
    out = np.log(out + 1e-9)
    out -= out.mean()
    norm = np.linalg.norm(out)
    return out / norm if norm > 0 else out


def analyze(path):
    x, sr = read_wav(path)
    fr = frame_it(x, sr)
    if not len(fr):
        return None
    rms = np.sqrt((fr ** 2).mean(axis=1))
    thresh = max(0.008, 0.08 * float(rms.max()))
    f0s, voiced = [], []
    for i in range(len(fr)):
        if rms[i] < thresh:
            continue
        f0, strength = f0_frame(fr[i], sr)
        if strength > 0.32 and 70.0 <= f0 <= 500.0:
            f0s.append(f0)
            voiced.append(i)
    if len(f0s) < 8:
        return None
    f0s = np.array(f0s)
    lo, hi = np.percentile(f0s, [5, 95])
    keep = (f0s >= lo) & (f0s <= hi)
    f0s = f0s[keep] if keep.sum() >= 8 else f0s

    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    freqs = np.fft.rfftfreq(len(x), 1 / sr)
    centroid = float((spec * freqs).sum() / (spec.sum() + 1e-9))

    return {
        "duration": round(len(x) / sr, 3),
        "f0_mean": round(float(f0s.mean()), 1),
        "f0_std": round(float(f0s.std()), 1),
        "f0_p10": round(float(np.percentile(f0s, 10)), 1),
        "f0_p90": round(float(np.percentile(f0s, 90)), 1),
        "voiced_ratio": round(len(voiced) / len(fr), 3),
        "centroid": round(centroid, 1),
        "ltas": [round(float(v), 5) for v in ltas(fr[voiced], sr)],
    }


# --------------------------------------------------------------------------
# 打分
# --------------------------------------------------------------------------

def score(ref, cur):
    """越小越像。基频权重最高（决定"像不像这个人"）。"""
    pitch = abs(np.log2(cur["f0_mean"] / ref["f0_mean"]))        # 八度
    spread_ref = max(ref["f0_p90"] - ref["f0_p10"], 1.0)
    spread = abs((cur["f0_p90"] - cur["f0_p10"]) - spread_ref) / spread_ref
    jitter = abs(cur["f0_std"] - ref["f0_std"]) / max(ref["f0_std"], 1.0)
    bright = abs(np.log2(cur["centroid"] / ref["centroid"]))
    ltas_d = 1.0 - float(np.dot(ref["ltas"], cur["ltas"]))       # 余弦距离
    total = 3.0 * pitch + 1.0 * spread + 0.8 * jitter + 0.6 * bright + 1.2 * ltas_d
    return round(total, 4), {
        "pitch_oct": round(pitch, 3),
        "spread": round(spread, 3),
        "jitter": round(jitter, 3),
        "bright": round(bright, 3),
        "ltas": round(ltas_d, 4),
    }


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def synth_all(voices, force=False):
    from kokoro_onnx import Kokoro
    from misaki import en, zh
    from misaki.espeak import EspeakFallback

    en_g2p = en.G2P(trf=False, british=False, fallback=EspeakFallback(british=False), unk="")
    g2p = zh.ZHG2P(version="1.1", en_callable=lambda t: en_g2p(t)[0])
    phonemes, _ = g2p(TEXT)
    print("音素串:", phonemes, flush=True)

    kokoro = Kokoro(os.path.join(HERE, "models/kokoro-v1.1-zh.onnx"),
                    os.path.join(HERE, "models/voices-v1.1-zh.bin"),
                    vocab_config=os.path.join(HERE, "models/config.json"))
    print("模型就绪，共 %d 个候选音色" % len(voices), flush=True)

    for i, voice in enumerate(voices, 1):
        dst = os.path.join(OUT, voice + ".wav")
        if os.path.exists(dst) and not force:
            print("[%2d/%d] %s 已存在，跳过" % (i, len(voices), voice), flush=True)
            continue
        audio, sr = kokoro.create(phonemes, voice=voice, speed=1.0,
                                  is_phonemes=True, trim=True)
        write_wav(dst, audio, sr)
        print("[%2d/%d] %s  %.2fs 音频" % (i, len(voices), voice, len(audio) / sr), flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--voices", nargs="*", help="只测这些音色（默认全部 zf_*）")
    ap.add_argument("--force", action="store_true", help="重新合成已存在的")
    ap.add_argument("--synth-only", action="store_true")
    args = ap.parse_args()

    os.makedirs(OUT, exist_ok=True)

    if args.voices:
        voices = args.voices
    else:
        import numpy as np
        pack = np.load(os.path.join(HERE, "models/voices-v1.1-zh.bin"))
        voices = sorted(v for v in pack.keys() if v.startswith("zf_"))

    # 参考音
    ref_wav = os.path.join(OUT, "ref_xiaoxiao.wav")
    if not os.path.exists(ref_wav):
        to_wav(os.path.join(OUT, "ref_xiaoxiao.mp3"), ref_wav)

    if not args.synth_only:
        pass  # 先合成再分析

    synth_all(voices, force=args.force)
    if args.synth_only:
        return 0

    ref = analyze(ref_wav)
    if ref is None:
        print("参考音分析失败", file=sys.stderr)
        return 1
    print("\n参考(晓晓): f0=%.1fHz std=%.1f 范围=%.0f~%.0f 质心=%.0fHz"
          % (ref["f0_mean"], ref["f0_std"], ref["f0_p10"], ref["f0_p90"], ref["centroid"]))

    rows = []
    for voice in voices:
        path = os.path.join(OUT, voice + ".wav")
        if not os.path.exists(path):
            continue
        feat = analyze(path)
        if feat is None:
            print("跳过（无法分析）:", voice)
            continue
        total, detail = score(ref, feat)
        rows.append({"voice": voice, "score": total, "detail": detail, **feat})

    rows.sort(key=lambda r: r["score"])
    print("\n%-10s %6s %7s %6s %11s %9s" % ("voice", "score", "f0", "std", "p10-p90", "centroid"))
    for r in rows:
        print("%-10s %6.3f %7.1f %6.1f %5.0f-%-5.0f %9.0f"
              % (r["voice"], r["score"], r["f0_mean"], r["f0_std"],
                 r["f0_p10"], r["f0_p90"], r["centroid"]))

    with open(os.path.join(OUT, "report.json"), "w", encoding="utf-8") as fp:
        json.dump({"reference": ref, "text": TEXT, "ranking": rows}, fp,
                  ensure_ascii=False, indent=2)
    print("\n报告: %s" % os.path.join(OUT, "report.json"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
