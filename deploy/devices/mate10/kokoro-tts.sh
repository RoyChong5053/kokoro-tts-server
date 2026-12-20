#!/data/data/com.termux/files/usr/bin/bash
# Kokoro-82M-v1.1-zh TTS under modeldeck (Termux, foreground).
# mate10：cgroup cpuset 锁 cpu0-3，--threads 4
set -euo pipefail
cd /data/data/com.termux/files/home/kokoro-tts-server
export PYTHONUNBUFFERED=1
exec ./venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11435 \
    --threads 4 \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
