#!/usr/bin/env bash
# Kokoro TTS under modeldeck: replaces the old kokoro-tts.service.
# d3180 (Celeron N3060 2C): CPU path (iGPU WebGPU/Vulkan not used).
set -euo pipefail
cd /mnt/sdcard/app/kokoro-tts-server
export PYTHONUNBUFFERED=1
export OMP_NUM_THREADS=2
exec /usr/bin/nice -n 10 ./venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11438 \
    --threads 2 \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
