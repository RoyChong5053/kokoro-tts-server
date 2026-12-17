#!/usr/bin/env bash
# Kokoro TTS Lab WebUI + API 冒烟测试（只用 curl + python3 标准库）
# 用法：BASE_URL=http://127.0.0.1:11438 ./test_webui_api.sh
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:11438}"
BASE_URL="${BASE_URL%/}"
PYTHON="${PYTHON:-python3}"
TMP="$(mktemp -d /tmp/kokoro-smoke.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT
PASS=0

ok() { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
fail() { printf '  \033[31mFAIL\033[0m %s\n' "$*" >&2; exit 1; }

# req <name> <method> <path> [json-body] [curl extra args...]
# 结果：$TMP/<name>.body, $TMP/<name>.headers，HTTP 状态写到 $TMP/<name>.status
req() {
  local name="$1" method="$2" path="$3" body="${4:-}"
  if (( $# > 4 )); then shift 4; else shift $#; fi
  local -a args=(-sS --max-time 180 -X "$method" -D "$TMP/$name.headers"
                 -o "$TMP/$name.body" -w '%{http_code}')
  if [[ -n "$body" ]]; then
    args+=(-H 'Content-Type: application/json' --data-binary "$body")
  fi
  local status
  status="$(curl "${args[@]}" "$@" "$BASE_URL$path")"
  printf '%s' "$status" > "$TMP/$name.status"
}

assert_status() {
  local name="$1" want="$2" got
  got="$(cat "$TMP/$name.status")"
  [[ "$got" == "$want" ]] || fail "$name HTTP $got (expected $want): $(head -c 300 "$TMP/$name.body")"
}

header_has() {
  local name="$1" needle="$2"
  grep -qiF -- "$needle" "$TMP/$name.headers" || fail "$name header missing: $needle"
}

json_assert() {
  local name="$1" expr="$2" label="$3"
  "$PYTHON" - "$TMP/$name.body" "$expr" <<'PY' || fail "$name JSON check failed: $label"
import json, sys
with open(sys.argv[1], encoding="utf-8") as fp:
    data = json.load(fp)
if not eval(sys.argv[2], {"data": data}):
    sys.exit(1)
PY
  ok "$name: $label"
}

check_magic() {
  local fmt="$1" file="$TMP/fmt_$1.body" magic
  magic="$(od -An -tx1 -N4 "$file" | tr -d ' \n')"
  case "$fmt" in
    pcm)   [[ "$magic" != "" ]] ;;
    wav)   [[ "$magic" == "52494646" ]] ;;
    mp3)   [[ "${magic:0:6}" == "494433" || "${magic:0:4}" == "fffb" ]] ;;
    opus)  [[ "$magic" == "4f676753" ]] ;;
    aac)   [[ "${magic:0:4}" == "fff1" || "${magic:0:4}" == "fff9" ]] ;;
    flac)  [[ "$magic" == "664c6143" ]] ;;
    *) fail "unknown format $fmt" ;;
  esac
}

echo "== Kokoro TTS Lab smoke: $BASE_URL =="

# 1. 健康检查 / 能力表
req health GET /healthz
assert_status health 200
json_assert health 'data["status"] == "ok" and data["voice_count"] == 103 and data["timings"] is True' \
  'status=ok, 103 voices, timings=True'

req options GET /v1/audio/options
assert_status options 200
json_assert options 'set(data["formats"]) == {"pcm","wav","mp3","opus","aac","flac"} and data["supports"]["blend"] and data["supports"]["chunk"] and data["supports"]["trim"]' \
  'formats/supports'

req voices GET /v1/audio/voices
assert_status voices 200
json_assert voices 'len(data["data"]) == 103 and all("language" in v for v in data["data"]) and any(v["gender"] == "Male" for v in data["data"])' \
  '103 voices with language/gender'

# 2. WebUI 静态托管 + 路径穿越防护
for p in ui ui/ ui/app.js ui/style.css; do
  name="static_${p//\//_}"
  req "$name" GET "/$p"
  assert_status "$name" 200
done
header_has static_ui 'text/html'
header_has static_ui_app.js 'text/javascript'
header_has static_ui_style.css 'text/css'
ok "WebUI static files served offline (/, /ui, /ui/app.js, /ui/style.css)"

req root GET /
assert_status root 200
header_has root 'Cache-Control: no-store'
ok "/ serves WebUI with no-store"

req traversal GET '/ui/../koko_server.py'
assert_status traversal 404
req traversal2 GET '/ui/%2e%2e/koko_server.py'
assert_status traversal2 404
ok "WebUI path traversal blocked"

# 3. 同步合成：默认裸 PCM + 混合声线
req speech_pcm POST /v1/audio/speech \
  '{"input":"你好，世界。","voice":"zf_043"}'
assert_status speech_pcm 200
header_has speech_pcm 'Content-Type: audio/pcm;rate=24000;channels=1'
header_has speech_pcm 'X-Duration:'
[[ -s "$TMP/speech_pcm.body" ]] || fail "speech_pcm empty"
ok "sync speech default = raw PCM (DeskSpirit compatible)"

req speech_blend POST /v1/audio/speech \
  '{"input":"你好，世界。今天天气真好呀！","voice":"zf_043:60,zm_009:40","speed":1.2,"trim":true,"uniform_style":true,"continuous":false}'
assert_status speech_blend 200
header_has speech_blend 'X-Voice: zf_043:60,zm_009:40'
[[ -s "$TMP/speech_blend.body" ]] || fail "speech_blend empty"
ok "sync speech blend zf_043:60,zm_009:40 (trim/uniform_style/speed)"

# 4. 六种格式
for fmt in pcm wav mp3 opus aac flac; do
  req "fmt_$fmt" POST /v1/audio/speech \
    "{\"input\":\"你好，世界。\",\"voice\":\"zf_043:60,zm_009:40\",\"response_format\":\"$fmt\"}"
  assert_status "fmt_$fmt" 200
  [[ -s "$TMP/fmt_$fmt.body" ]] || fail "fmt_$fmt empty"
  check_magic "$fmt"
  ok "format $fmt"
done

# 5. Timings（KTV 时间轴）
req timings POST /v1/audio/speech/timings \
  '{"input":"你好，世界。今天天气真好呀！","voice":"zf_043"}'
assert_status timings 200
json_assert timings 'data["sample_rate"] == 24000 and data["duration"] > 0 and len(data["words"]) > 0 and len(data["chars"]) > 0 and len(data["audio_base64"]) > 100' \
  'words/chars/audio_base64 present'

# 6. 流式 PCM
req stream POST /v1/audio/speech/stream \
  '{"input":"第一句。第二句。第三句。","voice":"zf_043"}'
assert_status stream 200
header_has stream 'Content-Type: audio/pcm;rate=24000;channels=1'
[[ -s "$TMP/stream.body" ]] || fail "stream empty"
ok "stream endpoint returns PCM chunks ($(stat -c%s "$TMP/stream.body") bytes)"

# 7. 长文任务：提交 -> 轮询 -> 下载 audio + timings
JOB_BODY='{"input":"千里之行，始于足下。这是本地部署的中文语音合成测试，用来验证长文任务队列、进度轮询和多批时间轴。","voice":"zf_043:70,zm_009:30","response_format":"wav","timings":true,"chunk":200}'
req job_submit POST /v1/audio/jobs "$JOB_BODY"
assert_status job_submit 202
json_assert job_submit 'data["status"] == "queued" and data["id"] and data["voice"] == "zf_043:70,zm_009:30"' \
  'job queued with blended voice'
JOB_ID="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))["id"])' "$TMP/job_submit.body")"

for _ in $(seq 1 120); do
  req job_poll GET "/v1/audio/jobs/$JOB_ID"
  assert_status job_poll 200
  JOB_STATUS="$("$PYTHON" -c 'import json,sys;print(json.load(open(sys.argv[1]))["status"])' "$TMP/job_poll.body")"
  case "$JOB_STATUS" in
    done) break ;;
    error|cancelled) fail "job $JOB_ID ended as $JOB_STATUS: $(cat "$TMP/job_poll.body")" ;;
  esac
  sleep 0.5
done
[[ "${JOB_STATUS:-}" == "done" ]] || fail "job $JOB_ID timed out (last status: ${JOB_STATUS:-?})"
json_assert job_poll 'data["progress"]["percent"] == 100.0 and data["duration"] > 0 and data["audio_url"] and data["timings_url"]' \
  "job $JOB_ID done + 100%"

req job_audio GET "/v1/audio/jobs/$JOB_ID/audio"
assert_status job_audio 200
header_has job_audio 'Content-Type: audio/wav'
[[ "$(od -An -tx1 -N4 "$TMP/job_audio.body" | tr -d ' \n')" == "52494646" ]] || fail "job audio not WAV"
ok "job audio download (WAV, $(stat -c%s "$TMP/job_audio.body") bytes)"

req job_timings GET "/v1/audio/jobs/$JOB_ID/timings"
assert_status job_timings 200
json_assert job_timings 'data["duration"] > 0 and len(data["words"]) > 0 and len(data["chars"]) > 0' \
  'job timings download'

req job_list GET /v1/audio/jobs
assert_status job_list 200
json_assert job_list 'any(j["id"] == "'"$JOB_ID"'" for j in data["data"])' \
  'job appears in list'

req job_delete DELETE "/v1/audio/jobs/$JOB_ID"
assert_status job_delete 200
json_assert job_delete 'data["status"] == "deleted"' \
  'job deleted'

# 8. 错误处理
req empty_input POST /v1/audio/speech '{"input":"   "}'
assert_status empty_input 400
json_assert empty_input 'data["error"]["type"] == "invalid_request_error"' \
  'empty input -> 400 JSON error'

printf '\n\033[32mALL %d CHECKS PASSED\033[0m\n' "$PASS"
