#!/bin/bash
# The Mac mini's storage vault: unlock and mount it as soon as it is plugged in, then hand the Mini to Disk OS.
# On mount it runs `siso-disk reconcile` (finish any intent a missing vault left PENDING/MOVED) and kicks Disk OS's
# guard. The retired com.siso.machines-disk-floor and com.siso.estate-* agents are never started (nothing new is
# synced onto the external vault).
# It then starts the jobs in NEEDS_DRIVE: at a reboot they run before the drive is mounted, fail, and would otherwise
# wait up to 12 hours for their next turn.
# Runs on the Mini every 5 minutes and whenever a disk mounts (launchd com.siso.machines-vault-watch,
# `bin/vault-watch.sh install`), from the siso-os-live checkout, so a landed change needs no second install.
# The passphrase comes from the login keychain item "SISO-STORAGE-VAULT" straight into diskutil; it is never printed or
# written. One JSON line per change to ~/.local/state/machines/vault-watch.jsonl. Owner: the machines lane.
set -u
NAME=SISO-STORAGE-VAULT
V=${VAULT_WATCH_VOLUME:-/Volumes/$NAME}
STATE=${VAULT_WATCH_STATE:-$HOME/.local/state/machines}; mkdir -p "$STATE"
LOG=$STATE/vault-watch.jsonl; LAST=$STATE/vault-watch.last
free() { { df -k /System/Volumes/Data 2>/dev/null || df -k "$HOME"; } | awk 'NR==2{printf "%.1f", $4/1048576}'; }
# A state is remembered for this boot only: "mounted" from before a power cut must not hide the mount after it.
BOOT=${VAULT_WATCH_BOOT:-$(sysctl -n kern.bootsessionuuid 2>/dev/null)}
note() { [ "$(cat "$LAST" 2>/dev/null)" = "$1 $BOOT" ] && return 1; echo "$1 $BOOT" > "$LAST"; record "$1"; }
record() { printf '{"at":"%s","state":"%s","free_gib":%s}\n' "$(date -u +%FT%TZ)" "$1" "$(free)" >> "$LOG"; }

DISK_OS_BIN=${DISK_OS_BIN:-$HOME/.local/bin/siso-disk}
LAUNCHCTL=${VAULT_WATCH_LAUNCHCTL:-launchctl}
# Jobs that fail without the drive and have no retry of their own. A job launchd already restarts until it works
# (KeepAlive, like com.siso.corpus-transcripts) or that runs every minute does not belong here.
NEEDS_DRIVE="com.siso.transcript-vault com.siso.corpus-offyt-publishers com.siso.foundry-heartbeat"
# Disk OS owns the floor. Reconcile first (a vault that vanished mid-move leaves intents), then wake its guard and the
# drive-dependent jobs. Retired com.siso.machines-disk-floor is never kickstarted; missing agents are skipped.
reconcile() {
  local rc=0
  if [ -x "$DISK_OS_BIN" ]; then
    "$DISK_OS_BIN" reconcile --json >/dev/null 2>&1 || rc=$?
  else rc=127; fi
  for job in com.siso.disk-guard $NEEDS_DRIVE; do
    "$LAUNCHCTL" kickstart "gui/$(id -u)/$job" >/dev/null 2>&1   # one that is already running is left alone
  done
  return $rc
}

if [ "${1:-}" = install ]; then
  p=~/Library/LaunchAgents/com.siso.machines-vault-watch.plist; dst=$HOME/.local/share/siso-os-live/bin/vault-watch.sh
  [ -f "$dst" ] || { echo "no live checkout at $dst" >&2; exit 1; }
  cat > "$p" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>com.siso.machines-vault-watch</string>
<key>ProgramArguments</key><array><string>/bin/bash</string><string>$dst</string></array>
<key>StartInterval</key><integer>300</integer><key>RunAtLoad</key><true/><key>StartOnMount</key><true/>
<key>ProcessType</key><string>Standard</string>
<key>LowPriorityIO</key><true/><key>LowPriorityBackgroundIO</key><true/>
<key>StandardErrorPath</key><string>$STATE/vault-watch.err</string>
</dict></plist>
EOF
  launchctl bootout "gui/$(id -u)/com.siso.machines-vault-watch" 2>/dev/null
  launchctl bootstrap "gui/$(id -u)" "$p" && echo "installed: $p"; exit
fi

if [ ! -d "$V" ]; then
  dev=$(diskutil apfs list 2>/dev/null | awk -v n="$NAME" '/Volume disk[0-9]+s[0-9]+/{for(i=1;i<=NF;i++) if($i ~ /^disk[0-9]+s[0-9]+$/) d=$i} $0 ~ "Name:[ ]+"n"( |$)"{print d; exit}')
  if [ -z "$dev" ]; then note detached; exit 0; fi
  security find-generic-password -l "$NAME" -w 2>/dev/null | diskutil apfs unlockVolume "$dev" -stdinpassphrase >/dev/null 2>&1
  [ -d "$V" ] || diskutil mount "$dev" >/dev/null 2>&1
  if [ ! -d "$V" ]; then note "attached-but-locked"; exit 1; fi
fi
# Just mounted: reconcile through Disk OS now rather than at the next guard tick.
note mounted && { reconcile || record "mounted-reconcile-failed"; }
exit 0
