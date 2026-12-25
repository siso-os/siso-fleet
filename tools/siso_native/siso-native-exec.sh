#!/bin/sh
# siso-native-exec.sh: Sub-millisecond POSIX exec helper for siso-native tools.
# Usage: siso-native-exec.sh <tool_id> [args...]
# Fast path: execs ${SISO_NATIVE_BIN_DIR:-$HOME/.siso/native/bin}/<tool_id> directly (0 Python/Node overhead).
# Cold path: calls `siso-native ensure --id <tool_id>` once, then execs.
# Fallback : returns non-zero (126 disabled, 127 unavailable) so caller falls back cleanly.
set -u

if [ "$#" -lt 1 ] || [ -z "$1" ]; then
  exit 2
fi

tool_id=$1
shift

# Respect kill switches immediately.
case "${SISO_NATIVE_DISABLE:-}" in
  1|true|TRUE|yes|YES|on|ON) exit 126 ;;
esac

if [ -n "${SISO_NATIVE_DISABLE_IDS:-}" ]; then
  _old_ifs=$IFS
  IFS=,
  for _dis in $SISO_NATIVE_DISABLE_IDS; do
    # Trim leading/trailing spaces without bashisms.
    _dis=$(printf '%s' "$_dis" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')
    if [ "$_dis" = "$tool_id" ]; then
      IFS=$_old_ifs
      exit 126
    fi
  done
  IFS=$_old_ifs
fi

# 1. Sub-millisecond fast path: direct exec via symlink bin dir.
bin_dir=${SISO_NATIVE_BIN_DIR:-$HOME/.siso/native/bin}
fast_bin="$bin_dir/$tool_id"
[ -e "${bin_dir%/*}/off/$tool_id" ] && exit 126
if [ -x "$fast_bin" ] && [ -f "$fast_bin" ]; then
  exec "$fast_bin" "$@"
fi

# 2. Cold miss: locate siso-native CLI and ensure once.
script_dir=$(CDPATH='' cd -- "$(dirname -- "$0")" 2>/dev/null && pwd -P) || script_dir=""
siso_native_cli=""
if [ -n "$script_dir" ] && [ -x "$script_dir/../../bin/siso-native" ]; then
  siso_native_cli="$script_dir/../../bin/siso-native"
elif command -v siso-native >/dev/null 2>&1; then
  siso_native_cli=$(command -v siso-native)
fi

if [ -z "$siso_native_cli" ]; then
  exit 127
fi

if [ -n "${SISO_NATIVE_SRC:-}" ]; then
  built=$("$siso_native_cli" ensure --id "$tool_id" --lang "${SISO_NATIVE_LANG:-c11}" "$SISO_NATIVE_SRC" 2>/dev/null) || exit 127
else
  built=$("$siso_native_cli" ensure --id "$tool_id" 2>/dev/null) || exit 127
fi

if [ -n "$built" ] && [ -x "$built" ] && [ -f "$built" ]; then
  exec "$built" "$@"
fi

exit 127
