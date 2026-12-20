#!/usr/bin/env bash
# Kokoro-82M-v1.1-zh TTS under modeldeck (foreground).
# m64 also runs one-api; keep CPU threads at 2 so relay stays responsive.
set -euo pipefail
cd /home/roychong/app/kokoro-tts-server
export PYTHONUNBUFFERED=1
exec nice -n 10 .venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11440 \
    --threads 2 \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
