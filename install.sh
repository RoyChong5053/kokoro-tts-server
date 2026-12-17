#!/usr/bin/env bash
# 安装并启动 systemd 服务（需要 sudo）
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
UNIT=/etc/systemd/system/kokoro-tts.service

sudo install -m 0644 "$HERE/systemd/kokoro-tts.service" "$UNIT"
sudo systemctl daemon-reload
sudo systemctl enable --now kokoro-tts.service

sleep 3
systemctl --no-pager --lines=15 status kokoro-tts.service || true
echo
echo "提示：首次启动约 20 秒才会就绪，可用下面的命令确认："
echo "  curl -s http://127.0.0.1:11438/healthz"
echo "  journalctl -u kokoro-tts.service -f        # 或 tail -f $HERE/log/server.log"
