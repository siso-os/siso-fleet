"""$0 GitHub Pro Public Cloud Burst Matrix Dispatcher (Magic-W4D Dim D).

Dispatches public OSS parallel sweeps (Blood builds, Rattle proofs, mutation
shards, everyStop/tear seed farms, benchmarks) onto GitHub Pro's free unlimited
public runners (`siso-os/*`) with a HARD FAIL-CLOSED PRIVACY WALL:

  1. Public Repo Allowlist: ONLY `siso-os/*` is allowed by default; private orgs
     (`sisodias/*`, `sisolabs/*`, and those the private overlay names) and any
     non-allowlisted repo are unconditionally blocked before any API call.
  2. Secret & Private-Term Deny Scan: refuses any secret token, private key,
     email, Tailscale/RFC1918 IP, `.local` hostname, or client/private term in
     any repo, workflow, ref, sweep, or input key/value. Never echoes secret
     values in error messages.
  3. GitHub Pro 40-Runner Ceiling: enforces `1 <= shards <= 40` so every burst
     stays within GitHub Pro's $0 public concurrency limit.

Pure Python 3 stdlib. Entry point: bin/siso-gh-matrix.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

MAX_PUBLIC_SHARDS = 40
DEFAULT_REPO = "siso-os/siso-ecosystem"
DEFAULT_REF = "main"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
ALLOWED_PUBLIC_ORGS = frozenset({"siso-os"})

sys.path.insert(0, ROOT + "/tools")
from control_plane.overlay import load_overlay_json  # noqa: E402

PRIVATE = load_overlay_json("factory/overlay/tools-gh_matrix.json", {})
FORBIDDEN_ORGS = frozenset({"sisodias", "sisolabs", *PRIVATE.get("forbidden_orgs", ())})
SWEEP_PRESETS = frozenset({"blood", "rattle", "mutation", "seed-farm", "bench", "custom"})

EXIT_USAGE = 2
EXIT_PRIVACY_BLOCK = 3
EXIT_DISPATCH_ERR = 4

REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
WORKFLOW_RE = re.compile(r"^(?:[A-Za-z0-9._-]+\.(?:ya?ml)|\d+)$")
REF_RE = re.compile(r"^[A-Za-z0-9._/@+-]+$")
INPUT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")

# Fail-closed secret, PII, private-network, and client-name deny rules.
DENY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{16,}\b|\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("api-secret-key", re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{16,}\b")),
    ("aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("private-key-pem", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("jwt-token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    ("secret-assignment", re.compile(
        r"(?i)\b(?:api[_-]?key|secret[_-]?key|access[_-]?token|auth[_-]?token|private[_-]?key|"
        r"client[_-]?secret|password|passwd|bearer)\s*[:=]\s*\S+"
    )),
    ("secret-file-ref", re.compile(r"(?i)(?:^|[/\s])\.env(?:\.[A-Za-z0-9_-]+)?\b|\.(?:pem|p12|pfx|key)\b")),
    ("email-address", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("tailscale-ip", re.compile(r"\b100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
    ("tailscale-dns", re.compile(r"(?i)\b[A-Za-z0-9-]+\.ts\.net\b")),
    ("private-ip", re.compile(
        r"\b(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
        r"172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})\b"
    )),
    ("local-hostname", re.compile(r"(?i)\b[A-Za-z0-9-]+\.local\b")),
    ("private-org", re.compile(r"(?i)\b(?:sisodias|sisolabs)\b")),
    *((rule, re.compile(pattern)) for rule, pattern in PRIVATE.get("deny", {}).items()),  # client names
)


class PrivacyBlockError(ValueError):
    """Raised when a dispatch request violates the public-only privacy wall or concurrency cap."""


def validate_repo(repo: str) -> tuple[str, str]:
    """Fail-closed validation ensuring `repo` is an allowlisted public `siso-os/*` repo."""
    if not isinstance(repo, str) or not REPO_RE.fullmatch(repo) or ".." in repo:
        raise PrivacyBlockError(f"BLOCKED invalid repository identifier: {repo!r}")
    org, name = repo.split("/", 1)
    org_lc = org.lower()
    if org_lc in FORBIDDEN_ORGS:
        raise PrivacyBlockError(
            f"BLOCKED private/client org '{org}': siso-gh-matrix only dispatches to public siso-os/* repos"
        )
    if org_lc not in ALLOWED_PUBLIC_ORGS:
        raise PrivacyBlockError(
            f"BLOCKED non-allowlisted org '{org}': allowed public orgs = {sorted(ALLOWED_PUBLIC_ORGS)}"
        )
    # Also scan repo name itself for private/client terms.
    scan_text("repo", name)
    return org, name


def scan_text(field_name: str, text: str) -> None:
    """Fail-closed scan of a single string field. Never includes raw value in raised error."""
    if not isinstance(text, str):
        raise PrivacyBlockError(f"BLOCKED non-string value in field '{field_name}'")
    for rule_name, pattern in DENY_PATTERNS:
        if pattern.search(text):
            raise PrivacyBlockError(
                f"BLOCKED by privacy wall ({rule_name}) in field '{field_name}': "
                "secrets, client names, emails, private orgs, and private/Tailscale IPs are forbidden on public runners"
            )


def validate_inputs(
    *,
    repo: str,
    workflow: str,
    ref: str,
    shards: int,
    sweep: str | None = None,
    inputs: dict[str, str] | None = None,
) -> dict[str, str]:
    """Run all fail-closed privacy, syntax, and concurrency checks before any dispatch."""
    validate_repo(repo)

    if not isinstance(workflow, str) or not WORKFLOW_RE.fullmatch(workflow) or ".." in workflow:
        raise PrivacyBlockError(f"BLOCKED invalid workflow name: {workflow!r} (expect <name>.yml or workflow id)")
    scan_text("workflow", workflow)

    if not isinstance(ref, str) or not REF_RE.fullmatch(ref) or ".." in ref or ref.startswith("-"):
        raise PrivacyBlockError(f"BLOCKED invalid git ref: {ref!r}")
    scan_text("ref", ref)

    if not isinstance(shards, int) or isinstance(shards, bool):
        raise ValueError("shards must be an integer")
    if shards < 1:
        raise ValueError("shards must be >= 1")
    if shards > MAX_PUBLIC_SHARDS:
        raise PrivacyBlockError(
            f"BLOCKED shards={shards} exceeds GitHub Pro public burst ceiling of {MAX_PUBLIC_SHARDS} concurrent jobs"
        )

    if sweep is not None:
        if sweep not in SWEEP_PRESETS:
            raise ValueError(f"unknown --sweep {sweep!r}; choose from {sorted(SWEEP_PRESETS)}")
        scan_text("sweep", sweep)

    clean_inputs: dict[str, str] = {}
    for k, v in sorted((inputs or {}).items()):
        if not INPUT_KEY_RE.fullmatch(k):
            raise PrivacyBlockError(f"BLOCKED invalid workflow input key: {k!r}")
        # Never allow input keys that look like secret carriers even if their value looks benign.
        if re.search(r"(?i)(?:secret|token|password|passwd|private_key|credential|api_key)", k):
            raise PrivacyBlockError(
                f"BLOCKED by privacy wall (secret-key-name) in input key '{k}': "
                "never pass credentials through public workflow_dispatch inputs"
            )
        scan_text(f"input-key:{k}", k)
        scan_text(f"input:{k}", str(v))
        clean_inputs[k] = str(v)

    return clean_inputs


def build_dispatch_plan(
    *,
    repo: str,
    workflow: str,
    ref: str = DEFAULT_REF,
    shards: int = 1,
    sweep: str | None = None,
    inputs: dict[str, str] | None = None,
    dry_run: bool = True,
) -> dict:
    """Validate everything fail-closed and return a deterministic workflow dispatch plan."""
    clean_inputs = validate_inputs(
        repo=repo,
        workflow=workflow,
        ref=ref,
        shards=shards,
        sweep=sweep,
        inputs=inputs,
    )

    dispatches: list[dict] = []
    for idx in range(1, shards + 1):
        shard_inputs = dict(clean_inputs)
        if sweep:
            shard_inputs.setdefault("sweep", sweep)
        shard_inputs["shard_index"] = str(idx)
        shard_inputs["shard_total"] = str(shards)

        cmd = ["gh", "workflow", "run", workflow, "--repo", repo, "--ref", ref]
        for k in sorted(shard_inputs):
            cmd.extend(["-f", f"{k}={shard_inputs[k]}"])

        dispatches.append({
            "shard_index": idx,
            "shard_total": shards,
            "inputs": shard_inputs,
            "command": cmd,
        })

    return {
        "schema": "siso.gh-matrix/1",
        "mode": "dry-run" if dry_run else "live",
        "repo": repo,
        "workflow": workflow,
        "ref": ref,
        "sweep": sweep,
        "shards": shards,
        "concurrency_cap": MAX_PUBLIC_SHARDS,
        "runner_tier": "github-pro-public-free",
        "cost_usd": 0,
        "privacy_checks": {
            "repo_allowlisted": True,
            "payload_clean": True,
            "concurrency_within_cap": True,
            "live_visibility_verified": False,
        },
        "dispatches": dispatches,
    }


def verify_public_repo_live(repo: str) -> None:
    """Live fail-closed check via `gh api` confirming target repo is genuinely public on GitHub."""
    validate_repo(repo)
    proc = subprocess.run(
        ["gh", "api", f"repos/{repo}", "--jq", ".private"],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise PrivacyBlockError(
            f"BLOCKED live visibility check failed for '{repo}' (exit {proc.returncode}): "
            "refusing to dispatch without proof that repo is public"
        )
    if proc.stdout.strip().lower() != "false":
        raise PrivacyBlockError(
            f"BLOCKED '{repo}' is NOT public (private={proc.stdout.strip()!r}): "
            "refusing to spend private minutes or leak work"
        )


def execute_plan(plan: dict) -> dict:
    """Execute a validated dispatch plan against GitHub Actions (`dry-run` makes zero network calls)."""
    if plan["mode"] == "dry-run":
        return plan

    verify_public_repo_live(plan["repo"])
    plan["privacy_checks"]["live_visibility_verified"] = True

    results: list[dict] = []
    for item in plan["dispatches"]:
        proc = subprocess.run(
            item["command"],
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        results.append({
            "shard_index": item["shard_index"],
            "returncode": proc.returncode,
            "ok": proc.returncode == 0,
            "stderr": proc.stderr.strip()[:200] if proc.returncode != 0 else "",
        })
    plan["results"] = results
    plan["dispatched_ok"] = sum(1 for r in results if r["ok"])
    plan["dispatched_failed"] = sum(1 for r in results if not r["ok"])
    return plan


def parse_kv_inputs(raw_items: list[str] | None) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for item in raw_items or []:
        if "=" not in item:
            raise ValueError(f"--input expects KEY=VALUE, got: {item!r}")
        key, val = item.split("=", 1)
        if not key:
            raise ValueError(f"--input key cannot be empty: {item!r}")
        parsed[key] = val
    return parsed


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="siso-gh-matrix",
        description="Dispatch $0 GitHub Pro public-runner parallel sweeps (siso-os/* only, fail-closed privacy wall).",
    )
    ap.add_argument("--repo", default=DEFAULT_REPO, help=f"Target public repo (default: {DEFAULT_REPO}; siso-os/* only).")
    ap.add_argument("--workflow", required=True, help="Workflow filename (e.g. one-pass.yml, blood-sweep.yml).")
    ap.add_argument("--ref", default=DEFAULT_REF, help=f"Git ref/branch (default: {DEFAULT_REF}).")
    ap.add_argument("--shards", type=int, default=1, help=f"Parallel shards 1..{MAX_PUBLIC_SHARDS} (default: 1).")
    ap.add_argument("--sweep", choices=sorted(SWEEP_PRESETS), default=None, help="Optional sweep kind tag.")
    ap.add_argument("--input", "-f", dest="inputs", action="append", default=[], metavar="KEY=VALUE",
                    help="Repeatable workflow_dispatch input (scanned by privacy wall).")
    ap.add_argument("--dry-run", action="store_true", help="Validate all gates and print exact dispatch plan JSON without dispatching.")
    ap.add_argument("--json", action="store_true", help="Emit JSON output.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        kv = parse_kv_inputs(args.inputs)
        plan = build_dispatch_plan(
            repo=args.repo,
            workflow=args.workflow,
            ref=args.ref,
            shards=args.shards,
            sweep=args.sweep,
            inputs=kv,
            dry_run=args.dry_run,
        )
        if not args.dry_run and not PRIVATE.get("deny") and os.path.isdir(os.path.join(ROOT, "factory", "overlay")):
            raise PrivacyBlockError("BLOCKED: this private checkout has no client names to scan for (tools-gh_matrix.json)")
        outcome = execute_plan(plan)
    except PrivacyBlockError as exc:
        print(f"siso-gh-matrix: {exc}", file=sys.stderr)
        return EXIT_PRIVACY_BLOCK
    except ValueError as exc:
        print(f"siso-gh-matrix: usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.dry_run or args.json:
        print(json.dumps(outcome, indent=2))
    else:
        print(
            f"siso-gh-matrix: dispatched {outcome.get('dispatched_ok', 0)}/{outcome['shards']} shards "
            f"to {outcome['repo']} ({outcome['workflow']}@{outcome['ref']}, $0 public tier)"
        )

    if not args.dry_run and outcome.get("dispatched_failed", 0) > 0:
        return EXIT_DISPATCH_ERR
    return 0


if __name__ == "__main__":
    sys.exit(main())
