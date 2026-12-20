#!/usr/bin/env bash
# Kokoro-82M-v1.1-zh TTS under modeldeck (foreground).
# LOQ CPU entry: modeldeck id `kokoro-tts`, port 11440 (fallback for CUDA).
set -euo pipefail
cd /home/roychong/app/kokoro-tts-server
export PYTHONUNBUFFERED=1
export KOKO_ORT_EP="${KOKO_ORT_EP:-cpu}"
exec nice -n 10 .venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11440 \
    --threads $(nproc --all) \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
