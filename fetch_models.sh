#!/usr/bin/env bash
# 下载 Kokoro-82M-v1.1-zh 的 ONNX 推理资产
# 目标目录: 本目录下的 models/（d3180 上曾位于 /mnt/sdcard/app/kokoro-tts-server/models）
set -u
cd "$(dirname "$0")"

BASE="https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1"
HF="https://huggingface.co/hexgrad/Kokoro-82M-v1.1-zh/raw/main"

mkdir -p models

fetch() { # url outfile
  echo "=== $(date +%T) FETCH $2"
  if curl -fL --retry 3 --retry-delay 3 -C - -o "$2" "$1"; then
    echo "OK   $2  $(du -h "$2" | cut -f1)"
  else
    echo "FAIL $2"
  fi
}

# fp32 (310M) 与 int8 (109M) 都下：无 AVX 的 CPU 上 int8 未必更快，实测再选
fetch "$BASE/kokoro-v1.1-zh.onnx"      models/kokoro-v1.1-zh.onnx
fetch "$BASE/kokoro-v1.1-zh.int8.onnx" models/kokoro-v1.1-zh.int8.onnx
fetch "$BASE/voices-v1.1-zh.bin"       models/voices-v1.1-zh.bin
fetch "$HF/config.json"                models/config.json

echo "=== $(date +%T) DONE"
ls -lh models/
