#!/usr/bin/env bash
# Kokoro-82M-v1.1-zh TTS under modeldeck (foreground).
# LOQ CUDA entry: modeldeck id `kokoro-tts-cuda`, port 11441.
# RTX 4060 uses ONNX Runtime CUDA EP. CUDA 13.5 lives in /opt/cuda;
# cuDNN 9 is reused from DaVinci Resolve via the ~/.local/lib/kokoro-cuda
# symlink directory (libcudnn*.so.9 + libcublasLt/libcublas/libnvrtc).
set -euo pipefail
cd /home/roychong/app/kokoro-tts-server
export PYTHONUNBUFFERED=1
export KOKO_ORT_EP="${KOKO_ORT_EP:-cuda}"
export LD_LIBRARY_PATH="/opt/cuda/lib64:$HOME/.local/lib/kokoro-cuda${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
exec nice -n 10 .venv/bin/python koko_server.py \
    --host 127.0.0.1 \
    -p 11441 \
    --threads $(nproc --all) \
    --jobs-keep 30 \
    --speed 1.0 \
    --voice zf_043 \
    --uniform-style "$@"
