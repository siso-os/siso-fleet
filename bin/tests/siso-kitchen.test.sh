#!/bin/bash
# Planted-bug verification for bin/siso-kitchen (poteto-engineering §4: red on every planted fault, green on clean home).
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
KITCHEN="$ROOT/bin/siso-kitchen"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

make_clean_home() {
  rm -rf "$TMP"/.[!.]* "$TMP"/*
  mkdir -p "$TMP/Projects/siso-os" "$TMP/.claude" "$TMP/.codex" "$TMP/.gemini"
  touch "$TMP/Projects/siso-os/ARCHITECTURE.md" "$TMP/rc"
  cat > "$TMP/.claude/CLAUDE.md" <<'EOF'
# This machine: Omarchy laptop
- Map: `~/Projects/siso-os/ARCHITECTURE.md`
# Working with the owner
- Autonomy: do reversible work.
EOF
  cp "$TMP/.claude/CLAUDE.md" "$TMP/.codex/AGENTS.md"
  cp "$TMP/.claude/CLAUDE.md" "$TMP/.gemini/AGENTS.md"
  echo '{"hooks": {"UserPromptSubmit": [{"hooks": [{"command": "python3 full-send-gate.py"}]}]}}' > "$TMP/.codex/hooks.json"
  cat > "$TMP/.codex/config.toml" <<'EOF'
[features]
plugins = false
apps = false
memories = false
EOF
  python3 - "$KITCHEN" "$TMP/.claude/settings.json" "$TMP/rc" <<'PY'
import importlib.machinery, importlib.util, json, sys
loader = importlib.machinery.SourceFileLoader("kitchen", sys.argv[1])
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
loader.exec_module(mod)
json.dump({
    "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "python3 full-send-gate.py"}]}]},
    "permissions": {"deny": list(mod.REQUIRED_DENY)},
    "skillOverrides": {s: "off" for s in mod.REQUIRED_OFF_SKILLS},
    "env": {"RIPGREP_CONFIG_PATH": sys.argv[3], "BASH_MAX_OUTPUT_LENGTH": "12000", "MAX_MCP_OUTPUT_TOKENS": "12000"},
}, open(sys.argv[2], "w"))
PY
}

expect_fail() {
  local label="$1" pattern="$2"
  local out
  if out=$("$KITCHEN" check --home "$TMP" 2>&1); then
    echo "ERROR: expected FAIL for [$label] but got PASS: $out" >&2; exit 1
  fi
  grep -qE "$pattern" <<<"$out" || { echo "ERROR: [$label] failed with unexpected output: $out" >&2; exit 1; }
  echo "OK RED  [$label]"
}

# 0. Clean home passes
make_clean_home
"$KITCHEN" check --home "$TMP" >/dev/null
echo "OK GREEN [clean home]"

# 1. Plant missing anthropic-skills off + high BASH_MAX_OUTPUT_LENGTH
make_clean_home
python3 - "$TMP/.claude/settings.json" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
del d["skillOverrides"]["anthropic-skills:artifact-emulator"]
d["env"]["BASH_MAX_OUTPUT_LENGTH"] = "50000"
json.dump(d, open(sys.argv[1], "w"))
PY
expect_fail "claude floor regression" "dead/plugin skills not off"

# 2. Plant Codex plugins=true
make_clean_home
sed -i.bak 's/plugins = false/plugins = true/' "$TMP/.codex/config.toml"
expect_fail "codex plugins enabled" "missing \`plugins = false\`"

# 3. Plant ghost path reference
make_clean_home
for f in "$TMP/.claude/CLAUDE.md" "$TMP/.codex/AGENTS.md" "$TMP/.gemini/AGENTS.md"; do
  echo '- Missing: `~/Projects/siso-os/REPO-MAP.md`' >> "$f"
done
expect_fail "ghost path ref" "broken path reference"

# 4. Plant stale seat-limits/limits.json (> 30m old)
make_clean_home
mkdir -p "$TMP/SISO_Workspace/_data/seat-limits"
echo '{"schema":1,"written_at":"2026-12-01T00:00:00Z","seats":[]}' > "$TMP/SISO_Workspace/_data/seat-limits/limits.json"
if [[ -f "$ROOT/bin/seat-route" ]]; then
  expect_fail "stale seat-limits" "stale .* fix: seat-route tick"
else
  expect_fail "stale seat-limits" "stale .* seat-route not installed"
fi

# 5. Plant a RIPGREP_CONFIG_PATH that points at no file (17 Dec, a worker: rg ran unfenced)
make_clean_home
rm "$TMP/rc"
expect_fail "dead rg rc pointer" "RIPGREP_CONFIG_PATH=.*no file there"

# 6. Plant a seat without the full-send gate
make_clean_home
echo '{}' > "$TMP/.codex/hooks.json"
expect_fail "full-send gate missing" "full-send-gate UserPromptSubmit hook missing"
# Exercise quota with and without its sibling, without querying any accounts.
mkdir -p "$TMP/bin"
cp "$KITCHEN" "$TMP/bin/"
export PYTHONPATH="$ROOT/tools"
[[ $("$TMP/bin/siso-kitchen" quota) == *"seat-route not installed"* ]]
echo 'import sys; print(sys.argv[1])' > "$TMP/bin/seat-route"
[[ $("$TMP/bin/siso-kitchen" quota) == status ]]
echo "ALL 6 PLANTED-BUG CHECKS PASSED"
