#!/usr/bin/env python3
"""Tests for bin/siso-wt-cow."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import platform
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN_PATH = Path(__file__).resolve().parents[1] / "siso-wt-cow"


def _load_module():
    loader = importlib.machinery.SourceFileLoader("siso_wt_cow", str(BIN_PATH))
    spec = importlib.util.spec_from_loader("siso_wt_cow", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


MOD = _load_module()


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "SISO Test"], check=True)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "v": 1}\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md", "package-lock.json"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)


class TestSisoWtCow(unittest.TestCase):
    def test_cow_worktree_isolates_mutations_and_preserves_symlinks(self) -> None:
        with tempfile.TemporaryDirectory(prefix="siso-wt-cow-test-") as td:
            root = Path(td)
            repo = root / "repo"
            dst = root / "wt-1"
            repo.mkdir()
            _init_repo(repo)

            # Create fake node_modules with a relative .bin symlink and an .env file
            nm = repo / "node_modules"
            (nm / "pkg" / "bin").mkdir(parents=True)
            (nm / ".bin").mkdir(parents=True)
            (nm / "pkg" / "data.txt").write_text("original-payload", encoding="utf-8")
            (nm / "pkg" / "bin" / "cli.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
            os.symlink("../pkg/bin/cli.sh", nm / ".bin" / "cli")
            (repo / ".env.local").write_text("DEMO=1\n", encoding="utf-8")

            res = MOD.create_cow_worktree(repo, dst, branch="feat/cow-test")
            self.assertFalse(res["dry_run"])
            self.assertEqual(res["lockfile_drift"], [])
            self.assertEqual(res["symlinked"], [".env.local"])
            self.assertEqual(len(res["cloned"]), 1)
            self.assertEqual(res["cloned"][0]["path"], "node_modules")
            if platform.system() == "Darwin":
                self.assertIn(res["cloned"][0]["method"], ("clonefile(2)", "cp -cR"))

            # Symlink preserved inside cloned node_modules
            cloned_bin = dst / "node_modules" / ".bin" / "cli"
            self.assertTrue(cloned_bin.is_symlink())
            self.assertEqual(os.readlink(cloned_bin), "../pkg/bin/cli.sh")
            self.assertTrue(cloned_bin.exists())

            # CoW isolation: mutating cloned file leaves source untouched
            cloned_data = dst / "node_modules" / "pkg" / "data.txt"
            cloned_data.write_text("mutated-in-worktree", encoding="utf-8")
            self.assertEqual((nm / "pkg" / "data.txt").read_text(encoding="utf-8"), "original-payload")

            # .env.local symlink points to source
            self.assertTrue((dst / ".env.local").is_symlink())
            self.assertEqual((dst / ".env.local").resolve(), (repo / ".env.local").resolve())

            # Clean worktree removal
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(dst)], check=True)

    def test_detects_lockfile_drift_between_refs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="siso-wt-cow-drift-") as td:
            root = Path(td)
            repo = root / "repo"
            dst = root / "wt-old"
            repo.mkdir()
            _init_repo(repo)
            first_sha = subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
            ).strip()

            (repo / "package-lock.json").write_text('{"lockfileVersion": 3, "v": 2}\n', encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-am", "bump lockfile"], check=True)
            (repo / "node_modules").mkdir()
            (repo / "node_modules" / "marker").write_text("v2", encoding="utf-8")

            res = MOD.create_cow_worktree(repo, dst, ref=first_sha)
            self.assertEqual(len(res["lockfile_drift"]), 1)
            self.assertEqual(res["lockfile_drift"][0]["file"], "package-lock.json")
            subprocess.run(["git", "-C", str(repo), "worktree", "remove", "--force", str(dst)], check=True)

    def test_cli_dry_run_json_makes_no_disk_changes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="siso-wt-cow-dry-") as td:
            root = Path(td)
            repo = root / "repo"
            dst = root / "wt-dry"
            repo.mkdir()
            _init_repo(repo)
            (repo / "node_modules").mkdir()

            proc = subprocess.run(
                ["python3", str(BIN_PATH), str(repo), str(dst), "--dry-run", "--json"],
                check=True,
                capture_output=True,
                text=True,
            )
            data = json.loads(proc.stdout)
            self.assertTrue(data["dry_run"])
            self.assertEqual(data["cow_paths"], ["node_modules"])
            self.assertFalse(dst.exists())


class TestSisoWtCowPathOnly(unittest.TestCase):
    def test_path_only_clones_one_tree_and_refuses_existing_or_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "root" / "node_modules"
            (src / "pkg").mkdir(parents=True)
            (src / "pkg" / "index.js").write_text("module.exports = 1\n", encoding="utf-8")
            dst = Path(tmp) / "wt" / "node_modules"
            run = lambda *a: subprocess.run([str(BIN_PATH), "--path-only", "--json", *a], capture_output=True, text=True)
            p = run(str(src), str(dst))
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual((dst / "pkg" / "index.js").read_text(encoding="utf-8"), "module.exports = 1\n")
            self.assertFalse((dst / "node_modules").exists())
            if platform.system() == "Darwin":
                self.assertEqual(json.loads(p.stdout)["method"], "clonefile(2)")
            self.assertEqual(run(str(src), str(dst)).returncode, 1)
            self.assertEqual(run(str(Path(tmp) / "missing"), str(Path(tmp) / "x")).returncode, 1)
            self.assertFalse((Path(tmp) / "x").exists())


if __name__ == "__main__":
    unittest.main()
