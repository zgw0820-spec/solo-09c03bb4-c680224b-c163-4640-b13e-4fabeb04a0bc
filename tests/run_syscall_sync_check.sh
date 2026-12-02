#!/usr/bin/env bash
# 在 syscall 边界核对单条录入同步次数（需要 gcc；无需 strace/root）。
# 用法: bash tests/run_syscall_sync_check.sh [python解释器]
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PY="${1:-python3}"
SO="/tmp/gsb_sync_trace.so"

gcc -shared -fPIC -o "$SO" "$ROOT/tests/sync_trace.c" -ldl

D="$(mktemp -d /tmp/gsb_syssync_XXXXXX)"
trap 'rm -rf "$D" "$SO"' EXIT

# 第一次运行：准备卷（建文件/卷准备同步允许发生在录入之前）
"$PY" "$ROOT/tests/sync_driver.py" "$D" 1 >/dev/null

# 第二次运行：卷已存在，追加 5 条；LD_PRELOAD 统计真实 libc 同步调用
OUT="$(LD_PRELOAD="$SO" "$PY" "$ROOT/tests/sync_driver.py" "$D" 5 2>&1 >/dev/null)"
echo "$OUT"

TOTAL_FSYNC="$(printf '%s\n' "$OUT" | sed -n 's/.*PROCESS_TOTAL_FSYNC=\([0-9]*\).*/\1/p')"
TOTAL_FDATA="$(printf '%s\n' "$OUT" | sed -n 's/.*FDATASYNC=\([0-9]*\).*/\1/p')"
FSYNC_LINES="$(printf '%s\n' "$OUT" | grep -c '\[sync_trace\] fsync(' || true)"
DATA_TARGETS="$(printf '%s\n' "$OUT" | grep '\[sync_trace\] fsync(' | grep -c 'faults.dat' || true)"

echo "---- 判定 ----"
echo "进程总 fsync=$TOTAL_FSYNC（期望 5），fsync 日志行=$FSYNC_LINES（期望 5），"
echo "指向 faults.dat 的=$DATA_TARGETS（期望 5），fdatasync=$TOTAL_FDATA（期望 0）"

if [ "$TOTAL_FSYNC" = "5" ] && [ "$FSYNC_LINES" = "5" ] && \
   [ "$DATA_TARGETS" = "5" ] && [ "$TOTAL_FDATA" = "0" ]; then
  echo "SYSCALL_SYNC_CHECK PASS: 每条录入恰好 1 次 fsync，目标均为 faults.dat"
else
  echo "SYSCALL_SYNC_CHECK FAIL"
  exit 1
fi
