"""Which open T3 threads still work in a folder, so nobody deletes another agent's checkout from under it.

A thread counts while it is neither archived, deleted nor settled. The thread running this command
(T3CODE_THREAD_ID) does not count: it is the one asking. Paths are compared after resolving links, so a thread that
reached the folder through a symlink still holds it. T3's database is read in place, read-only.
Adapted from T3 Code's ThreadSettlementService.ts (MIT, Copyright (c) 2026 T3 Tools Inc.).
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.parse
from pathlib import Path


class Unreadable(Exception):
    """T3's state exists but could not be read, so nobody can say the folder is free."""


def state_db() -> Path:
    if os.environ.get("SISO_T3_STATE_DB"):
        return Path(os.environ["SISO_T3_STATE_DB"])
    home = os.environ.get("T3CODE_HOME") or os.path.expanduser("~/.t3")
    data = Path(home) / "userdata"
    try:
        names = os.listdir(data)
    except (FileNotFoundError, NotADirectoryError):
        names = []
    except OSError as exc:
        raise Unreadable(f"cannot read T3 state {data}: {exc}") from exc
    # statev<N>.sqlite, the newest: the schema read below. A T3 from before it (state.sqlite) has no such threads.
    return data / max((n for n in names if re.fullmatch(r"statev\d+\.sqlite", n)), default="no-state.sqlite", key=lambda n: (len(n), n))


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def open_threads() -> list[tuple[str, str]]:
    """(thread id, real folder) for every open, unsettled thread but the caller's. No T3 on this machine: []."""
    db = state_db()
    if not db.exists():
        return []
    me = {os.environ.get("T3CODE_THREAD_ID", ""), urllib.parse.unquote(os.environ.get("T3CODE_THREAD_ID", ""))} - {""}
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            roots = dict(con.execute("select project_id, workspace_root from projection_projects where deleted_at is null"))
            rows = con.execute("select thread_id, project_id, payload_json from orchestration_v2_projection_threads "
                               "where archived_at is null and deleted_at is null").fetchall()
        finally:
            con.close()
        out = []
        for thread_id, project_id, payload in rows:
            p = json.loads(payload)
            if thread_id in me or p.get("settledAt") or p.get("archivedAt") or p.get("deletedAt"):
                continue
            folder = p.get("worktreePath") or roots.get(project_id)
            if folder:
                out.append((thread_id, os.path.realpath(os.path.expanduser(folder))))
        return out
    except (sqlite3.Error, ValueError, TypeError, AttributeError, OSError) as exc:
        raise Unreadable(f"cannot read T3 state {db}: {exc}") from exc


def threads_using(folder: str | os.PathLike, threads: list[tuple[str, str]] | None = None) -> list[str]:
    """Ids of open threads working in this folder or below it. A thread in a parent folder (a workspace root) does not
    hold every checkout under it."""
    real = os.path.realpath(folder)
    return [tid for tid, path in (open_threads() if threads is None else threads) if _within(path, real)]
