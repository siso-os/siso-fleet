"""siso-launch-preflight: fast, deterministic pre-launch gate for T3 agent launches (IDEA-062).

Prevents the 22/57 T3 launch failure classes before a thread or worktree is created:
  1. environmentId reachable (present in snapshot, connected/ready, not expired)
  2. projectId present and bound to the target environment, repo, and tenant
  3. worktree isolation validity (supported isolation, git repo, clean/valid base, no branch/path conflict)
  4. exact providerInstanceId + model present in current host catalog (catches stale CLI model drift
     and enforces governed model policy via control_plane.route.model_verdict)
  5. affirmative siso-room agent capacity check (reuses control_plane.route.agent_capacity)

Modes:
  --shadow   evaluate and log verdict (if --audit-log is set), print findings + fixes, exit 0
  --enforce  fail-closed: exit 0 on PASS, exit 1 on BLOCK with actionable fix lines (default)

Exit codes:
  0  PASS (or SHADOW_BLOCK in --shadow mode)
  1  BLOCK (in --enforce mode)
  2  invalid input / malformed JSON / bad CLI arguments

Privacy wall: reads only caller-supplied launch snapshots (or optional local git metadata via --repo).
Never opens T3 transcripts, secrets, `.credentials/`, or prompts, and never echoes arbitrary free text.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
import subprocess
import sys

from . import leases as L
from . import provider_probe as PP
from . import route as R
from .overlay import load_overlay_json

SCHEMA = "siso.launch-preflight/1"
_PRIVATE = load_overlay_json("factory/overlay/tools-control_plane.json", {})
OWNER = _PRIVATE.get("owner") or "the owner"
WORKER = _PRIVATE.get("worker") or "worker"   # the roster name of the machine for bulk work
INPUT_LIMIT = 1_000_000  # bytes/chars
MAX_ID = 160

REACHABLE_STATUSES = frozenset({"connected", "ready", "online", "reachable", "ok", "active", "linked"})
UNREACHABLE_STATUSES = frozenset({"disconnected", "offline", "unreachable", "error", "dead", "down", "failed", "stale"})
EXPIRED_STATUSES = frozenset({"expired", "revoked"})
PROVIDER_READY_STATUSES = frozenset({"ready", "available", "ok", "online", "active"})
PROVIDER_BAD_STATUSES = frozenset({"unavailable", "offline", "disabled", "error", "quota_exhausted", "expired", "down"})
PLACEHOLDER_IDS = frozenset({"", "none", "null", "default", "tbd", "unknown", "?", "n/a", "unset"})
VALID_ISOLATIONS = frozenset({"shared", "worktree"})
HEAVY_ETL_WORKLOADS = frozenset({"etl", "bulk-data", "duckdb", "heavy-build"})
LAPTOP_HEAVY_DISK_GIB = 10.0


class PreflightError(ValueError):
    """Malformed input or CLI usage: exit 2."""


def _need(ok: bool, msg: str) -> None:
    if not ok:
        raise PreflightError(msg)


def _clean_str(v, allow_empty: bool = False) -> str | None:
    if v is None:
        return None
    if not isinstance(v, str):
        raise PreflightError(f"expected string, got {type(v).__name__}")
    s = v.strip()
    if not allow_empty and not s:
        return None
    if not s.isprintable() or len(s) > MAX_ID:
        raise PreflightError("identifier must be printable and <= 160 chars")
    return s


def _parse_iso(ts: str, what: str) -> datetime:
    _need(isinstance(ts, str) and bool(ts.strip()), f"{what} must be an ISO-8601 timestamp")
    try:
        dt = datetime.fromisoformat(ts.strip().replace("Z", "+00:00"))
    except ValueError as e:
        raise PreflightError(f"{what} is not a valid ISO-8601 timestamp") from e
    _need(dt.tzinfo is not None, f"{what} must include a timezone")
    return dt.astimezone(timezone.utc)


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise PreflightError("duplicate key in JSON input")
    return obj


def parse_input_text(raw: str) -> dict:
    _need(isinstance(raw, str), "input must be text")
    _need(len(raw) <= INPUT_LIMIT, "input exceeds 1,000,000 byte limit")
    _need(bool(raw.strip()), "empty JSON input")
    try:
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError) as e:
        raise PreflightError(f"invalid JSON input: {type(e).__name__}") from e
    _need(isinstance(data, dict), "top-level input must be a JSON object")
    return data


def _finding(code: str, field: str, msg: str, fix: str) -> dict:
    return {"code": code, "field": field, "msg": msg, "fix": fix}


def inspect_local_worktree(repo_path: str, base_ref: str | None = None, branch: str | None = None,
                           worktree_path: str | None = None) -> dict:
    """Offline read-only inspection of a local git checkout for worktree preflight."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")

    def git(*args: str) -> tuple[int, str]:
        try:
            r = subprocess.run(["git", "-C", repo_path, *args], env=env, capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=10)
            return r.returncode, r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return 124, ""

    rc, top = git("rev-parse", "--show-toplevel")
    if rc != 0 or not top:
        return {"isGitRepo": False, "baseClean": False, "baseValid": False, "validBaseRefs": [],
                "activeBranches": [], "activeWorktrees": [], "conflict": False}

    rc_st, st_out = git("status", "--porcelain")
    base_clean = (rc_st == 0 and st_out == "")

    valid_refs = []
    for ref in ("origin/main", "origin/master", "origin/HEAD", "main", "master", "HEAD"):
        if git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")[0] == 0:
            valid_refs.append(ref)
    base_valid = True
    if base_ref:
        if base_ref in valid_refs or git("rev-parse", "--verify", "--quiet", f"{base_ref}^{{commit}}")[0] == 0:
            if base_ref not in valid_refs:
                valid_refs.append(base_ref)
        else:
            base_valid = False

    active_branches, active_worktrees = [], []
    rc_wt, wt_out = git("worktree", "list", "--porcelain")
    if rc_wt == 0:
        for ln in wt_out.splitlines():
            if ln.startswith("worktree "):
                active_worktrees.append(os.path.realpath(ln[9:].strip()))
            elif ln.startswith("branch refs/heads/"):
                active_branches.append(ln[len("branch refs/heads/"):].strip())

    conflict = False
    if branch and branch in active_branches:
        conflict = True
    if worktree_path and os.path.realpath(worktree_path) in active_worktrees:
        conflict = True

    return {
        "isGitRepo": True,
        "baseClean": base_clean,
        "baseValid": base_valid,
        "validBaseRefs": valid_refs,
        "activeBranches": active_branches,
        "activeWorktrees": active_worktrees,
        "conflict": conflict,
    }


def _check_environment(req: dict, envs: list, now: datetime) -> tuple[list[dict], dict | None]:
    findings: list[dict] = []
    env_id = _clean_str(req.get("environmentId"))
    if not env_id or env_id.lower() in PLACEHOLDER_IDS:
        findings.append(_finding(
            "ENV_MISSING", "environmentId",
            "launch request is missing a valid environmentId",
            "Pass a reachable environmentId from t3_environment_links before launching",
        ))
        return findings, None

    matched = next((e for e in envs if isinstance(e, dict) and e.get("environmentId") == env_id), None)
    if matched is None:
        avail = [e["environmentId"] for e in envs if isinstance(e, dict) and isinstance(e.get("environmentId"), str)][:4]
        hint = f"available: {', '.join(avail)}" if avail else "link host via t3_environment_link"
        findings.append(_finding(
            "ENV_ABSENT", "environmentId",
            f"environmentId {env_id!r} is not in the current environment catalog",
            f"Select a registered environmentId ({hint})",
        ))
        return findings, None

    status = str(matched.get("status") or "").strip().lower()
    reachable = matched.get("reachable")
    if reachable is not None:
        _need(isinstance(reachable, bool), "environment.reachable must be a boolean")

    exp_raw = matched.get("expiresAt") or matched.get("expires_at")
    exp_dt = _parse_iso(exp_raw, "environment.expiresAt") if exp_raw is not None else None
    expired_by_time = exp_dt is not None and exp_dt <= now
    expired_by_status = status in EXPIRED_STATUSES
    expired = expired_by_time or expired_by_status
    if expired_by_time:
        findings.append(_finding(
            "ENV_EXPIRED", "environmentId",
            f"environmentId {env_id!r} pairing link expired at {exp_dt.isoformat()}",
            "Renew the environment link via t3-link-renew / t3_environment_link before launching",
        ))
    elif expired_by_status:
        findings.append(_finding(
            "ENV_EXPIRED", "environmentId",
            f"environmentId {env_id!r} is marked {status}",
            "Renew the environment link via t3-link-renew / t3_environment_link before launching",
        ))

    if not expired:
        if reachable is False or status in UNREACHABLE_STATUSES or (status and status not in REACHABLE_STATUSES):
            why = f"status={status}" if status else "reachable=false"
            findings.append(_finding(
                "ENV_UNREACHABLE", "environmentId",
                f"environmentId {env_id!r} is unreachable ({why})",
                f"Verify host connectivity or switch to a connected environmentId instead of {env_id!r}",
            ))
        elif reachable is None and not status:
            findings.append(_finding(
                "ENV_UNREACHABLE", "environmentId",
                f"environmentId {env_id!r} lacks affirmative reachable/status evidence",
                "Refresh t3_environment_links so environment status/reachability is confirmed",
            ))

    return findings, matched


def _check_project(req: dict, projects: list, env_id: str | None) -> tuple[list[dict], dict | None]:
    findings: list[dict] = []
    proj_id = _clean_str(req.get("projectId"))
    if not proj_id or proj_id.lower() in PLACEHOLDER_IDS:
        findings.append(_finding(
            "PROJECT_MISSING", "projectId",
            "launch request is missing a valid projectId",
            "Supply the registered projectId for the target repository before launching",
        ))
        return findings, None

    on_env = [p for p in projects if isinstance(p, dict) and p.get("projectId") == proj_id
              and (env_id is None or p.get("environmentId") in (None, env_id))]
    any_env = [p for p in projects if isinstance(p, dict) and p.get("projectId") == proj_id]
    if not any_env:
        findings.append(_finding(
            "PROJECT_ABSENT", "projectId",
            f"projectId {proj_id!r} is not registered in the projects catalog",
            "Query t3_project_list and pass a registered projectId matching the target repo",
        ))
        return findings, None
    if not on_env:
        other_env = any_env[0].get("environmentId")
        findings.append(_finding(
            "PROJECT_ENV_MISMATCH", "projectId",
            f"projectId {proj_id!r} belongs to environment {other_env!r}, not {env_id!r}",
            f"Use the projectId registered on environment {env_id!r}, or target environment {other_env!r}",
        ))
        return findings, any_env[0]

    proj = on_env[0]
    req_repo = _clean_str(req.get("repo"))
    proj_repo = _clean_str(proj.get("repo"))
    if req_repo:
        if not proj_repo:
            findings.append(_finding(
                "PROJECT_REPO_MISMATCH", "projectId",
                f"projectId {proj_id!r} has no repo bound; cannot verify target repo {req_repo!r}",
                f"Bind project {proj_id!r} to {req_repo!r} or pick the projectId for {req_repo!r}",
            ))
        elif not L.same_repo(req_repo, proj_repo):
            findings.append(_finding(
                "PROJECT_REPO_MISMATCH", "projectId",
                f"projectId {proj_id!r} points to repo {proj_repo!r}, not target {req_repo!r}",
                f"Switch projectId to the project registered for {req_repo!r}",
            ))

    req_tenant = _clean_str(req.get("tenant"))
    proj_tenant = _clean_str(proj.get("tenant"))
    if req_tenant:
        if not proj_tenant or proj_tenant.lower() != req_tenant.lower():
            findings.append(_finding(
                "PROJECT_TENANT_MISMATCH", "projectId",
                f"projectId {proj_id!r} tenant {proj_tenant or 'unset'!r} does not match target tenant {req_tenant!r}",
                f"Use a projectId scoped to tenant {req_tenant!r}; never launch across tenant boundaries",
            ))

    return findings, proj


def _check_worktree(req: dict, env_row: dict | None, proj_row: dict | None, wt: dict | None) -> list[dict]:
    findings: list[dict] = []
    iso = _clean_str(req.get("isolation"))
    if iso not in VALID_ISOLATIONS:
        findings.append(_finding(
            "ISOLATION_INVALID", "worktree",
            f"isolation {iso!r} must be 'worktree' or 'shared'",
            "Set isolation to 'worktree' (preferred for isolated edits) or 'shared'",
        ))
        return findings

    for scope_name, row in (("environment", env_row), ("project", proj_row)):
        if isinstance(row, dict) and isinstance(row.get("supportedIsolations"), list):
            if iso not in row["supportedIsolations"]:
                findings.append(_finding(
                    "ISOLATION_UNSUPPORTED", "worktree",
                    f"{scope_name} does not support isolation={iso!r} (supports {row['supportedIsolations']})",
                    f"Use a supported isolation mode ({', '.join(map(str, row['supportedIsolations']))}) or target a host that supports {iso!r}",
                ))
                return findings

    if iso != "worktree":
        return findings

    is_git = None
    if isinstance(wt, dict) and "isGitRepo" in wt:
        _need(isinstance(wt["isGitRepo"], bool), "worktree.isGitRepo must be a boolean")
        is_git = wt["isGitRepo"]
    elif isinstance(proj_row, dict) and "isGitRepo" in proj_row:
        _need(isinstance(proj_row["isGitRepo"], bool), "project.isGitRepo must be a boolean")
        is_git = proj_row["isGitRepo"]
    if is_git is False:
        findings.append(_finding(
            "WORKTREE_NOT_GIT", "worktree",
            "worktree isolation requested on a path that is not a git repository (e.g. workspace root)",
            "Target a git repository projectId instead of a workspace root, or use shared isolation",
        ))
        return findings

    if wt is None:
        return findings
    _need(isinstance(wt, dict), "worktree snapshot must be a JSON object")

    base_ref = _clean_str(req.get("baseRef")) or _clean_str(wt.get("baseRef"))
    valid_refs = wt.get("validBaseRefs")
    if wt.get("baseValid") is False:
        findings.append(_finding(
            "WORKTREE_BASE_INVALID", "worktree",
            f"worktree base ref {base_ref or '?'!r} is missing or unresolvable",
            "Fetch origin/main and pass an existing baseRef (e.g. origin/main)",
        ))
    elif base_ref and isinstance(valid_refs, list) and base_ref not in valid_refs:
        suggestion = valid_refs[0] if valid_refs else "origin/main"
        findings.append(_finding(
            "WORKTREE_BASE_INVALID", "worktree",
            f"requested baseRef {base_ref!r} is not in validBaseRefs",
            f"Fetch refs or set baseRef to an existing base such as {suggestion!r}",
        ))

    if wt.get("baseClean") is False or wt.get("baseDirty") is True:
        findings.append(_finding(
            "WORKTREE_DIRTY_BASE", "worktree",
            "worktree base checkout has uncommitted changes",
            "Base the worktree from clean origin/main (startFromOrigin=true) or clean the base checkout",
        ))

    req_branch = _clean_str(req.get("branch"))
    active_branches = wt.get("activeBranches") or []
    _need(isinstance(active_branches, list), "worktree.activeBranches must be a list")
    if req_branch and req_branch in active_branches:
        findings.append(_finding(
            "WORKTREE_BRANCH_CONFLICT", "worktree",
            f"branch {req_branch!r} is already checked out in an active worktree",
            f"Choose a unique branch name instead of {req_branch!r} or resume the existing worktree",
        ))

    req_wt_path = _clean_str(req.get("worktreePath"))
    active_wts = wt.get("activeWorktrees") or []
    _need(isinstance(active_wts, list), "worktree.activeWorktrees must be a list")
    if req_wt_path and req_wt_path in active_wts:
        findings.append(_finding(
            "WORKTREE_PATH_CONFLICT", "worktree",
            "requested worktreePath is already active",
            "Let T3 allocate a fresh isolated worktree path or reuse the existing thread",
        ))

    if wt.get("conflict") is True and not any(
        f["code"] in ("WORKTREE_BRANCH_CONFLICT", "WORKTREE_PATH_CONFLICT") for f in findings
    ):
        findings.append(_finding(
            "WORKTREE_CONFLICT", "worktree",
            "worktree snapshot reports an active worktree conflict",
            "Resolve or prune the conflicting worktree (`git worktree list`) before launching",
        ))

    return findings


def _check_catalog(req: dict, catalog: list, env_id: str | None) -> list[dict]:
    findings: list[dict] = []
    prov_id = _clean_str(req.get("providerInstanceId"))
    model = _clean_str(req.get("model"))
    policy = str(req.get("policy") or "governed").strip().lower()
    _need(policy in ("governed", "open"), "request.policy must be 'governed' or 'open'")

    if not prov_id or prov_id.lower() in PLACEHOLDER_IDS:
        findings.append(_finding(
            "PROVIDER_MISSING", "catalog",
            "launch request is missing a valid providerInstanceId",
            "Query orchestrator_capabilities and pass an active providerInstanceId",
        ))
    if not model or model.lower() in (PLACEHOLDER_IDS | R.PLACEHOLDER_MODELS):
        findings.append(_finding(
            "MODEL_MISSING", "catalog",
            "launch request is missing an explicit pinned model",
            "Pin an exact model name from orchestrator_capabilities (never 'inherit' or blank)",
        ))
    if findings:
        return findings

    scoped = [c for c in catalog if isinstance(c, dict) and c.get("providerInstanceId") == prov_id
              and (env_id is None or c.get("environmentId") in (None, env_id))]
    if not scoped:
        avail = [c["providerInstanceId"] for c in catalog if isinstance(c, dict)
                 and isinstance(c.get("providerInstanceId"), str)
                 and (env_id is None or c.get("environmentId") in (None, env_id))][:4]
        hint = f"available on host: {', '.join(avail)}" if avail else "refresh orchestrator_capabilities"
        findings.append(_finding(
            "PROVIDER_ABSENT", "catalog",
            f"providerInstanceId {prov_id!r} is not in the current host catalog",
            f"Choose a registered providerInstanceId ({hint})",
        ))
        return findings

    entry = scoped[0]
    status = str(entry.get("status") or "").strip().lower()
    available = entry.get("available")
    if available is not None:
        _need(isinstance(available, bool), "catalog[].available must be a boolean")
    if available is False or status in PROVIDER_BAD_STATUSES or (status and status not in PROVIDER_READY_STATUSES):
        findings.append(_finding(
            "PROVIDER_UNAVAILABLE", "catalog",
            f"providerInstanceId {prov_id!r} is unavailable ({status or 'available=false'})",
            f"Wait for {prov_id!r} or select another ready providerInstanceId in host catalog",
        ))
        return findings

    models = entry.get("models")
    _need(isinstance(models, list) and all(isinstance(m, str) for m in models),
          "catalog[].models must be a list of model strings")
    if model not in models:
        sample = ", ".join(models[:4]) if models else "none"
        findings.append(_finding(
            "MODEL_NOT_IN_CATALOG", "catalog",
            f"model {model!r} is not offered by {prov_id!r} on the current host catalog",
            f"Use an exact model from {prov_id!r} catalog ({sample})",
        ))

    verdict, why = R.model_verdict(model, governed=(policy == "governed"))
    if verdict == "deny":
        findings.append(_finding(
            "MODEL_DENIED", "catalog",
            f"model policy rejected launch: {why}",
            f"Replace {model!r} with an allowed governed model ({R.model_floors_text()} or newer)",
        ))
    elif verdict == "unknown" and policy == "governed":
        findings.append(_finding(
            "MODEL_UNKNOWN", "catalog",
            f"governed model policy cannot verify {model!r}: {why}",
            f"Pin an explicit governed model version ({R.model_floors_text()} or newer)",
        ))

    return findings


def _resolve_room_snapshot(room_raw, host: str | None):
    if room_raw is None:
        return None
    if isinstance(room_raw, dict):
        # Single reading if it carries verdict/schema/slots, otherwise a host -> reading map
        if any(k in room_raw for k in ("verdict", "schema", "slots")):
            return room_raw
        if host and host in room_raw:
            return room_raw[host]
        return None
    return room_raw


def _check_room(req: dict, env_row: dict | None, room_raw) -> tuple[list[dict], str | None]:
    findings: list[dict] = []
    host = None
    if isinstance(env_row, dict) and isinstance(env_row.get("host"), str) and env_row["host"].strip():
        host = env_row["host"].strip()
    elif isinstance(req.get("host"), str) and req["host"].strip():
        host = req["host"].strip()
    elif isinstance(req.get("environmentId"), str) and req["environmentId"].strip():
        host = req["environmentId"].strip()

    if req.get("allowFallback") is True:
        findings.append(_finding(
            "FALLBACK_FORBIDDEN", "policy",
            "allowFallback=true is forbidden for unattended launches",
            "Set allowFallback=false so quota/model fallback cannot silently change plans",
        ))
    if req.get("allowPrompts") is True:
        findings.append(_finding(
            "PROMPTS_FORBIDDEN", "policy",
            "allowPrompts=true is forbidden for unattended launches",
            "Set allowPrompts=false so the launched worker cannot hang waiting for input",
        ))

    workload = _clean_str(req.get("workload"))
    est_disk = req.get("estimatedDiskGiB")
    env_label = " ".join(str(x or "") for x in (
        host,
        env_row.get("name") if isinstance(env_row, dict) else "",
        env_row.get("label") if isinstance(env_row, dict) else "",
    )).lower()
    is_laptop_target = host == "laptop" or re.search(r"\b(laptop|omarchy|air)\b", env_label) is not None
    if is_laptop_target and (
        (workload and workload.lower() in HEAVY_ETL_WORKLOADS)
        or (isinstance(est_disk, (int, float)) and not isinstance(est_disk, bool) and est_disk >= LAPTOP_HEAVY_DISK_GIB)
    ):
        findings.append(_finding(
            "LAPTOP_HEAVY_ETL", "policy",
            "heavy ETL/bulk-data workload should not be placed on the interactive laptop",
            f"Route to {WORKER} (bulk/x64 overflow) or Mac Mini (when >= 30 GiB free)",
        ))
    elif is_laptop_target and req.get("launchKind") != "owner" and not _clean_str(req.get("laptopReason")):
        findings.append(_finding(
            "LAPTOP_DESK", "policy", f"the laptop is {OWNER}'s desk: no delegated, background or scheduled work",
            f"Route to the Mini or {WORKER} (machine-reach skill), or set laptopReason for a Laptop-only need",
        ))

    snap = _resolve_room_snapshot(room_raw, host)
    if not host:
        findings.append(_finding(
            "ROOM_UNKNOWN", "room",
            "cannot check siso-room capacity without a target host",
            "Provide a valid environmentId/host and its `siso-room agents --json` reading",
        ))
        return findings, host

    cap, why = R.agent_capacity(snap, host)
    if cap == "go":
        return findings, host

    if snap is None:
        code = "ROOM_MISSING"
        fix = f"Run `siso-room agents --json` on {host} and supply the snapshot before launching"
    elif isinstance(snap, dict) and snap.get("host") not in (None, host):
        code = "ROOM_WRONG_HOST"
        fix = f"Pass the `siso-room agents --json` reading from {host}, not {snap.get('host')!r}"
    elif cap == "wait":
        if isinstance(snap, dict) and R.verdict(snap) == "go" and isinstance(snap.get("slots"), int) and snap["slots"] < 1:
            code = "ROOM_NO_SLOTS"
        else:
            code = "ROOM_WAIT"
        fix = f"Wait behind `siso-room agents --admit` on {host} or place on another host with free agent slots"
    elif isinstance(snap, dict) and R.verdict(snap) == "go" and ("slots" not in snap or snap.get("schema", R.AGENT_CAPACITY) != R.AGENT_CAPACITY):
        code = "ROOM_NOT_AGENT_CAPACITY"
        fix = f"Pass `siso-room agents --json` (schema {R.AGENT_CAPACITY}), not build capacity (`siso-room status`)"
    else:
        code = "ROOM_UNKNOWN"
        fix = f"Obtain an affirmative `siso-room agents --json` reading for {host} (verdict=available, slots>=1)"

    findings.append(_finding(code, "room", why, fix))
    return findings, host


def evaluate(data: dict, mode: str = "enforce", now: datetime | None = None) -> dict:
    """Pure, deterministic preflight evaluation. Returns verdict object (never writes)."""
    _need(isinstance(data, dict), "payload must be a JSON object")
    _need(mode in ("shadow", "enforce"), "mode must be 'shadow' or 'enforce'")
    req = data.get("request")
    _need(isinstance(req, dict), "payload.request must be a JSON object")

    envs = data.get("environments")
    _need(isinstance(envs, list), "payload.environments must be a list")
    projects = data.get("projects")
    _need(isinstance(projects, list), "payload.projects must be a list")
    catalog = data.get("catalog")
    _need(isinstance(catalog, list), "payload.catalog must be a list")

    ts_now = now
    if ts_now is None:
        ts_now = _parse_iso(data["now"], "payload.now") if data.get("now") is not None else datetime.now(timezone.utc)

    f_env, env_row = _check_environment(req, envs, ts_now)
    env_id = _clean_str(req.get("environmentId"))
    f_proj, proj_row = _check_project(req, projects, env_id)
    f_wt = _check_worktree(req, env_row, proj_row, data.get("worktree"))
    f_cat = _check_catalog(req, catalog, env_id)
    f_room, host = _check_room(req, env_row, data.get("room"))

    findings = f_env + f_proj + f_wt + f_cat + f_room
    findings.sort(key=lambda f: (f["field"], f["code"], f["msg"]))
    codes = sorted({f["code"] for f in findings})
    would_block = bool(findings)

    if not would_block:
        verdict, ok, exit_code = "PASS", True, 0
    elif mode == "shadow":
        verdict, ok, exit_code = "SHADOW_BLOCK", True, 0
    else:
        verdict, ok, exit_code = "BLOCK", False, 1

    return {
        "schema": SCHEMA,
        "mode": mode,
        "ok": ok,
        "would_block": would_block,
        "verdict": verdict,
        "exit_code": exit_code,
        "codes": codes,
        "findings": findings,
        "checks": {
            "environment": "fail" if f_env else "ok",
            "project": "fail" if f_proj else "ok",
            "worktree": "fail" if f_wt else "ok",
            "catalog": "fail" if f_cat else "ok",
            "room": "fail" if f_room else "ok",
        },
        "summary": {
            "environmentId": _clean_str(req.get("environmentId"), allow_empty=True),
            "projectId": _clean_str(req.get("projectId"), allow_empty=True),
            "isolation": _clean_str(req.get("isolation"), allow_empty=True),
            "providerInstanceId": _clean_str(req.get("providerInstanceId"), allow_empty=True),
            "model": _clean_str(req.get("model"), allow_empty=True),
            "host": host,
        },
        "at": ts_now.isoformat(timespec="seconds"),
    }


def append_audit_log(log_path: str, result: dict) -> None:
    """Append one privacy-safe JSONL verdict line (ids/codes/checks only, zero free-text payloads)."""
    rec = {
        "schema": result["schema"],
        "at": result["at"],
        "mode": result["mode"],
        "verdict": result["verdict"],
        "would_block": result["would_block"],
        "exit_code": result["exit_code"],
        "codes": result["codes"],
        "checks": result["checks"],
        "summary": result["summary"],
    }
    p = Path(log_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, sort_keys=True, separators=(",", ":")) + "\n")


def render_human(res: dict) -> str:
    s = res["summary"]
    if not res["would_block"]:
        return (
            f"PREFLIGHT PASS env={s['environmentId']} project={s['projectId']} "
            f"isolation={s['isolation']} provider={s['providerInstanceId']} model={s['model']} host={s['host']}"
        )
    tag = "PREFLIGHT SHADOW-BLOCK (exit 0)" if res["mode"] == "shadow" else "PREFLIGHT BLOCK"
    lines = [f"{tag} ({len(res['findings'])} finding(s)): {' '.join(res['codes'])}"]
    for f in res["findings"]:
        lines.append(f"  {f['code']} [{f['field']}]: {f['msg']}")
        lines.append(f"    fix: {f['fix']}")
    return "\n".join(lines)


def replay_launches(cases: list[dict], mode: str = "enforce", now: datetime | None = None) -> dict:
    """Replay a labeled corpus of launch payloads ({id, expected_outcome: 'fail'|'ok', preventable?: bool, payload})."""
    total = len(cases)
    failed_total = prevented = false_blocks = healthy_total = 0
    by_code: dict[str, int] = {}
    for c in cases:
        res = evaluate(c["payload"], mode=mode, now=now)
        is_fail = c.get("expected_outcome") == "fail"
        if is_fail:
            failed_total += 1
            if res["would_block"]:
                prevented += 1
                for code in res["codes"]:
                    by_code[code] = by_code.get(code, 0) + 1
        else:
            healthy_total += 1
            if res["would_block"]:
                false_blocks += 1
    return {
        "total": total,
        "failed_launches": failed_total,
        "prevented_failures": prevented,
        "healthy_launches": healthy_total,
        "false_blocks": false_blocks,
        "false_block_rate": round(false_blocks / healthy_total, 4) if healthy_total else 0.0,
        "by_code": dict(sorted(by_code.items())),
    }


def main(argv: list[str] | None = None, stdin=None, stdout=None, stderr=None) -> int:
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr

    ap = argparse.ArgumentParser(prog="siso-launch-preflight", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode_grp = ap.add_mutually_exclusive_group()
    mode_grp.add_argument("--shadow", action="store_true", help="evaluate and log verdict, always exit 0 on valid input")
    mode_grp.add_argument("--enforce", action="store_true", help="fail closed (exit 1 on BLOCK with actionable fix)")
    ap.add_argument("--input", "-i", metavar="FILE", help="launch preflight JSON file (default: stdin)")
    ap.add_argument("--repo", metavar="PATH", help="optional local git checkout to inspect for worktree validity")
    ap.add_argument("--audit-log", metavar="FILE", help="append privacy-safe JSONL verdict to this file")
    ap.add_argument("--now", metavar="ISO", help="override current UTC ISO-8601 timestamp (deterministic tests)")
    ap.add_argument("--json", action="store_true", help="emit machine-readable JSON verdict")

    try:
        a = ap.parse_args(argv)
    except SystemExit as e:
        return 2 if e.code else 0

    mode = "shadow" if a.shadow else "enforce"
    try:
        if a.input and a.input != "-":
            with open(a.input, encoding="utf-8") as f:
                raw = f.read(INPUT_LIMIT + 1)
        else:
            if stdin is None or (hasattr(stdin, "isatty") and stdin.isatty()):
                raise PreflightError("stdin_required: pipe launch preflight JSON or pass --input FILE")
            raw = stdin.read(INPUT_LIMIT + 1)
        data = parse_input_text(raw)
        if a.repo and data.get("worktree") is None:
            req = data.get("request") if isinstance(data.get("request"), dict) else {}
            data = dict(data)
            data["worktree"] = inspect_local_worktree(
                a.repo,
                base_ref=req.get("baseRef") if isinstance(req.get("baseRef"), str) else None,
                branch=req.get("branch") if isinstance(req.get("branch"), str) else None,
                worktree_path=req.get("worktreePath") if isinstance(req.get("worktreePath"), str) else None,
            )
        ts_now = _parse_iso(a.now, "--now") if a.now else None
        res = evaluate(data, mode=mode, now=ts_now)
        if a.audit_log:
            append_audit_log(a.audit_log, res)
    except (PreflightError, R.RouteError, OSError) as e:
        err_msg = str(e) or type(e).__name__
        if a.json:
            print(json.dumps({"schema": SCHEMA, "verdict": "INVALID", "error": err_msg}, sort_keys=True), file=stdout)
        else:
            print(f"PREFLIGHT INVALID: {err_msg}", file=stderr)
        return 2

    if a.json:
        print(json.dumps(res, sort_keys=True), file=stdout)
    else:
        print(render_human(res), file=stdout)
    return res["exit_code"]


# --- siso-route preflight: a launch request from flags, the checks above, and two live checks --------------
# Live check A (provider can serve the model) is control_plane.provider_probe. Live check B is ISOLATION_RULES.
# Both WARN when they cannot verify and BLOCK only on affirmative evidence.

ROUTE_SCHEMA = "siso.route-preflight/1"
VIA_CHOICES = ("delegate_task", "t3_thread_launch")
WORKTREE_ALTERNATIVE = ('t3_thread_launch with environmentId {env} and workspaceStrategy {{"type": "worktree", '
                        '"baseRef": "origin/main", "startFromOrigin": true}}, or delegate_task with isolation omitted')
# (via, isolation, scope) -> the working alternative. scope is "local", "remote" or "*". A combination with no row
# is supported. Add a row when a T3 peer rejects a combination.
ISOLATION_RULES = {
    ("delegate_task", "worktree", "remote"): WORKTREE_ALTERNATIVE,
}
ALT_LIMIT = 4
PROVIDER_CODES = frozenset({"PROVIDER_ABSENT", "PROVIDER_UNAVAILABLE", "PROVIDER_CONSTRAINED",
                            "PROVIDER_CANNOT_SERVE_MODEL", "MODEL_NOT_IN_CATALOG"})
ENV_ID = re.compile(r"^[0-9A-Fa-f][0-9A-Fa-f-]{7,63}$")


def fleet_path() -> str:
    return os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "factory", "fleet.json")


def load_roster(path: str | None = None) -> list[dict]:
    try:
        with open(path or fleet_path(), encoding="utf-8") as f:
            machines = json.load(f).get("machines")
    except (OSError, ValueError, AttributeError):
        return []
    return [m for m in machines if isinstance(m, dict)] if isinstance(machines, list) else []


def local_env_id(roster: list[dict], userdata: str | None = None) -> tuple[str | None, str | None]:
    """(environment id of this machine, where it came from): T3's own id, else the roster's local entry."""
    try:
        with open(os.path.join(userdata or PP.userdata_dir(), "environment-id"), encoding="utf-8") as f:
            own = f.read(200).strip()
        if ENV_ID.match(own):
            return own, "T3 environment-id"
    except OSError:
        pass
    local = [m for m in roster if m.get("ssh") is None and not m.get("via") and isinstance(m.get("env"), str)]
    return (local[0]["env"], "fleet.json local machine") if len(local) == 1 else (None, None)


def resolve_env(arg: str, roster: list[dict]) -> tuple[str, str | None]:
    """--env value (a roster name or an environmentId) -> (environmentId, roster name or None)."""
    raw = _clean_str(arg)
    _need(bool(raw), "--env needs an environmentId or a roster name")
    for m in roster:
        if isinstance(m.get("name"), str) and m["name"].lower() == raw.lower() and isinstance(m.get("env"), str):
            return m["env"], m["name"]
        if m.get("env") == raw:
            return raw, m.get("name")
    names = ", ".join(m["name"] for m in roster if isinstance(m.get("name"), str)) or "none"
    _need(bool(ENV_ID.match(raw)), f"--env {raw!r} is neither a roster name ({names}) nor an environmentId")
    return raw, None


def isolation_finding(via: str, isolation: str, scope: str, env_label: str,
                      env_id: str | None = None) -> tuple[str, dict] | None:
    """('block'|'warn', finding) when the rule table rejects (or cannot decide) via + isolation on this scope."""
    scopes = ("local", "remote") if scope == "unknown" else (scope,)
    hits = {s: ISOLATION_RULES.get((via, isolation, s)) or ISOLATION_RULES.get((via, isolation, "*")) for s in scopes}
    if not any(hits.values()):
        return None
    alt = next(v for v in hits.values() if v).format(env=env_id or env_label)
    if scope == "unknown":
        return "warn", _finding("ISOLATION_UNVERIFIED", "isolation",
                                f"cannot tell whether {env_label} is this machine; {via} rejects isolation "
                                f"{isolation!r} on a remote environment", f"If {env_label} is remote use {alt}")
    return "block", _finding("ISOLATION_UNSUPPORTED", "isolation",
                             f"{via} with isolation {isolation!r} is not supported on {scope} environment {env_label} "
                             f"(the peer answers: This linked environment does not yet support isolation "
                             f"\"{isolation}\" on {via})", f"Use {alt}")


def capabilities_providers(caps) -> dict:
    _need(isinstance(caps, dict) and isinstance(caps.get("providers"), list),
          "--capabilities must be saved orchestrator_capabilities JSON with a providers list")
    out = {}
    for p in caps["providers"]:
        if isinstance(p, dict) and isinstance(p.get("providerInstanceId"), str):
            models = p.get("models") if isinstance(p.get("models"), list) else []
            ids = [m.get("id") if isinstance(m, dict) else m for m in models]
            out[p["providerInstanceId"]] = {
                "models": [m for m in ids if isinstance(m, str)],
                "omitted": p.get("omittedModels") if isinstance(p.get("omittedModels"), int) else 0,
                "constraints": [PP._short(c) for c in (p.get("constraints") or []) if isinstance(c, str) and c.strip()],
                "canRunChildTask": p.get("canRunChildTask"),
            }
    return out


def constraint_finding(pid: str, entry: dict) -> dict | None:
    if entry["constraints"]:
        why = "; ".join(entry["constraints"])
    elif entry["canRunChildTask"] is False:
        why = "canRunChildTask is false"
    else:
        return None
    return _finding("PROVIDER_CONSTRAINED", "provider", f"{pid} cannot take a launch now: {why}", "")


def _alternatives(req: dict, caps_map: dict | None, scope: str, probe_fn, local_candidates) -> list[dict]:
    pid, model = req["providerInstanceId"], req["model"]
    if caps_map is not None:
        cands = [k for k, v in caps_map.items() if k != pid and model in v["models"] and not constraint_finding(k, v)]
    elif scope == "local":
        cands = [k for k in local_candidates(pid) if k != pid]
    else:
        cands = []
    out = []
    for c in cands:
        if probe_fn is None or scope != "local":
            out.append({"provider": c, "verdict": "unprobed", "reason": "listed in the catalog, not probed"})
        else:
            r = probe_fn(c, model)
            if r.get("verdict") == "ok":
                out.append({"provider": c, "verdict": "ok", "reason": r.get("reason", "")})
        if len(out) >= ALT_LIMIT:
            break
    return out


def evaluate_route(req: dict, *, scope: str, env_label: str, caps=None, probe_fn=None, local_candidates=None) -> dict:
    """Pure evaluation of one launch request. probe_fn(provider, model) -> provider_probe result, or None (no probe)."""
    pid, model = req["providerInstanceId"], req["model"]
    caps_map = capabilities_providers(caps) if caps is not None else None
    findings, warnings = [], []

    findings += _check_worktree(req, None, None, None)
    iso = isolation_finding(req["via"], req["isolation"], scope, env_label, req["environmentId"])
    if iso:
        (findings if iso[0] == "block" else warnings).append(iso[1])

    # Catalog + governed model policy. Without --capabilities only the policy half can run.
    entry = caps_map.get(pid) if caps_map is not None else None
    catalog = ([{"providerInstanceId": k, "status": "ready", "models": v["models"]} for k, v in caps_map.items()]
               if caps_map is not None else [{"providerInstanceId": pid, "status": "ready", "models": [model]}])
    for f in _check_catalog(req, catalog, None):
        if f["code"] == "MODEL_NOT_IN_CATALOG" and entry and entry["omitted"]:
            warnings.append(_finding("MODEL_UNLISTED", "catalog",
                                     f"{model} is not in {pid}'s short catalog ({entry['omitted']} model(s) omitted)",
                                     f"Run orchestrator_capabilities with search={model!r} to confirm"))
        else:
            findings.append(f)
    if entry:
        cf = constraint_finding(pid, entry)
        if cf:
            findings.append(cf)

    probe = None
    if probe_fn is None:
        warnings.append(_finding("PROVIDER_UNVERIFIED", "provider", f"{pid} + {model} readiness not probed (--no-probe)",
                                 "Drop --no-probe to check the provider's gateway before launching"))
    else:
        probe = probe_fn(pid, model)
        if probe["verdict"] == "block":
            findings.append(_finding("PROVIDER_CANNOT_SERVE_MODEL", "provider",
                                     f"{pid} cannot serve {model} now: {probe['reason']}", ""))
        elif probe["verdict"] != "ok":
            warnings.append(_finding("PROVIDER_UNVERIFIED", "provider", f"{pid} + {model}: {probe['reason']}",
                                     f"Owner step: {probe.get('owner_step') or 'verify the provider by hand'}"))

    alternatives = []
    if any(f["code"] in PROVIDER_CODES for f in findings):
        alternatives = _alternatives(req, caps_map, scope, probe_fn, local_candidates or (lambda _p: []))
        if alternatives:
            names = ", ".join(a["provider"] for a in alternatives)
            alt_fix = (f"Launch with providerInstanceId {alternatives[0]['provider']} instead (lists {model} and "
                       f"{'passes the probe' if alternatives[0]['verdict'] == 'ok' else 'has no constraint'}; "
                       f"candidates: {names})")
        else:
            alt_fix = (f"No other provider instance on {env_label} lists {model} and passes the probe; pick "
                       f"another model or fix {pid}")
        for f in findings:
            if f["code"] in PROVIDER_CODES:
                f["fix"] = alt_fix if not f["fix"] else f"{f['fix']}; or: {alt_fix}"

    findings.sort(key=lambda f: (f["field"], f["code"], f["msg"]))
    codes = sorted({f["code"] for f in findings})
    block = bool(findings)
    field_fail = {f["field"] for f in findings}
    field_warn = {f["field"] for f in warnings}

    def state(field, ran=True):
        return "fail" if field in field_fail else "warn" if field in field_warn else "ok" if ran else "skipped"

    return {
        "schema": ROUTE_SCHEMA,
        "verdict": "BLOCK" if block else "PASS",
        "ok": not block,
        "exit_code": 1 if block else 0,
        "codes": codes,
        "findings": findings,
        "warnings": warnings,
        "alternatives": alternatives,
        "probe": probe,
        "checks": {
            "isolation": state("isolation") if state("worktree") == "ok" else state("worktree"),
            "catalog": state("catalog") if caps_map is not None else ("fail" if "catalog" in field_fail else "policy-only"),
            "provider": state("provider", probe_fn is not None or caps_map is not None),
            "environment": scope,
            "project": "skipped",
            "room": "skipped",
        },
        "summary": {"environmentId": req["environmentId"], "env": env_label, "scope": scope,
                    "providerInstanceId": pid, "model": model, "isolation": req["isolation"], "via": req["via"]},
    }


def render_route(res: dict) -> str:
    s = res["summary"]
    head = (f"env={s['env']} ({s['scope']}) provider={s['providerInstanceId']} model={s['model']} "
            f"isolation={s['isolation']} via={s['via']}")
    lines = []
    if res["ok"]:
        extra = f" with {len(res['warnings'])} warning(s)" if res["warnings"] else ""
        lines.append(f"PREFLIGHT PASS{extra} {head}")
        if res["probe"] and res["probe"].get("verdict") == "ok":
            lines.append(f"  provider ok: {res['probe']['reason']}")
    else:
        lines.append(f"PREFLIGHT BLOCK {head}: {' '.join(res['codes'])}")
    for f in res["findings"]:
        lines.append(f"  {f['code']} [{f['field']}]: {f['msg']}")
        lines.append(f"    fix: {f['fix']}")
    for w in res["warnings"]:
        lines.append(f"  WARN {w['code']} [{w['field']}]: {w['msg']}")
        lines.append(f"    {w['fix']}")
    if res["alternatives"]:
        lines.append("  alternatives: " + "; ".join(f"{a['provider']} ({a['reason']})" for a in res["alternatives"]))
    return "\n".join(lines)


def route_arguments(sub) -> None:
    p = sub.add_parser("preflight", help="check one launch before a coordinator starts it")
    p.add_argument("--env", required=True, help=f"environmentId or roster name (laptop, mini, {WORKER})")
    p.add_argument("--provider", required=True, metavar="PROVIDER_INSTANCE_ID")
    p.add_argument("--model", required=True)
    p.add_argument("--isolation", choices=sorted(VALID_ISOLATIONS), default="shared")
    p.add_argument("--via", choices=VIA_CHOICES, default="delegate_task")
    p.add_argument("--capabilities", metavar="FILE", help="saved orchestrator_capabilities JSON for that environment")
    p.add_argument("--no-probe", action="store_true", help="skip the live provider probe (WARN instead)")
    p.add_argument("--json", action="store_true")


def route_main(a, stdout=None, roster=None, userdata=None, fetch=None, runs=None) -> int:
    """siso-route preflight. Raises PreflightError (exit 2) on bad input."""
    stdout = sys.stdout if stdout is None else stdout
    roster = load_roster() if roster is None else roster
    env_id, name = resolve_env(a.env, roster)
    local, _src = local_env_id(roster, userdata)
    scope = "unknown" if local is None else "local" if env_id == local else "remote"
    label = f"{name} ({env_id})" if name else env_id
    req = {"environmentId": env_id, "providerInstanceId": _clean_str(a.provider), "model": _clean_str(a.model),
           "isolation": a.isolation, "via": a.via, "policy": "governed"}
    caps = None
    if a.capabilities:
        with open(a.capabilities, encoding="utf-8") as f:
            caps = parse_input_text(f.read(INPUT_LIMIT + 1))
    probe_fn = None
    if not a.no_probe:
        if scope == "local":
            def probe_fn(pid, model):
                return PP.probe(pid, model, env_id=env_id, userdata=userdata, fetch=fetch, runs=runs)
        else:
            def probe_fn(pid, model):
                return PP.remote_unverified(pid, model, name or env_id)
    res = evaluate_route(req, scope=scope, env_label=name or env_id, caps=caps, probe_fn=probe_fn,
                         local_candidates=lambda pid: PP.local_candidates(pid, userdata))
    res["summary"]["env"] = label
    print(json.dumps(res, sort_keys=True) if a.json else render_route(res), file=stdout)
    return res["exit_code"]


if __name__ == "__main__":
    sys.exit(main())
