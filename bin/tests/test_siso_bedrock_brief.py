"""Exercise the Bedrock mode through Git objects only, including the installed command."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import inproc

ROOT = Path(__file__).resolve().parents[2]
CLI = ROOT / "bin/siso-brief"


class BedrockBriefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        t = cls.template = cls()
        t.prepare(Path(tmp.name))
        t.root.mkdir()
        t.build()

    def prepare(self, home):
        self.home = home
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0")
        self.root = self.home / "repo"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.prepare(Path(tmp.name))
        shutil.copytree(self.template.root, self.root)
        self.assumptions, self.base = copy.deepcopy(self.template.assumptions), self.template.base

    def build(self):
        self.git("init", "-q")
        self.put("skills/example/SKILL.md", "first\n")
        self.put("evals/gate.ts", "throw Error('do not execute')\n")
        self.pin()
        self.assumptions = [
            {"id": "A02", "reviewBy": "2027-02-01", "dependents": []},
            {"id": "A01", "reviewBy": "2026-12-16", "claim": "do not print"},
        ]
        self.registry()
        self.put("packages/radar/floors.json", json.dumps({
            "bottlenecks": [{"floorBasis": "ASSUMPTIONS.json#A01 details"}]}))
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "maintenance.auto=false", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                        *args], cwd=self.root, env=self.env, text=True).strip()

    def put(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(exist_ok=True, parents=True)
        p.write_text(text)

    def pin(self, gate="evals/gate.ts"):
        digest = hashlib.sha256((self.root / "skills/example/SKILL.md").read_bytes()).hexdigest()
        self.put("skills/example/skill.json", json.dumps(
            {"schema": "siso.skill-eval/1", "machineGate": gate, "skillSha256": digest}))

    def registry(self):
        self.put("ASSUMPTIONS.json", json.dumps({"schema": "siso.assumptions.v2", "assumptions": self.assumptions}))

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "--allow-empty", "-qm", "do not print")
        return self.git("rev-parse", "HEAD")

    def invoke(self, *args, code=0, command=CLI, day="2026-12-12", text=False, real=False):
        cmd = [command, "--repo", self.root / "skills", "--bedrock", "--as-of", day,
               *args, *([] if text else ["--json"])]
        kw = dict(cwd=self.home, env=self.env, text=True)
        p = subprocess.run(cmd, capture_output=True, **kw) if real else inproc.run(cmd, **kw)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        for forbidden in ("do not print", "do not execute", "Traceback"):
            self.assertNotIn(forbidden, p.stdout + p.stderr)
        return p.stdout if text else json.loads(p.stdout or p.stderr)

    def test_healthy_endpoints_do_not_mask_a_transient_pin_failure(self):
        self.put("skills/example/SKILL.md", "changed\n")
        fault = self.commit()
        self.commit()
        self.pin()
        self.commit()
        self.put("skills/example/SKILL.md", "uncommitted\n")
        report = self.invoke("--since", self.base, real=True)
        self.assertEqual(report["snapshots"], 4)
        self.assertEqual(report["checks"], 3)
        self.assertEqual(report["observations"], 4)
        self.assertEqual(report["bindings"], {"present": 1})
        self.assertEqual([e["to"] for e in report["events"]], ["pin_mismatch", "present"])
        self.assertEqual(report["events"][0]["revision"], fault)
        self.assertEqual(self.invoke("--ref", fault, code=1)["bindings"], {"pin_mismatch": 1})
        self.assertEqual(self.git("status", "--porcelain"), "M skills/example/SKILL.md")

    def test_machine_gate_content_mode_and_absence(self):
        self.put("evals/gate.ts", "different\n")
        self.commit()
        report = self.invoke("--since", self.base)
        self.assertEqual(report["checks"], 2)
        self.assertEqual(report["events"][0]["from"], "present")
        self.assertEqual(report["events"][0]["to"], "present")
        gate = self.root / "evals/gate.ts"
        gate.unlink()
        self.commit()
        self.assertEqual(self.invoke(code=1)["bindings"], {"gate_missing": 1})
        gate.symlink_to("../skills/example/SKILL.md")
        self.commit()
        self.assertEqual(self.invoke(code=1)["bindings"], {"gate_missing": 1})

    def test_invalid_records_and_missing_skill_are_visible(self):
        self.pin("../invalid.ts")
        self.commit()
        self.assertEqual(self.invoke(code=1)["bindings"], {"unknown": 1})
        self.put("skills/example/skill.json", "not json")
        self.commit()
        self.assertEqual(self.invoke(code=1)["bindings"], {"unknown": 1})
        (self.root / "skills/example/skill.json").unlink()
        (self.root / "skills/example/SKILL.md").unlink()
        self.commit()
        report = self.invoke("--since", self.base, code=1)
        self.assertEqual(report["events"][-1]["to"], "absent")
        self.assertEqual(report["bindings"], {})

    def test_time_changes_without_a_new_commit(self):
        view = self.invoke()
        self.assertEqual(view["unknown_dependencies"], 1)
        self.assertEqual(view["radar_references"], ["A01"])
        self.assertEqual([r["id"] for r in view["reviews"]], ["A01"])
        args = ("--since", self.base, "--since-date", "2026-12-12")
        self.assertEqual(self.invoke(*args, text=True), "")
        change = self.invoke(*args, day="2026-12-16")
        self.assertEqual(change["reviews"], [{"id": "A01", "by": "2026-12-16", "state": "due"}])
        self.assertIn("A01", self.invoke(*args, day="2026-12-16", text=True))

    def test_only_the_changed_review_reopens_even_after_a_revert(self):
        self.assumptions[0]["reviewBy"] = "2026-12-16"
        self.registry()
        base = self.commit()
        self.assumptions[0]["dependents"] = ["consumer"]
        self.registry()
        self.commit()
        self.assumptions[0]["dependents"] = []
        self.registry()
        self.commit()
        report = self.invoke("--since", base, "--since-date", "2026-12-12")
        self.assertEqual(report["changed_registries"], ["ASSUMPTIONS.json"])
        self.assertEqual([r["id"] for r in report["reviews"]], ["A02"])

    def test_ambiguous_registry_is_never_quiet(self):
        self.assumptions[0]["dependents"] = ["consumer", " "]
        self.registry()
        self.commit()
        self.assertEqual(self.invoke()["unknown_dependencies"], 2)
        self.assumptions[0]["id"] = self.assumptions[1]["id"]
        self.registry()
        self.commit()
        self.assertTrue(self.invoke(code=2)["errors"])

    def test_divergence_and_malformed_input_never_look_quiet(self):
        newer = self.commit()
        self.assertTrue(self.invoke("--ref", self.base, "--since", newer, code=2)["errors"])
        self.assertTrue(self.invoke("--ref", "missing-name", code=2)["errors"])
        self.assertTrue(self.invoke("--since", newer, "--since-date", "2026-12-13", code=2)["errors"])
        self.assumptions[0]["reviewBy"] = "do not print"
        self.registry()
        self.commit()
        self.assertTrue(self.invoke(code=2)["errors"])

    def test_installed_command_has_no_dependency_on_source_tree(self):
        command = self.home / ".local/bin/siso-brief"  # a bare copy; test_siso_brief.py checks the installer leaves the same bytes
        command.parent.mkdir(parents=True)
        shutil.copy2(CLI, command)
        self.assertEqual(self.invoke(command=command, real=True)["bindings"], {"present": 1})


if __name__ == "__main__":
    unittest.main()
