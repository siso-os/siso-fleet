#!/bin/bash
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
RUN="$ROOT/bin/siso-run"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export SISO_RUN_LOG_DIR="$TMP"

# 1. Green noisy command collapses 500 lines to 1 line
OUT=$("$RUN" python3 -c 'for i in range(500): print(f"ok line {i}")')
LINES=$(printf '%s\n' "$OUT" | wc -l)
[ "$LINES" -eq 1 ] || { echo "expected 1 line on PASS, got $LINES: $OUT" >&2; exit 1; }
grep -qE '^PASS \(.*, 500 lines\)' <<<"$OUT" || { echo "bad PASS line: $OUT" >&2; exit 1; }
echo "OK PASS-collapse (500 lines -> 1 line)"

# 2. Failing noisy command preserves exit code + surfaces error line without dumping 500 lines
set +e
FOUT=$("$RUN" python3 -c 'import sys; [print(f"noise {i}") for i in range(500)]; print("AssertionError: boom at app.ts:42:7"); sys.exit(3)')
RC=$?
set -e
[ "$RC" -eq 3 ] || { echo "expected rc=3, got $RC" >&2; exit 1; }
FLINES=$(printf '%s\n' "$FOUT" | wc -l)
[ "$FLINES" -le 36 ] || { echo "expected <=36 lines on FAIL, got $FLINES" >&2; exit 1; }
grep -q "AssertionError: boom at app.ts:42:7" <<<"$FOUT" || { echo "missing error line in FAIL output: $FOUT" >&2; exit 1; }
echo "OK FAIL-surface (500 lines -> $FLINES lines, rc=3, error preserved)"
