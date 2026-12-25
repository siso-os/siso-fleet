"""Deleting a worktree never loses work: swarm gc keeps what `git status` does not show.

The hidden-work cases and reason names match Disk OS (sisodias/siso agents/harness/disk-os/tests/test_hidden_work.py), so
the two agree on what "safe to delete" means.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import sqlite3
import subprocess
import tempfile
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


sw = _load("siso_swarm_safety", ROOT / "bin" / "swarm")


def git(cwd: Path, *args: str, ok: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({f"GIT_{r}_{k}": "t@t" for r in ("AUTHOR", "COMMITTER") for k in ("NAME", "EMAIL")})
    r = subprocess.run(["git", "-c", "protocol.file.allow=always", "-c", "maintenance.auto=false", "-C", str(cwd), *args],
                       check=ok, capture_output=True, text=True, env=env)
    return r.stdout


def write(path: Path, text: str = "only copy\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def nested_repo(at: Path) -> None:
    at.mkdir(parents=True)
    git(at, "init", "-q")
    write(at / "f")
    git(at, "add", "f")
    git(at, "commit", "-qm", "only here")


def hide_edit(wt: Path, flag: str) -> None:
    git(wt, "update-index", flag, "a.txt")
    write(wt / "a.txt")


def pause_rebase(wt: Path) -> None:
    git(wt, "rebase", "-q", "--exec", "false", "HEAD~1", ok=False)


def detached_commit(wt: Path) -> None:
    git(wt, "checkout", "-q", "--detach")
    git(wt, "commit", "-q", "--allow-empty", "-m", "only on this detached HEAD")


# Same names and reasons as Disk OS, plus a detached commit that no branch holds.
KEPT: dict[str, tuple[str, Callable[[Path], object]]] = {
    "env": ("ignored-secret-or-database", lambda wt: write(wt / ".env")),
    "deep-env": ("ignored-secret-or-database", lambda wt: write(wt / "a/b/c/d/e/f/.env")),
    "database": ("ignored-secret-or-database", lambda wt: write(wt / "local.sqlite")),
    "database-in-ignored-folder": ("ignored-secret-or-database", lambda wt: write(wt / "private/x/local.db")),
    "assume-unchanged": ("hidden-edit", lambda wt: hide_edit(wt, "--assume-unchanged")),
    "skip-worktree": ("hidden-edit", lambda wt: hide_edit(wt, "--skip-worktree")),
    "nested-repo": ("nested-repository", lambda wt: nested_repo(wt / "private/nested")),
    "bare-repo": ("nested-repository", lambda wt: git(wt, "init", "-q", "--bare", "private/store")),
    "paused-rebase": ("paused-git-operation:rebase-merge", pause_rebase),
    "submodule": ("submodule", lambda wt: git(wt, "submodule", "update", "-q", "--init")),
    "detached-commit": ("unreferenced-commit", detached_commit),
}
REMOVED: dict[str, Callable[[Path], object]] = {
    "clean": lambda wt: None,
    "rebuilt-folders": lambda wt: (write(wt / "node_modules/pkg/test/key.pem"), write(wt / "private/notes.txt")),
    "env-template": lambda wt: write(wt / ".env.example"),
    "flag-without-edit": lambda wt: git(wt, "update-index", "--assume-unchanged", "a.txt"),
}


def age(path: Path, hours: float = 2.0) -> None:
    old = time.time() - hours * 3600
    for p in (path, path / ".git"):
        os.utime(p, (old, old), follow_symlinks=False)


def snapshot(root: Path) -> dict[str, str]:
    out = {}
    for cur, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if os.access(os.path.join(cur, d), os.R_OK | os.X_OK)]
        for f in files:
            p = Path(cur) / f
            out[str(p.relative_to(root))] = p.read_text(errors="replace") if p.is_file() and not p.is_symlink() else "link"
    return out


def t3_db(path: Path, threads: list[dict]) -> None:
    with sqlite3.connect(path) as c:
        c.execute("create table orchestration_v2_projection_threads (thread_id text primary key, project_id text, "
                  "archived_at text, deleted_at text, payload_json text not null)")
        c.execute("create table projection_projects (project_id text primary key, workspace_root text not null, deleted_at text)")
        for t in threads:
            c.execute("insert into orchestration_v2_projection_threads values (?,?,?,?,?)",
                      (t["id"], "p1", t.get("archivedAt"), None, json.dumps(t)))


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="test_wt_safety_")
        self.addCleanup(tmp.cleanup)
        self.root = root = Path(os.path.realpath(tmp.name))
        self.db = root / "t3.sqlite"
        env = mock.patch.dict(os.environ, {"SISO_T3_STATE_DB": str(self.db), "T3CODE_THREAD_ID": "caller-thread"})
        env.start()
        self.addCleanup(env.stop)
        git(root, "init", "-q", "--bare", "sub.git")
        git(root, "init", "-q", "--bare", "origin.git")
        nested_repo(root / "sub")
        git(root / "sub", "push", "-q", str(root / "sub.git"), "HEAD:refs/heads/main")
        git(root / "sub.git", "symbolic-ref", "HEAD", "refs/heads/main")
        git(root, "clone", "-q", "origin.git", "repo")
        self.repo = root / "repo"
        git(self.repo, "checkout", "-q", "-b", "main")
        write(self.repo / "a.txt", "one\n")
        write(self.repo / "b/b.txt", "b\n")
        write(self.repo / ".gitignore", ".env*\n*.sqlite\nprivate/\nnode_modules/\n")
        git(self.repo, "submodule", "--quiet", "add", str(root / "sub.git"), "sub")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "one")
        write(self.repo / "a.txt", "two\n")
        git(self.repo, "commit", "-qam", "two")
        git(self.repo, "push", "-q", "origin", "HEAD:refs/heads/main")
        git(self.repo, "fetch", "-q")
        self.lanes = root / "worktrees"

    def lane(self, name: str, fill: Callable[[Path], object] = lambda _: None, branch: bool = True) -> Path:
        wt = self.lanes / "demo" / name
        git(self.repo, "worktree", "add", "-q", *(["-b", name] if branch else ["--detach"]), str(wt), "origin/main")
        fill(wt)
        return wt


class AllOrNothing(Fixture):
    def test_a_removal_that_fails_part_way_leaves_the_folder_as_it_was(self) -> None:
        wt = self.lane("stuck")
        write(wt / "zz-stuck/inner/file.txt")
        before = snapshot(wt)
        (wt / "zz-stuck").chmod(0o000)
        self.addCleanup(lambda: (wt / "zz-stuck").exists() and (wt / "zz-stuck").chmod(0o755))
        with self.assertRaises(sw.worktree_safety.RemoveError):
            sw.worktree_safety.remove_worktree(wt)
        (wt / "zz-stuck").chmod(0o755)
        self.assertEqual(snapshot(wt), before)
        self.assertIn(str(wt), git(self.repo, "worktree", "list"))
        self.assertEqual(list(self.root.glob("**/*.removing-*")), [])


class SwarmGc(Fixture):
    def setUp(self) -> None:
        super().setUp()
        patches = [mock.patch.object(sw, "WORKTREES_ROOT", self.lanes),
                   mock.patch.object(sw, "ARCHIVE_MANIFEST", self.root / "MANIFEST.md")]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def gc(self) -> str:
        with mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(sw.main(["gc", "--apply", "--repo", "demo"]), 0)
        return out.getvalue()

    def test_gc_keeps_hidden_work_and_detached_commits(self) -> None:
        kept = {}
        for name, (reason, fill) in KEPT.items():
            kept[name] = wt = self.lane(f"swarm-{name}", fill, branch=False)
            age(wt)
        removed = {}
        for name, fill in REMOVED.items():
            removed[name] = wt = self.lane(f"swarm-{name}", fill, branch=False)
            age(wt)
        log = self.gc()
        self.assertEqual([n for n, wt in kept.items() if not wt.exists()], [], log)
        for name, (reason, _) in KEPT.items():
            self.assertIn(f"swarm-{name} ({reason})", log)
        self.assertEqual([n for n, wt in removed.items() if wt.exists()], [], log)

    def test_gc_keeps_a_lane_an_open_t3_thread_uses(self) -> None:
        wt = self.lane("swarm-shared", branch=False)
        age(wt)
        alias = self.root / "alias"
        alias.symlink_to(wt)
        t3_db(self.db, [{"id": "other-thread", "worktreePath": str(alias), "settledAt": None}])
        self.assertIn("(open T3 thread: other-thread)", self.gc())
        self.assertTrue(wt.is_dir())

        # The caller's own thread, and a settled or archived one, do not hold the folder.
        self.db.unlink()
        t3_db(self.db, [{"id": "caller-thread", "worktreePath": str(wt), "settledAt": None},
                        {"id": "done", "worktreePath": str(wt), "settledAt": "2026-12-01T00:00:00Z"},
                        {"id": "gone", "worktreePath": str(wt), "settledAt": None, "archivedAt": "2026-12-01T00:00:00Z"}])
        log = self.gc()
        self.assertFalse(wt.exists(), log)

    def test_gc_keeps_a_lane_when_t3_state_cannot_be_read(self) -> None:
        wt = self.lane("swarm-unreadable", branch=False)
        age(wt)
        self.db.write_bytes(b"not a database")
        self.assertIn("cannot read T3", self.gc())
        self.assertTrue(wt.is_dir())

    def test_gc_never_removes_a_lane_younger_than_an_hour(self) -> None:
        wt = self.lane("swarm-fresh", branch=False)
        log = self.gc()
        self.assertTrue(wt.exists(), log)
        self.assertIn("(young)", log)


if __name__ == "__main__":
    unittest.main()
