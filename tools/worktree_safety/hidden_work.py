"""Work that `git status` does not show, and that removing the worktree would destroy.

A checkout can look clean and pushed while it still holds the only copy of something: a git-ignored `.env` or
database, an edit hidden by `assume-unchanged` or `skip-worktree`, a git-ignored repository, a submodule, a paused
rebase or merge, or a commit no branch holds. `keep_reason` names the first one it finds. Anything it cannot check
counts as work, so the caller keeps the checkout.

Same cases and reason names as Disk OS (sisodias/siso agents/harness/disk-os/disk_os/hidden_work.py), plus
`unreferenced-commit` and `unborn-head`. The list follows T3 Code's apps/server/src/storageCleanup.ts
(MIT, Copyright (c) 2026 T3 Tools Inc.).
"""
from __future__ import annotations

import os
import subprocess
import time

_TIMEOUT_S = 15.0
_WALK_BUDGET_S = 10.0
_PAUSED = (
    "rebase-merge",
    "rebase-apply",
    "sequencer",
    "MERGE_HEAD",
    "MERGE_AUTOSTASH",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "BISECT_LOG",
    "index.lock",
)
# Installed or built, so a fresh checkout makes them again. Their test fixtures often hold *.pem and .env files.
REBUILT = frozenset({"node_modules", ".next", ".turbo", "target", "__pycache__", ".venv"})
_SECRET_SUFFIXES = (".sqlite", ".sqlite3", ".db", ".duckdb", ".pem", ".key", ".p12", ".jks", ".kdbx", ".tfstate")
_SECRET_NAMES = frozenset({".env", ".envrc", ".dev.vars", ".npmrc", ".netrc"})


class _Unreadable(Exception):
    pass


def _is_secret(relpath: str) -> bool:
    low = os.path.basename(relpath.rstrip("/")).lower()
    if low.endswith((".example", ".sample", ".template", ".schema")):
        return False
    if low in _SECRET_NAMES or low.startswith((".env.", ".dev.vars.")):
        return True
    return low.endswith(_SECRET_SUFFIXES)


def _git(path: str, *args: str, stdin: bytes | None = None, ok: bool = False) -> bytes:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")
    try:
        r = subprocess.run(["git", "-C", path, *args], input=stdin, capture_output=True, env=env, timeout=_TIMEOUT_S,
                           check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise _Unreadable(args[0]) from exc
    if r.returncode != 0 and not ok:
        raise _Unreadable(args[0])
    return r.stdout


def _paused_operation(path: str) -> str | None:
    git_dir = os.fsdecode(_git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n"))
    return next((name for name in _PAUSED if os.path.lexists(os.path.join(git_dir, name))), None)


def _head_problem(path: str) -> str | None:
    """HEAD on a deleted branch, or on a commit that no branch or remote-tracking ref holds."""
    if not _git(path, "rev-parse", "--verify", "-q", "HEAD", ok=True).strip():
        return "unborn-head"
    if _git(path, "rev-list", "--max-count=1", "HEAD", "--not", "--branches", "--remotes").strip():
        return "unreferenced-commit"
    return None


def _index_problem(path: str) -> str | None:
    """A submodule with files in it, or an edit that an index flag hides from `git status`."""
    flagged: list[tuple[bytes, bytes]] = []
    for row in _git(path, "ls-files", "-s", "-v", "-z").split(b"\0"):
        if not row:
            continue
        meta, _, rel = row.partition(b"\t")
        tag, mode, oid, _stage = meta.split(b" ")
        full = os.path.join(os.fsencode(path), rel)
        if mode == b"160000":
            if os.path.isdir(full) and os.listdir(full):
                return "submodule"
        elif (tag == b"S" or tag.islower()) and os.path.lexists(full):
            # A sparse checkout flags every file it leaves out. Those are not on disk, so they hold nothing.
            if mode == b"120000" or os.path.islink(full) or b"\n" in rel or not os.path.isfile(full):
                return "hidden-edit"
            flagged.append((oid, rel))
    if flagged:
        names = b"".join(rel + b"\n" for _, rel in flagged)
        if _git(path, "hash-object", "--stdin-paths", stdin=names).split() != [oid for oid, _ in flagged]:
            return "hidden-edit"
    return None


def _ignored_problem(path: str) -> str | None:
    """A git-ignored secret, database or repository. Git lists a wholly ignored folder as one entry, so walk those."""
    deadline = time.monotonic() + _WALK_BUDGET_S

    def unreadable(exc: OSError) -> None:
        raise _Unreadable("walk") from exc

    listing = _git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
    for raw in listing.split(b"\0"):
        rel = os.fsdecode(raw)
        if not rel:
            continue
        if not rel.endswith("/"):
            if _is_secret(rel):
                return "ignored-secret-or-database"
            continue
        if REBUILT.intersection(rel.split("/")):
            continue
        for _cur, dirs, files in os.walk(os.path.join(path, rel), onerror=unreadable):
            if time.monotonic() > deadline:
                raise _Unreadable("walk")
            if ".git" in dirs or ".git" in files or ({"objects", "refs"} <= set(dirs) and "HEAD" in files):
                return "nested-repository"
            if any(_is_secret(name) for name in files):
                return "ignored-secret-or-database"
            dirs[:] = [d for d in dirs if d not in REBUILT]
    return None


def hidden_work(path: str) -> str | None:
    """Why removing this checkout could lose work that `git status` does not report, or None."""
    try:
        paused = _paused_operation(path)
        if paused:
            return f"paused-git-operation:{paused}"
        return _head_problem(path) or _index_problem(path) or _ignored_problem(path)
    except (_Unreadable, OSError, ValueError) as exc:
        return f"unverifiable:{exc}"
