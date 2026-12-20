#!/data/data/com.termux/files/usr/bin/bash
# Kokoro-82M-v1.1-zh TTS under modeldeck (Termux, foreground).
# 2026-12-20：--threads $(nproc --all) 全核自动，不钉核，由调度器分配
# 2026-12-20：KOKO_ORT_SPIN=1 打开 ORT 自旋等待，lgv35 实测 ~53s -> ~39s
set -euo pipefail
cd /data/data/com.termux/files/home/kokoro-tts-server
export PYTHONUNBUFFERED=1
export KOKO_ORT_SPIN=1
exec ./venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11435 \
    --threads $(nproc --all) \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
