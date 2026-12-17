#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""诊断 2：分批后 known() 的字符总数是否与整串一致（不跑推理，秒出）。"""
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
a = Aligner(phonemes, units, kokoro.tokenizer.vocab)
known_full = kokoro.tokenizer.known(a.norm)
print("整串: len(norm)=%d  len(known)=%d  compact=%d  units=%d"
      % (len(a.norm), len(known_full), len(a.compact), len(units)))

from kokoro_onnx.chunker import pause_after, split_phonemes  # noqa: E402

for chunk in (10, 20, 40):
    batches = split_phonemes(a.norm, chunk)
    parts = [(b, pause_after(b, 0.25, 0.1)) for b in batches[:-1]] + [(batches[-1], 0.0)]
    total = sum(len(kokoro.tokenizer.known(b)) for b, _ in parts)
    compact_sum = sum(len("".join(c for c in kokoro.tokenizer.known(b)
                                 if not c.isspace() and c != "/")) for b, _ in parts)
    print("chunk=%2d  批数=%2d  sum(len(known(batch)))=%3d  sum(compact)=%3d"
          % (chunk, len(parts), total, compact_sum))
    if total != len(known_full):
        print("   ^^^ 不一致！逐批长度：", [len(kokoro.tokenizer.known(b)) for b, _ in parts])
        print("   各批尾部:", [repr(b[-6:]) for b, _ in parts])
