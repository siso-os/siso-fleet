#!/usr/bin/env python3
"""check-pager-hardening.py: static CI gate ensuring non-interactive pager hardening never regresses.

Verifies every governed remote fleet, limactl, ssh, sync, and agent-guardrail script in this repo:
  - Enforces GIT_PAGER=cat, PAGER=cat, and LESS=-FRX in its environment / remote command string.
  - Uses `ssh -T` (disables pseudo-terminal allocation) for governed SSH helpers.
  - Preserves stdin on helpers that stream scripts, SQL, patches, tokens, or payloads (no `-n` on
    their ssh wrapper / pipe function), while redirecting unused stdin to /dev/null where specified.

Exit 0 when clean; exit 1 with file:line, rule id, and Fix on any regression.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

sys.path.insert(0, str(ROOT) + "/tools")
from control_plane.overlay import load_overlay_json  # noqa: E402

PRIVATE = load_overlay_json("factory/overlay/bin-check-pager-hardening.json", {}, local_only=True)

# Every governed script and its required invariants.
# Each entry: (rel_path, rules)
#   - require_env_tokens: list of regexes that must appear (e.g. GIT_PAGER, PAGER, LESS)
#   - require_ssh_disable_pty: bool — every non-comment `ssh ` invocation line must pass `-T`
#   - forbid_ssh_n_on_stdin: list of regexes naming lines/helpers that genuinely stream stdin
GOVERNED: list[dict] = [
    {"path": "bin/siso-machine-audit", "env": True, "lima_guest_env": True},
    {"path": "bin/siso-vm-admit", "env": True},
    {"path": "bin/pulse.py", "env": True, "ssh_T": True, "preserve_stdin_re": r"return \['ssh'"},
    {"path": "bin/fleet.py", "env": True, "ssh_T": True},
    {"path": "bin/tailnet.py", "env": True, "ssh_T": True},
    {"path": "bin/room.py", "env": True, "ssh_T": True, "preserve_stdin_re": r'"ssh", "-T"'},
    {"path": "bin/keep-check", "env": True, "ssh_T": True},
    {"path": "bin/releases.py", "env": True, "ssh_T": True},
    {"path": "bin/wake-audit", "env": True, "ssh_T": True},
    {"path": "bin/daily.py", "env": True, "ssh_T": True},
    {"path": "bin/seat-route", "private": True, "env": True, "ssh_T": True, "preserve_stdin_re": r"^SSH = "},
    {"path": "bin/siso-cert-remote", "env": True, "ssh_T": True},
    {"path": "bin/siso-owner-status", "private": True, "env": True, "ssh_T": True},
    {"path": "bin/siso-repo-vault", "env": True, "ssh_T": True, "preserve_stdin_re": r'sh\(\["ssh", "-T"'},
    {"path": "bin/siso-thread-vault", "env": True, "ssh_T": True},
    {"path": "bin/siso-publish-papers", "env": True, "ssh_T": True, "preserve_stdin_re": r'\["ssh", "-T"'},
    {"path": "bin/siso-remote-offload.mjs", "env": True, "ssh_T": True},
    {"path": "bin/siso-fleet-update", "env": True},
    {"path": "bin/siso-runtime-sync", "env": True},
    {"path": "bin/siso-agent-scope", "env": True},
    {"path": "bin/quiet-pass", "env": True},
    {"path": "tools/control_plane/context_compiler.py", "env": True},
    *PRIVATE.get("governed", []),  # scripts only a private checkout has
]

ENV_PATTERNS = {
    "GIT_PAGER=cat": re.compile(r"""GIT_PAGER['"\]]*\s*[:=]\s*['"]?cat['"]?"""),
    "PAGER=cat": re.compile(r"""\bPAGER['"\]]*\s*[:=]\s*['"]?cat['"]?"""),
    "LESS=-FRX": re.compile(r"""\bLESS['"\]]*\s*[:=]\s*['"]?-FRX['"]?"""),
}

# Matches actual ssh invocations in shell, Python argv lists, and JS spawn calls (skipping comments/docs).
SSH_SHELL_RE = re.compile(r"(?:^|[\s(`$|&;])ssh\s+(?!-G\b|-V\b|-S\b)(.+)")
SSH_PY_LIST_RE = re.compile(r"""\[['"]ssh['"],\s*([^\]\n]+)""")
SSH_JS_SPAWN_RE = re.compile(r"""(?:spawn|run)\(['"]ssh['"],\s*\[([^\]]+)\]""")
LIMA_SHELL_RE = re.compile(r"""\blimactl\s+shell\b.*""")


def _is_comment(line: str) -> bool:
    s = line.lstrip()
    return s.startswith("#") or s.startswith("//") or s.startswith('"""') or s.startswith("'")


def _has_dash_T(fragment: str) -> bool:
    return bool(re.search(r"""(?:^|[\s'"\[(])-T(?:$|[\s'"\])])""", fragment))


def _has_dash_n(fragment: str) -> bool:
    return bool(re.search(r"""(?:^|[\s'"\[(])-n(?:$|[\s'"\])])""", fragment))


def check_file(root: Path, spec: dict) -> list[str]:
    rel = spec["path"]
    p = root / rel
    if not p.is_file():
        return [f"{rel}:1 [missing-file] governed script missing. Fix: restore {rel} or update bin/check-pager-hardening.py."]
    text = p.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    errs: list[str] = []

    if spec.get("env"):
        for label, pat in ENV_PATTERNS.items():
            if not pat.search(text):
                errs.append(
                    f"{rel}:1 [pager-env-missing] missing {label}. "
                    f"Fix: enforce GIT_PAGER=cat, PAGER=cat, LESS=-FRX in env and remote command wrappers."
                )

    if spec.get("ssh_T"):
        for idx, line in enumerate(lines, 1):
            if _is_comment(line):
                continue
            # Check Python list form first, then JS spawn, then raw shell line.
            m = SSH_PY_LIST_RE.search(line)
            if m:
                frag = m.group(1)
                if "'-G'" in frag or '"-G"' in frag:
                    continue
                if not _has_dash_T(frag):
                    errs.append(
                        f"{rel}:{idx} [ssh-pty-enabled] ssh invocation lacks -T. "
                        f"Fix: pass '-T' to disable pseudo-terminal allocation while preserving stdin if piped."
                    )
                continue
            m = SSH_JS_SPAWN_RE.search(line)
            if m:
                frag = m.group(1)
                if not _has_dash_T(frag):
                    errs.append(
                        f"{rel}:{idx} [ssh-pty-enabled] ssh invocation lacks -T. "
                        f"Fix: pass '-T' in ssh args to disable pseudo-terminal allocation."
                    )
                continue
            # Raw shell command invocations and rsync `-e "ssh ..."` strings
            if re.search(r"""(?:^|[;&|]\s*|\$\(|\btimeout\s+\d+\s+|\brun\s+)ssh\s+-o\b""", line) and not _has_dash_T(line):
                errs.append(
                    f"{rel}:{idx} [ssh-pty-enabled] shell ssh invocation lacks -T. "
                    f"Fix: add `-T` to disable PTY allocation (add `-n` and `</dev/null` only if stdin is unused)."
                )
            elif re.search(r"""['"]ssh\s+-o\b""", line) and not _has_dash_T(line):
                errs.append(
                    f"{rel}:{idx} [ssh-pty-enabled] embedded ssh command lacks -T. "
                    f"Fix: add `-T` to disable PTY allocation."
                )
            elif re.search(r"""\bSSH_OPTS=\((?!.*-T\b)""", line):
                errs.append(
                    f"{rel}:{idx} [ssh-pty-enabled] SSH_OPTS lacks -T. "
                    f"Fix: include `-T` in SSH_OPTS to disable PTY allocation."
                )

    if spec.get("lima_guest_env"):
        found_lima = False
        for idx, line in enumerate(lines, 1):
            if _is_comment(line):
                continue
            window = "\n".join(lines[idx - 1 : min(len(lines), idx + 3)])
            is_lima_shell = ("limactl" in line and "shell" in line) or (
                "_limactl(" in line and '"shell"' in "\n".join(lines[idx - 1 : min(len(lines), idx + 2)])
            )
            if not is_lima_shell:
                continue
            # Skip grep/pgrep pattern checks like `pgrep -f 'limactl shell.*$VM'`
            if "pgrep" in line and "limactl shell" in line and re.search(r"""pgrep\s+[^'"]*['"][^'"]*limactl shell""", line):
                continue
            if "running 'limactl shell" in line:
                continue
            found_lima = True
            # Check this line or next 3 lines (for multiline Python subprocess calls)
            if "GIT_PAGER=cat" not in window or "PAGER=cat" not in window or "LESS=-FRX" not in window:
                errs.append(
                    f"{rel}:{idx} [lima-guest-pager-env] limactl shell lacks guest GIT_PAGER=cat PAGER=cat LESS=-FRX. "
                    f"Fix: pass `env GIT_PAGER=cat PAGER=cat LESS=-FRX` inside the guest command (after `sudo` when elevated)."
                )
        if not found_lima:
            errs.append(f"{rel}:1 [lima-check-stale] expected limactl shell call not found; update bin/check-pager-hardening.py.")

    if spec.get("preserve_stdin_re"):
        pat = re.compile(spec["preserve_stdin_re"])
        for idx, line in enumerate(lines, 1):
            if _is_comment(line):
                continue
            if pat.search(line) and _has_dash_n(line):
                errs.append(
                    f"{rel}:{idx} [stdin-clobbered] helper streams stdin but passes -n. "
                    f"Fix: use `-T` (disables PTY) without `-n` so piped input reaches the remote command."
                )

    return errs


def check_all(root: Path = ROOT, *, skipped: list[str] | None = None) -> list[str]:
    errors: list[str] = []
    public = not ((root / "factory").is_dir() or (root / "files").is_dir())
    for spec in GOVERNED:
        if public and spec.get("private") and not (root / spec["path"]).exists():
            if skipped is not None:
                skipped.append(spec["path"])
            continue
        errors.extend(check_file(root, spec))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Static CI gate ensuring non-interactive pager hardening never regresses.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        default=None,
        help="Repository root directory to check (default: parent of bin/).",
    )
    args = parser.parse_args(argv)
    root = Path(args.root).resolve() if args.root else ROOT
    skipped = []
    errors = check_all(root, skipped=skipped)
    for path in skipped:
        print(f"SKIP: {path} not installed in this public copy")
    if errors:
        for e in errors:
            print(e, file=sys.stderr)
        print(f"FAIL: {len(errors)} pager-hardening violation(s)", file=sys.stderr)
        return 1
    print(f"PASS: {len(GOVERNED) - len(skipped)} governed scripts satisfy non-interactive pager hardening")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
