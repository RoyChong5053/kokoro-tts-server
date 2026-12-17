#!/usr/bin/env bash
# 时间轴完整性回归测试（旧版长文多批回归；新版 WebUI/API 冒烟见 test_webui_api.sh）
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$HERE"
if [[ -x .venv/bin/python ]]; then PY=.venv/bin/python; else PY=venv/bin/python; fi
B=${BASE_URL:-http://127.0.0.1:11438}
TMP=${TMPDIR:-/tmp}
TEXT='你好，世界。今天天气不错。我们开始测试长文分批合成，看看批次之间是否连贯。'

echo "===== A. 同步时间轴（单批；应为 20 个词单元 / 32 个汉字）====="
curl -s -X POST "$B/v1/audio/speech/timings" -H 'Content-Type: application/json' \
  -d "{\"input\":\"$TEXT\",\"voice\":\"zf_094\"}" -o "$TMP/t2.json"
"$PY" inspect_timings.py "$TMP/t2.json" | tail -8

echo
echo "===== B. 多批任务（chunk=10）====="
J=$(curl -s -X POST "$B/v1/audio/jobs" -H 'Content-Type: application/json' \
  -d "{\"input\":\"$TEXT\",\"chunk\":10,\"format\":\"mp3\",\"timings\":true}")
ID=$(echo "$J" | "$PY" -c 'import json,sys; print(json.load(sys.stdin)["id"])')
echo "job=$ID"
for i in $(seq 1 80); do
  sleep 5
  S=$(curl -s "$B/v1/audio/jobs/$ID")
  echo "$S" | "$PY" -c 'import json,sys;d=json.load(sys.stdin);print(d["status"],d["progress"]["done"],"/",d["progress"]["total"],"dur=%.1f"%d["duration"])'
  case "$S" in *'"status": "done"'*|*'"status": "error"'*) break;; esac
done

echo
echo "===== 任务时间轴（跨批次）====="
curl -s "$B/v1/audio/jobs/$ID/timings" > "$TMP/t3.json"
"$PY" inspect_timings.py "$TMP/t3.json"
