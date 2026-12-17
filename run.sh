#!/usr/bin/env bash
# 前台手动启动（调试用）。systemd 方式见 install.sh / systemd/
set -euo pipefail
cd "$(dirname "$0")"

# 优先使用本机新建的 Python 3.12 .venv；d3180 上保留旧 venv/ 兼容
if [[ -n "${PYTHON:-}" ]]; then
    PY="$PYTHON"
elif [[ -x .venv/bin/python ]]; then
    PY=".venv/bin/python"
elif [[ -x venv/bin/python ]]; then
    PY="venv/bin/python"
else
    echo "找不到可用虚拟环境：请先运行 uv venv --python 3.12 .venv && uv pip install --python .venv/bin/python -r requirements.txt" >&2
    exit 1
fi

exec "$PY" koko_server.py \
    -p "${PORT:-11438}" \
    --threads "${THREADS:-2}" \
    --jobs-keep "${JOBS_KEEP:-30}" \
    "$@"
