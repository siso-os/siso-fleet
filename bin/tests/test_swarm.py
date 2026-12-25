#!/usr/bin/env python3
"""Unit tests for bin/swarm v2: model aliases, shard parsing, worktree creation + disk floor + safe gc."""
import importlib.machinery
import importlib.util
import os
import subprocess
import time
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parent.parent / "swarm"
loader = importlib.machinery.SourceFileLoader("siso_swarm", str(BIN))
spec = importlib.util.spec_from_loader("siso_swarm", loader)
sw = importlib.util.module_from_spec(spec)
loader.exec_module(sw)


class SwarmTests(unittest.TestCase):
    def test_model_aliases(self):
        self.assertEqual(sw.resolve_model("haiku"), "claude-haiku-5-5")
        self.assertEqual(sw.resolve_model("sonnet"), "claude-sonnet-5-5")
        self.assertEqual(sw.resolve_model("opus"), "claude-opus-5-5")
        self.assertEqual(sw.resolve_model("claude-haiku-5-5"), "claude-haiku-5-5")

    def test_read_shards_skips_blanks_and_comments(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "shards.txt"
            f.write_text("# comment\napps/box/api\n\n  apps/box/sites  \n")
            self.assertEqual(sw.read_shards(str(f)), ["apps/box/api", "apps/box/sites"])

    def test_disk_floor_refuses_impossible_requirement(self):
        with self.assertRaises(RuntimeError):
            sw.check_disk_floor(Path("/"), 999999.0)

    def test_worktree_create_and_safe_gc_protects_dirty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "demo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
            (repo / "a.txt").write_text("hello\n")
            (repo / "node_modules").mkdir()
            (repo / "node_modules" / "pkg.js").write_text("module.exports = 1;\n")
            subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

            orig_wt = sw.WORKTREES_ROOT
            orig_mf = sw.ARCHIVE_MANIFEST
            sw.WORKTREES_ROOT = root / "wt"
            sw.ARCHIVE_MANIFEST = root / "MANIFEST.md"
            try:
                lane_clean = sw.create_swarm_worktree("demo", repo, "swarm-20261206-1")
                lane_dirty = sw.create_swarm_worktree("demo", repo, "swarm-20261206-2")
                self.assertTrue((lane_clean / "a.txt").is_file())
                self.assertTrue((lane_clean / "node_modules" / "pkg.js").is_file())

                # Dirty one lane
                (lane_dirty / "a.txt").write_text("modified\n")
                self.assertTrue(sw.is_lane_clean_and_safe(lane_clean)[0])
                self.assertFalse(sw.is_lane_clean_and_safe(lane_dirty)[0])

                # Apply gc to lanes older than its one-hour floor: removes clean lane, keeps dirty lane, writes MANIFEST
                old = time.time() - 2 * 3600
                for lane in (lane_clean, lane_dirty):
                    for p in (lane, lane / ".git"):
                        os.utime(p, (old, old))
                with mock.patch.dict(os.environ, {"SISO_T3_STATE_DB": str(root / "no-t3.sqlite")}):
                    rc = sw.main(["gc", "--apply", "--repo", "demo"])
                self.assertEqual(rc, 0)
                self.assertFalse(lane_clean.exists())
                self.assertTrue(lane_dirty.exists())
                self.assertIn("swarm-20261206-1", sw.ARCHIVE_MANIFEST.read_text())
            finally:
                sw.WORKTREES_ROOT = orig_wt
                sw.ARCHIVE_MANIFEST = orig_mf


if __name__ == "__main__":
    unittest.main()
