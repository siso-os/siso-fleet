#!/usr/bin/env python3
"""bin/uihub: which SISO checkout it uses, and the small copy it keeps without one. Made-up HOME, no network."""
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "bin/uihub"
HUB_PY = ROOT / "kit/skills/siso-ui/scripts/hub.py"
PLACES = ["SISO_Workspace/_data/worktrees/siso/live/packages/ui",
          "SISO_Workspace/_data/worktrees/siso/main/packages/ui",
          "Projects/siso/packages/ui"]


class Launcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.env = {"PATH": os.environ["PATH"], "HOME": str(self.home),
                    "SISO_UI_REPO": f"file://{self.tmp / 'origin'}",
                    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}

    def hub(self, folder, says):
        (folder / "bin").mkdir(parents=True, exist_ok=True)
        (folder / "bin/uihub").write_text(f"import sys\nprint({says!r}, *sys.argv[1:])\n")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.tmp / "origin"), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                       env=self.env, check=True, capture_output=True)

    def publish(self, says):
        origin = self.tmp / "origin"
        first = not origin.exists()
        self.hub(origin / "packages/ui", says)
        for name in ("catalogue/picks.json", "catalogue/curated/cover.png", "app/big.js"):
            (origin / "packages/ui" / name).parent.mkdir(parents=True, exist_ok=True)
            (origin / "packages/ui" / name).write_text("{}")
        if first:
            self.git("init", "-q", "-b", "main")
            self.git("config", "uploadpack.allowFilter", "true")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", says)

    def run_it(self):
        done = subprocess.run(["sh", str(LAUNCHER), "find", "date picker"], env=self.env, cwd=self.tmp,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_checkouts_are_tried_in_order_and_the_override_wins(self):
        for place in reversed(PLACES):
            self.hub(self.home / place, place)
            self.assertEqual(self.run_it(), f"{place} find date picker")
        self.hub(self.tmp / "mine", "override")
        self.env["SISO_UI_HUB"] = str(self.tmp / "mine")
        self.assertEqual(self.run_it(), "override find date picker")
        self.assertFalse((self.home / ".cache").exists())

    def test_without_a_checkout_it_keeps_a_small_copy_refreshed_daily(self):
        self.publish("first")
        self.assertEqual(self.run_it(), "first find date picker")
        copy = self.home / ".cache/siso-ui/hub/packages/ui"
        self.assertTrue((copy / "catalogue/picks.json").is_file())
        self.assertFalse((copy / "catalogue/curated/cover.png").exists())
        self.assertFalse((copy / "app").exists())
        self.publish("second")
        self.assertEqual(self.run_it(), "first find date picker")  # asked for today already
        stamp = self.home / ".cache/siso-ui/hub.checked"
        yesterday = time.time() - 30 * 3600
        os.utime(stamp, (yesterday, yesterday))
        self.assertEqual(self.run_it(), "second find date picker")
        os.utime(stamp, (yesterday, yesterday))
        (self.tmp / "origin").rename(self.tmp / "gone")  # offline: the old copy still answers
        self.assertEqual(self.run_it(), "second find date picker")

    def test_launcher_looks_in_the_places_in_order(self):
        self.assertEqual(sorted(PLACES, key=LAUNCHER.read_text().index), PLACES)

    @unittest.skipUnless(HUB_PY.exists(), "private repo file absent in public export")
    def test_hub_py_looks_in_the_same_places_in_the_same_order(self):
        text = HUB_PY.read_text()
        listed = text[text.index("CHECKOUTS = ["):].split("]  #")[0]
        self.assertEqual(sorted(PLACES, key=listed.index), PLACES)


if __name__ == "__main__":
    unittest.main()
