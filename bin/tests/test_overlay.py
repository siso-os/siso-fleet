"""Tests for tools/control_plane/overlay.py and overlay-driven portable tools.

Proves both:
1. Default (real private overlay inside this checkout) keeps existing behavior intact.
2. Fake / disabled SISO_OVERLAY works cleanly with zero private config or folders.
"""
from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

from control_plane import overlay  # noqa: E402


def _load_script(name: str, rel: str):
    path = REPO / rel
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


class OverlayLoaderTests(unittest.TestCase):
    def test_default_finds_private_checkout_overlay(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SISO_OVERLAY", None)
            checkout = REPO
            if not (REPO / "factory").is_dir():   # a public copy is no private checkout, so the test makes one
                checkout = Path(td).resolve()
                (checkout / "factory").mkdir()
            self.assertEqual(overlay.overlay_root(repo_root=checkout), checkout)

    def test_disabled_env_values_return_none(self):
        for val in ("", "none", "NONE", "0", "false", "/dev/null"):
            with patch.dict(os.environ, {"SISO_OVERLAY": val}):
                self.assertIsNone(overlay.overlay_root(repo_root=REPO))
                self.assertEqual(overlay.load_overlay_json("factory/overlay/omarchy-land.json", {"x": 1}), {"x": 1})

    def test_local_only_ignores_external_checkout_on_public_tree(self):
        with tempfile.TemporaryDirectory() as td:
            public_root = Path(td) / "public-fleet"
            (public_root / "bin").mkdir(parents=True)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("SISO_OVERLAY", None)
                self.assertIsNone(overlay.overlay_root(repo_root=public_root, local_only=True))

    def test_fake_overlay_and_corrupt_json_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td)
            cfg = ov / "factory/overlay/sample.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({"ok": True}), encoding="utf-8")
            with patch.dict(os.environ, {"SISO_OVERLAY": str(ov)}):
                self.assertEqual(overlay.load_overlay_json("factory/overlay/sample.json", {}), {"ok": True})
                self.assertEqual(overlay.load_overlay_json("factory/overlay/missing.json", {"d": 2}), {"d": 2})
                cfg.write_text("{not-json", encoding="utf-8")
                with self.assertRaises(ValueError):
                    overlay.load_overlay_json("factory/overlay/sample.json", {})


class OmarchyLandOverlayTests(unittest.TestCase):
    def test_omarchy_land_loads_real_empty_and_fake_overlays(self):
        ol = _load_script("omarchy_land_overlay_test", "bin/omarchy-land")
        # Real overlay (default) keeps own repo plus private overlay repos
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SISO_OVERLAY", None)   # a caller that switched the overlay off does not change this case
            real = ol.load_repos(repo_root=REPO)
        self.assertIn(ol.REPO, real)
        if (REPO / "factory").is_dir():   # a public copy has no overlay of its own to add any
            self.assertGreater(len(real), 1)
        for name, conf in real.items():
            if name == ol.REPO:
                continue
            for key in ("plan", "land", "each", "files"):
                if key in conf:
                    self.assertIsInstance(conf[key], tuple)

        # Disabled overlay leaves only the own-repo default
        with patch.dict(os.environ, {"SISO_OVERLAY": ""}):
            empty = ol.load_repos(repo_root=REPO)
            self.assertEqual(list(empty.keys()), [ol.REPO])

        # Fake overlay loads arbitrary repo with list -> tuple conversion
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td)
            cfg = ov / "factory/overlay/omarchy-land.json"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(json.dumps({
                "example/app": {
                    "base": "main",
                    "workflow": "ci.yml",
                    "check": "test",
                    "branch": "train/",
                    "files": [],
                    "each": ["node", "ci.mjs", "{pr}"],
                }
            }), encoding="utf-8")
            with patch.dict(os.environ, {"SISO_OVERLAY": str(ov)}):
                fake = ol.load_repos(repo_root=REPO)
                self.assertEqual(set(fake.keys()), {ol.REPO, "example/app"})
                self.assertEqual(fake["example/app"]["files"], ())
                self.assertEqual(fake["example/app"]["each"], ("node", "ci.mjs", "{pr}"))


class CiRunOverlayTests(unittest.TestCase):
    def test_ci_run_runs_cleanly_on_public_tree_without_private_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            pub = Path(td) / "fleet"
            (pub / "bin/tests").mkdir(parents=True)
            (pub / "kit/score").mkdir(parents=True)
            (pub / "bin/tests/test_ok.py").write_text(
                "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\nif __name__ == '__main__': unittest.main()\n",
                encoding="utf-8",
            )
            (pub / "bin/ci-inventory.json").write_text(
                json.dumps({"schema": "siso.ci-inventory/1", "known_red": {}, "nested": {}, "host_only": {}, "excluded": {}}),
                encoding="utf-8",
            )
            cwd = os.getcwd()
            with patch.dict(os.environ, {"SISO_OVERLAY": ""}):
                try:
                    ci = _load_script("ci_run_overlay_test", "bin/ci-run")
                    self.assertEqual(ci._EXTRA_SUITES, {})
                    ci.SH_SUITES = []
                    ci.NODE_SUITES = {}
                    ci.PY_SCRIPTS = []
                    jobs = ci.plan(pub, ci.load_inventory(pub))
                    keys = [j.key for j in jobs]
                    self.assertIn("test_ok.py", keys)
                    self.assertNotIn("rows", keys)
                    self.assertNotIn("homes", keys)
                    self.assertNotIn("eval0", keys)
                    out = io.StringIO()
                    rc = ci.main(["--root", str(pub), "--inventory"], out=out)
                    self.assertEqual(rc, 0, out.getvalue())
                finally:
                    os.chdir(cwd)

    def test_only_a_public_copy_skips_the_suites_and_graders_that_read_private_files(self):
        with patch.dict(os.environ, {"SISO_OVERLAY": "0"}):
            ci = _load_script("ci_run_held_back_test", "bin/ci-run")
        ci.PY_SCRIPTS = []
        suites = set(ci.PRIVATE_NEEDS)
        self.assertLessEqual(suites, set(ci.SH_SUITES) | set(ci.NODE_SUITES))
        tasks = REPO / "tools/evals/tasks.jsonl"
        if (REPO / "factory").is_dir():
            manifest = tasks.read_text(encoding="utf-8")
        else:
            manifest = "\n".join(json.dumps({"id": name}) for name in [*ci.PRIVATE_GRADERS, "portable"])
        ids = {r["id"] for r in map(json.loads, manifest.splitlines()) if r.get("id")}
        self.assertLess(ci.PRIVATE_GRADERS, ids)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for rel in [*ci.SH_SUITES, *ci.NODE_SUITES]:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_text("exit 0\n", encoding="utf-8")
            (root / "tools/evals").mkdir(parents=True)
            (root / "tools/evals/siso-eval.py").write_text("", encoding="utf-8")
            (root / "tools/evals/tasks.jsonl").write_text(manifest, encoding="utf-8")
            inv = ci.load_inventory(root)

            def look():
                jobs = ci.plan(root, inv)
                problems, report = ci.inventory(root, jobs, inv)
                return {j.key: j.cmd for j in jobs}, problems, "\n".join(report)

            jobs, problems, report = look()
            self.assertEqual((suites & set(jobs), problems), (set(), []))
            for rel, need in ci.PRIVATE_NEEDS.items():
                self.assertIn(f"skipped   {rel}: needs {need}", report)
            self.assertNotIn("eval1", jobs)
            self.assertEqual({v for k, v in zip(jobs["eval0"], jobs["eval0"][1:]) if k == "--only"}, ids - ci.PRIVATE_GRADERS)
            for private in ("factory", "files"):   # either folder makes it a private checkout: the files are missing, and all of it runs
                with self.subTest(private):
                    (root / private).mkdir()
                    jobs, problems, report = look()
                    self.assertEqual((suites - set(jobs), problems), (set(), []))
                    self.assertNotIn("skipped", report)
                    self.assertEqual([jobs["eval0"], jobs["eval1"]], [c for c, _ in ci.EVAL_CMDS])
                    (root / private).rmdir()


if __name__ == "__main__":
    unittest.main()
