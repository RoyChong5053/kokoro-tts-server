#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对已经生成的 wav 先排个序（不等全部跑完）。"""
import glob
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from voice_probe import OUT, analyze, score  # noqa: E402


def main():
    ref_path = os.path.join(OUT, "ref_xiaoxiao.wav")
    ref = analyze(ref_path)
    print("参考(晓晓): f0=%.1fHz std=%.1f 范围=%.0f~%.0f 质心=%.0fHz  时长=%.2fs"
          % (ref["f0_mean"], ref["f0_std"], ref["f0_p10"], ref["f0_p90"],
             ref["centroid"], ref["duration"]))
    print()

    rows = []
    for path in sorted(glob.glob(os.path.join(OUT, "zf_*.wav"))):
        voice = os.path.basename(path)[:-4]
        feat = analyze(path)
        if feat is None:
            print("跳过(分析失败):", voice)
            continue
        total, detail = score(ref, feat)
        rows.append({"voice": voice, "score": total, **feat, "detail": detail})

    rows.sort(key=lambda r: r["score"])
    print("%-9s %6s %7s %6s %12s %9s %7s" %
          ("voice", "score", "f0", "std", "p10-p90", "centroid", "dur"))
    for r in rows:
        print("%-9s %6.3f %7.1f %6.1f %5.0f-%-5.0f %9.0f %6.2fs"
              % (r["voice"], r["score"], r["f0_mean"], r["f0_std"],
                 r["f0_p10"], r["f0_p90"], r["centroid"], r["duration"]))
    print("\n共 %d 个" % len(rows))
    with open(os.path.join(OUT, "report_partial.json"), "w", encoding="utf-8") as fp:
        json.dump({"reference": ref, "ranking": rows}, fp, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    main()
