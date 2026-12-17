#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""离线诊断：g2p_units + Aligner 的长度是否自洽。"""
import sys

sys.path.insert(0, ".")

from kokoro_onnx import Kokoro  # noqa: E402
from koko_server import Aligner, g2p_units  # noqa: E402

TEXT = ("你好，世界。今天天气不错。我们开始测试长文分批合成，看看批次之间是否连贯。")

kokoro = Kokoro("models/kokoro-v1.1-zh.onnx", "models/voices-v1.1-zh.bin",
                vocab_config="models/config.json")
from misaki import en, zh  # noqa: E402
from misaki.espeak import EspeakFallback  # noqa: E402

en_g2p = en.G2P(trf=False, british=False, fallback=EspeakFallback(british=False), unk="")
g2p = zh.ZHG2P(version="1.1", en_callable=lambda t: en_g2p(t)[0])

phonemes, units = g2p_units(g2p, TEXT)
print("原文长度:", len(TEXT))
print("音素串  :", repr(phonemes))
print("units   :", len(units))

a = Aligner(phonemes, units, kokoro.tokenizer.vocab)
print()
print("规范化音素串:", repr(a.norm))
print("紧凑串长度  :", len(a.compact))
print("单元长度合计:", a.spans[-1][2] if a.spans else 0)
print("c2k 长度    :", len(a.c2k))
print("known 长度  :", len(kokoro.tokenizer.known(a.norm)))

print()
print("--- 各单元在紧凑串中的位置（末尾几个）---")
for text, x, y in a.spans[-8:]:
    print("  %-8s [%3d,%3d)  %s" % (text, x, y, a.compact[x:y]))
print()
print("--- 紧凑串尾部 ---")
print("  ", repr(a.compact[-40:]))
