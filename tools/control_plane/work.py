"""Explicit intake and checked closure on the existing SISO issue file.

Reads default to one committed snapshot. Mutations require an explicit, shared
writer path. Files on different hosts are *not* a distributed lock.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile

FILE = ".beads/issues.jsonl"
ROOT = Path(__file__).resolve().parents[2]
TOKEN = r"[a-zA-Z0-9][\w.-]{0,110}"
KEY = r"[a-f0-9]{20}"
SLUG = r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+"


def git(root, *args):
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=10)
    if proc.returncode:
        raise ValueError("unavailable git metadata or committed issue file")
    return proc.stdout.decode().strip()


def rows(text):
    result = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
            raise ValueError("invalid issue row")
        if row["id"] in result:
            raise ValueError("duplicate issue id")
        result[row["id"]] = row
    return result


def snapshot(root=ROOT, local=None):
    # Pin both reads to the same revision even if a fetch races the sampler.
    rev = git(root, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    committed = rows(git(root, "show", f"{rev}:{FILE}"))
    info = {"revision": rev, "ids_sha256": digest(sorted(committed)), "local_delta": None}
    if local and local.is_file():
        try:
            here = rows(local.read_text(encoding="utf-8"))
            info["local_delta"] = {"only_local": sorted(here.keys() - committed.keys()),
                                   "only_committed": sorted(committed.keys() - here.keys()),
                                   "different": sorted(k for k in committed.keys() & here.keys()
                                                       if committed[k] != here[k])}
            try:
                other = local.parent.parent
                info["local_head"] = git(other, "rev-parse", "HEAD")
                info["uncommitted"] = bool(git(other, "status", "--porcelain", "--", FILE))
            except (ValueError, OSError):
                info["uncommitted"] = None
        except (OSError, ValueError):
            info["local_error"] = "unreadable or invalid working copy"
    return committed, info


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def valid(pattern, field):
    return isinstance(field, str) and re.fullmatch(pattern, field, flags=re.ASCII) is not None


def contract(row):
    return digest({k: row.get(k) for k in ("id", "owner", "acceptance", "repo", "check",
                                             "intentKeys", "sourceId", "blockedBy")})


def proven(row):
    receipt = row.get("receipt")
    return (row.get("status") == "closed" and isinstance(receipt, dict)
            and valid(r"[0-9a-f]{40}", row.get("closedIn"))
            and receipt.get("sha") == row["closedIn"] and receipt.get("work_id") == row["id"]
            and valid(KEY, row.get("runKey")) and row["runKey"] == receipt.get("runKey")
            and receipt.get("repo") == row.get("repo") and valid(SLUG, row.get("repo"))
            and receipt.get("check") == row.get("check") and bool(row.get("check"))
            and receipt.get("contract") == contract(row)
            and valid(r"[0-9a-f]{40}", receipt.get("tree"))
            and valid(r"[0-9a-f]{64}", receipt.get("output_sha256")) and receipt.get("exit") == 0)


def blocked(row, items):
    missing = [k for k in ("acceptance", "check")
               if not isinstance(row.get(k), str) or not row[k].strip()]
    if not valid(TOKEN, row.get("owner")):
        missing.append("owner")
    if not valid(SLUG, row.get("repo")):
        missing.append("repo")
    keys = row.get("intentKeys", [])
    if not isinstance(keys, list) or not all(valid(KEY, k) for k in keys) or (
            not keys and not valid(TOKEN, row.get("sourceId"))):
        missing.append("source")
    deps = row.get("blockedBy", [])
    if not isinstance(deps, list) or any(not valid(TOKEN, dep) for dep in deps):
        missing.append("invalid dependencies")
    else:
        missing.extend("waiting:" + dep for dep in deps if not proven(items.get(dep, {})))
    return missing


def audit(items):
    ready, held, unmanaged, legacy = [], [], [], []
    for k, row in items.items():
        if row.get("status") == "closed":
            if not proven(row):
                legacy.append(k)
            continue
        reasons = blocked(row, items)
        if row.get("status") == "open" and not reasons:
            ready.append(k)
        if reasons:
            held.append(k)
            if row.get("status") == "in_progress" and row.get("priority") in ("P0", "P1"):
                unmanaged.append(k)
    active = [r for r in items.values() if r.get("status") in ("open", "in_progress")]
    return dict(total=len(items), active=len(active), ready=sorted(ready), incomplete=sorted(held),
                active_owners=sum(bool(r.get("owner") and r.get("acceptance")) for r in active),
                active_checks=sum(bool(r.get("check") or r.get("verifierCmd")) for r in active),
                p0=[r["id"] for r in active if r.get("priority") == "P0"],
                active_without_contract=sorted(unmanaged), unverified_closed=sorted(legacy))


@contextmanager
def editing(path):
    """Lock the directory across durable replacement. A lock on the old inode is insufficient."""
    path = path.resolve(strict=True)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        raw = path.read_text(encoding="utf-8")
        items = rows(raw)
        before = digest(items)
        yield items
        if digest(items) == before:
            return
        original = {json.loads(line)["id"]: line for line in raw.splitlines() if line.strip()}
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False) as tmp:
            name = Path(tmp.name)
            try:
                for k, row in items.items():
                    line = original.get(k)
                    if line is None or json.loads(line) != row:
                        line = json.dumps(row, ensure_ascii=False, separators=(",", ":"))
                    tmp.write(line + "\n")
                tmp.flush()
                os.fsync(tmp.fileno())
                if path.read_text(encoding="utf-8") != raw:
                    raise ValueError("concurrent external edit, reconcile before retry")
                os.replace(name, path)
                os.fsync(fd)
            finally:
                name.unlink(missing_ok=True)
    finally:
        os.close(fd)


def intake(items, spec):
    fields = {"id", "title", "priority", "repo", "owner", "check", "acceptance",
              "sourceId", "intentKeys", "blockedBy"}
    if (not isinstance(spec, dict) or set(spec) - fields or not valid(TOKEN, spec.get("id"))
            or not isinstance(spec.get("title"), str) or not spec["title"].strip()
            or spec.get("priority") not in ("P0", "P1", "P2", "P3")
            or ("sourceId" in spec and not valid(TOKEN, spec["sourceId"]))):
        raise ValueError("invalid work specification")
    if any(not s.startswith("waiting:") for s in blocked(spec, items)) or spec["id"] in spec.get("blockedBy", []):
        raise ValueError("require owner, repo, acceptance, check, valid source and dependencies")
    for row in items.values():
        if row["id"] == spec["id"] or (spec.get("sourceId") and spec["sourceId"] == row.get("sourceId")):
            if {k: row[k] for k in fields if k in row} != spec:
                raise ValueError("id or promotion already exists, reconcile the original")
            return row
    items[spec["id"]] = dict(spec, status="open")
    return items[spec["id"]]


def link(items, job, key):
    row = items[job]
    if row.get("status") != "open" or not valid(KEY, key):
        raise ValueError("only link actionable inputs to open work before dispatch")
    keys = row.setdefault("intentKeys", [])
    if key not in keys:
        keys.append(key)
    return row


def claim(items, job, owner, run):
    row = items[job]
    reasons = blocked(row, items)
    if row["status"] != "open" or owner != row.get("owner") or reasons or not valid(KEY, run):
        raise ValueError("unavailable, wrong owner or blocked: " + ", ".join(reasons))
    row.update(status="in_progress", runKey=run)
    return row


def verify(root, row, sha, check, pr=None):
    """Run only the separately supplied, reviewed argv. Never evaluate ledger text as shell."""
    if (not valid(r"[0-9a-f]{40}", sha) or check != row["check"] or not shlex.split(check)
            or (pr is not None and (type(pr) is not int or pr <= 0))):
        raise ValueError("expected full SHA, reviewed check and optional numeric PR")
    remote = git(root, "remote", "get-url", "origin").removesuffix(".git")
    if remote not in ("https://github.com/" + row["repo"], "git@github.com:" + row["repo"],
                       "ssh://git@github.com/" + row["repo"]):
        raise ValueError("repository mismatch")

    def clean():
        # One call answers both: "# branch.oid <HEAD>", other "# " headers, then a line per changed or untracked path.
        state = git(root, "status", "--porcelain=v2", "--branch").splitlines()
        if state[0] != "# branch.oid " + sha or any(not line.startswith("# ") for line in state):
            raise ValueError("need a clean verifier checkout at the specified revision")
    clean()
    tree = git(root, "rev-parse", "HEAD^{tree}")
    with tempfile.TemporaryFile() as log:
        proc = subprocess.run(shlex.split(check), cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                              stderr=subprocess.STDOUT, timeout=300)
        if proc.returncode != 0:
            raise ValueError(f"check failed, exit {proc.returncode}")
        log.seek(0)
        hashed = hashlib.file_digest(log, "sha256").hexdigest()
    clean()
    return dict(work_id=row["id"], repo=row["repo"], sha=sha, tree=tree, pr=pr, runKey=row["runKey"],
                check=check, contract=contract(row), exit=0, output_sha256=hashed)


def close(path, job, run, root, sha, check, pr=None):
    item = rows(path.read_text(encoding="utf-8"))[job]
    if item.get("status") != "in_progress" or not valid(KEY, run) or item.get("runKey") != run:
        raise ValueError("this run does not own an active claim")
    receipt = verify(root, item, sha, check, pr)
    with editing(path) as items:
        row = items[job]
        if row != item or blocked(row, items):
            raise ValueError("claim or acceptance contract changed during verification")
        for peer in items.values():
            other = peer.get("receipt")
            if (isinstance(other, dict) and other.get("repo") == row["repo"]
                    and (other.get("sha") == sha or (pr and other.get("pr") == pr))
                    and other.get("runKey") != run):
                raise ValueError("outcome already attributed to another run")
        row.update(status="closed", closedIn=sha, receipt=receipt,
                   closedAt=datetime.now(timezone.utc).isoformat())
        return row


def arguments(sub):
    cmd = sub.add_parser("work", help="triage, claim or independently check an explicit work item")
    cmd.add_argument("--ledger", type=Path, help="one writer's issue JSONL, required for changes")
    verbs = cmd.add_subparsers(dest="verb", required=True)
    verbs.add_parser("audit")
    verbs.add_parser("trace").add_argument("key", help="issue id, opaque input key or unique promotion id")
    verbs.add_parser("add").add_argument("spec", type=Path)
    attach = verbs.add_parser("link")
    attach.add_argument("id")
    attach.add_argument("key")
    for name in ("claim", "close"):
        p = verbs.add_parser(name)
        p.add_argument("id")
        p.add_argument("--run", required=True, help="opaque 20 hex run key")
        if name == "claim":
            p.add_argument("--owner", required=True)
        else:
            p.add_argument("--root", type=Path, required=True)
            p.add_argument("--sha", required=True)
            p.add_argument("--pr", type=int)
            p.add_argument("--check", required=True, help="reviewed argv, no shell")


def run(a):
    path = a.ledger
    if a.verb in ("audit", "trace"):
        if path:
            items, info = rows(path.read_text(encoding="utf-8")), {"scope": "writer"}
        else:
            items, info = snapshot(local=Path.home() / "Projects/siso-os" / FILE)
        if a.verb == "audit":
            return {**info, **audit(items)}
        matches = [row for row in items.values() if a.key in (row["id"], row.get("sourceId"))
                   or a.key in row.get("intentKeys", [])]
        if not matches:
            raise ValueError("unknown work reference")
        return {**info, "items": matches}
    if not path:
        raise ValueError("specify --ledger explicitly on the one writer")
    if a.verb == "close":
        return close(path, a.id, a.run, a.root, a.sha, a.check, a.pr)
    with editing(path) as items:
        if a.verb == "add":
            return intake(items, json.loads(a.spec.read_text(encoding="utf-8")))
        if a.verb == "link":
            return link(items, a.id, a.key)
        return claim(items, a.id, a.owner, a.run)
