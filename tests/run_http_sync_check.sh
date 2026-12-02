#!/usr/bin/env bash
# HTTP 路径的 syscall 级同步计数：在 LD_PRELOAD 拦截器下启动真实 uvicorn，
# 统计一次 POST /faults 期间新增的 fsync 系统调用。
# 用法: bash tests/run_http_sync_check.sh [python解释器] [PYTHONPATH]
# 依赖: gcc；被测依赖（fastapi/uvicorn）需在 PYTHONPATH 或解释器环境中。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${1:-python3}"
LIBS="${2:-/tmp/dockerlibs}"
PORT=8013
SO="/tmp/gsb_http_sync_trace.so"
LOG="/tmp/gsb_http_sync.log"

gcc -shared -fPIC -o "$SO" "$ROOT/tests/sync_trace.c" -ldl
D="$(mktemp -d /tmp/gsb_http_XXXX)"
: > "$LOG"

cd "$ROOT/app"
LD_PRELOAD="$SO" PYTHONPATH="$LIBS" DATA_DIR="$D" \
  "$PY" -m uvicorn main:app --host 127.0.0.1 --port "$PORT" >"$LOG" 2>&1 &
SRV=$!
cleanup() { kill "$SRV" 2>/dev/null || true; rm -rf "$D" "$SO"; }
trap cleanup EXIT

for _ in $(seq 1 60); do
  curl -sS -m 1 -o /dev/null http://127.0.0.1:$PORT/healthz && break
  sleep 0.2
done

BEFORE="$(grep -c '\[sync_trace\] fsync(' "$LOG" || true)"
POST_RESP="$(curl -sS -X POST http://127.0.0.1:$PORT/faults \
  -H 'Content-Type: application/json' \
  -d '{"device":"SW-HTTP-SYNC","summary":"http-path one-fsync check"}')"
sleep 0.5
AFTER="$(grep -c '\[sync_trace\] fsync(' "$LOG" || true)"
DELTA=$((AFTER - BEFORE))

echo "POST response: $POST_RESP"
echo "startup fsync lines=$BEFORE (新建卷的准备同步)；一次 POST 后=$AFTER；新增=$DELTA"
echo "--- POST 期间新增的同步事件:"
tail -n +$((BEFORE + 1)) "$LOG" | grep '\[sync_trace\]' || true

if [ "$POST_RESP" = '{"seq":1}' ] && [ "$DELTA" -eq 1 ]; then
  EV="$(tail -n +$((BEFORE + 1)) "$LOG" | grep '\[sync_trace\] fsync(' || true)"
  if printf '%s' "$EV" | grep -q 'faults.dat'; then
    echo "HTTP_SYNC_CHECK PASS: 一次 POST 仅新增 1 次 fsync 且目标为 faults.dat"
    exit 0
  fi
fi
echo "HTTP_SYNC_CHECK FAIL"
exit 1
