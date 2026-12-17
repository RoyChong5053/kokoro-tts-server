#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""检查 timings.json：词/字时间轴、跨批次连续性、时长核对。"""
import json
import sys

path = sys.argv[1] if len(sys.argv) > 1 else "timings.json"
d = json.load(open(path, encoding="utf-8"))
print("duration %s  words %d  chars %d" % (d["duration"], len(d["words"]), len(d["chars"])))

print("--- words ---")
for w in d["words"]:
    print("  %6.3f - %6.3f  %s" % (w["start"], w["end"], w["text"]))

print("--- chars ---")
print("  " + " ".join("%s@%.2f" % (c["text"], c["start"]) for c in d["chars"]))

prev = -1.0
bad = 0
for c in d["chars"]:
    if c["start"] < prev - 0.001:
        bad += 1
    prev = c["start"]
print("逐字时间单调递增:", "OK" if not bad else "异常 %d 处" % bad)

# 批次边界检测：相邻字的间隙特别大说明那里是批次接缝
gaps = []
for a, b in zip(d["chars"], d["chars"][1:]):
    g = b["start"] - a["end"]
    if g > 0.35:
        gaps.append((a["text"], b["text"], round(g, 3)))
print("可疑大间隙（>0.35s）:", gaps if gaps else "无")

total = sum(c["end"] - c["start"] for c in d["chars"])
print("逐字时长合计 %.2fs / 总时长 %.2fs" % (total, d["duration"]))
