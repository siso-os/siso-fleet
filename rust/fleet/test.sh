#!/bin/sh
# Every test of one Rust tool, quicker than `cargo test --release`: the same optimisation without whole-program linking,
# and its test programs side by side. usage: rust/fleet/test.sh siso-room-fast|siso-history|siso-codegraphd
set -eu
cd "$(dirname "$0")/../$1"
export CARGO_BUILD_JOBS="${CARGO_BUILD_JOBS:-3}" CARGO_PROFILE_RELEASE_LTO=off CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16
export CARGO_TARGET_DIR="${CARGO_TARGET_DIR:-$PWD/target}/tests"
cargo=$(command -v cargo || echo "$HOME/.cargo/bin/cargo")
logs=$(mktemp -d)
trap 'rm -rf "$logs"' EXIT
nice -n 15 "$cargo" test --release --locked --no-run --message-format=json-render-diagnostics >"$logs/build.json"
python3 - "$logs/build.json" >"$logs/programs" <<'P'
import json, sys
for line in open(sys.argv[1]):
    m = json.loads(line)
    if m.get("executable") and m.get("profile", {}).get("test"):
        print(m["executable"])
P
[ -s "$logs/programs" ] || { echo "no test programs were built" >&2; exit 1; }
CARGO_MANIFEST_DIR=$PWD xargs -P 3 -I{} sh -c '
  log=$(mktemp "$1/run.XXXXXX")
  if nice -n 15 "$2" >"$log" 2>&1; then grep "^test result" "$log" | sed "s|^|$(basename "$2"): |"
  else cat "$log"; exit 1; fi' - "$logs" {} <"$logs/programs"
# The Python that calls it must get the same answers from this build as from its own code.
if [ "$1" = siso-history ]; then
  SISO_TEST_HISTORY_BIN="$CARGO_TARGET_DIR/release/siso-history" python3 ../../bin/tests/test_agent_history_rust.py
fi
