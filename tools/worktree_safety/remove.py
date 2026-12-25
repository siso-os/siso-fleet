"""Remove a linked worktree's folder, or leave it as it was.

Adapted from T3 Code's apps/server/src/vcs/worktreeContentsWorker.ts (MIT, Copyright (c) 2026 T3 Tools Inc.).
Deleting in place cannot be undone when it stops part way, so every entry first moves into a folder beside the
worktree (same filesystem, so each move is a rename) and each emptied directory is removed. A file that cannot move
stops that, and everything moves back. `.git` moves last, so a killed move still leaves a worktree. Only once the
folder is gone does git drop its record of the worktree. Folders that a fresh install makes again (node_modules) move
in one rename, so a big install costs one call, not one per file.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile

from .hidden_work import REBUILT


class RemoveError(Exception):
    pass


def _move_tree(src: str, dst: str) -> None:
    mode = os.lstat(src).st_mode
    created = not os.path.isdir(dst)
    if created:
        os.mkdir(dst)
    with os.scandir(src) as it:
        entries = sorted(it, key=lambda e: e.name == ".git")
    for e in entries:
        target = os.path.join(dst, e.name)
        if e.is_dir(follow_symlinks=False) and e.name not in REBUILT:
            _move_tree(e.path, target)
        else:
            os.rename(e.path, target)
    if created:
        os.chmod(dst, stat.S_IMODE(mode))
    os.rmdir(src)


def remove_worktree(worktree: str | os.PathLike, git_dir: str | os.PathLike | None = None) -> None:
    """Move the worktree's contents aside, delete them, then let git forget the worktree. Raises RemoveError and leaves
    the folder as it was when anything cannot move."""
    wt = os.path.realpath(worktree)
    common = git_dir or subprocess.run(["git", "-C", wt, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                       capture_output=True, text=True, check=True).stdout.strip()
    listing = subprocess.run(["git", "--git-dir", str(common), "worktree", "list", "--porcelain"],
                             capture_output=True, text=True, check=True).stdout
    block = next((b for b in listing.split("\n\n") if b.splitlines() and b.splitlines()[0] == f"worktree {wt}"), "")
    if any(line.startswith("locked") for line in block.splitlines()):
        raise RemoveError(f"worktree is locked: {wt}")
    aside = tempfile.mkdtemp(prefix=os.path.basename(wt) + ".removing-", dir=os.path.dirname(wt))
    try:
        _move_tree(wt, aside)
    except OSError as cause:
        try:
            _move_tree(aside, wt)
        except OSError as restore:
            raise RemoveError(f"could not put back the files moved to {aside}: {restore}") from cause
        raise RemoveError(f"left {wt} as it was: {cause}") from cause
    try:
        shutil.rmtree(aside)
    except OSError as exc:
        raise RemoveError(f"moved {wt} aside to {aside} but could not delete it: {exc}") from exc
    # The folder is gone, so this only drops git's record of it.
    r = subprocess.run(["git", "--git-dir", str(common), "worktree", "remove", wt], capture_output=True, text=True)
    if r.returncode != 0:
        raise RemoveError(f"removed {wt} but git kept its record: {r.stderr.strip()}")
