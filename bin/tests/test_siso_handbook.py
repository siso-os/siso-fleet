#!/usr/bin/env python3
"""Unit tests for bin/siso-handbook."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin" / "siso-handbook"


class TestSisoHandbook(unittest.TestCase):
    def test_generates_and_writes_atomically_offline(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "HANDBOOK.md"
            env = os.environ.copy()
            env["SISO_HANDBOOK_OFFLINE"] = "1"
            res = subprocess.run(
                [str(SCRIPT), "--repo", str(ROOT), "--out", str(out), "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=True,
            )
            meta = json.loads(res.stdout)
            self.assertEqual(meta["schema"], "siso.handbook/1")
            self.assertEqual(meta["written_to"], str(out))
            self.assertTrue(out.is_file())
            text = out.read_text(encoding="utf-8")
            self.assertIn("<!-- generated-by: bin/siso-handbook -->", text)
            self.assertIn("quiet-pass", text)
            self.assertIn("Blocker Unblocking Playbooks", text)
            self.assertIn("Do not preload into system prompts", text)
            # Ensures factory/TOOLS.md was auto-indexed
            self.assertIn("siso-machine-audit", text)

    def test_private_rules_come_from_the_overlay_and_without_one_no_house_is_named(self):
        def page(overlay):
            env = {**os.environ, "SISO_HANDBOOK_OFFLINE": "1", "SISO_OVERLAY": overlay}
            return subprocess.run([str(SCRIPT), "--repo", str(ROOT)], capture_output=True, text=True, env=env, check=True).stdout

        mine = page(str(ROOT / "bin/tests/fixtures/overlay"))
        self.assertIn("(plus hard walls: **ACME LIVE is frozen**, **no secrets/transcripts/PII in git**)", mine)
        self.assertIn("in a ACME or SISO checkout** |", mine)
        self.assertIn("Laptop and Mini only. Manual: `docs/boxes.md` in example-org/app. |", mine)
        self.assertIn("- **ACME app:** `~/ACME_Workspace/app`\n", mine)
        plain = page("none")
        self.assertIn("(plus hard walls: **no secrets/transcripts/PII in git**)", plain)
        self.assertIn("Laptop and Mini only. |", plain)
        self.assertNotIn("ACME", plain)

    def test_first_dir_requires_marker(self):
        import importlib.machinery, importlib.util
        loader = importlib.machinery.SourceFileLoader("siso_handbook", str(SCRIPT))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as td:
            empty = Path(td) / "local"
            empty.mkdir()
            real = Path(td) / "repo"
            (real / "factory").mkdir(parents=True)
            (real / "factory" / "TOOLS.md").write_text("| `x` | y |\n")
            self.assertEqual(mod.first_dir([empty, real], marker="factory/TOOLS.md"), real.resolve())


if __name__ == "__main__":
    unittest.main()
