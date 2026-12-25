"""Offline CLI tests. Every Git edit is confined to a disposable repository."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import importlib.machinery
import importlib.util
import io
import json
import os
import runpy
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import inproc
from test_siso_brief_freshness import make_repo, sha

BASE = Path(__file__).resolve().parents[2]
CLI = BASE / "bin/siso-brief"
INSTALL = BASE / "agents/install-brief.sh"
MANIFEST = ".siso/agent-kit-manifest.json"


def _load_brief():
    loader = importlib.machinery.SourceFileLoader("siso_brief_cli", str(CLI))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


_BRIEF = _load_brief()


class BriefTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpl = tempfile.TemporaryDirectory()
        cls._tmpl_repo = Path(cls._tmpl.name).resolve() / "one repo"
        cls._tmpl_repo.mkdir()
        env = dict(os.environ, HOME=cls._tmpl.name, GIT_CONFIG_NOSYSTEM="1")
        subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "init", "-q"],
                                cwd=cls._tmpl_repo, env=env, text=True)

    @classmethod
    def tearDownClass(cls):
        cls._tmpl.cleanup()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "one repo"
        shutil.copytree(self._tmpl_repo, self.root)
        self.env = dict(os.environ, HOME=str(self.tmp), GIT_CONFIG_NOSYSTEM="1")

    def git(self, *args):
        return subprocess.check_output(["git", "-c", "maintenance.auto=false", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                        *args], cwd=self.root, env=self.env, text=True).strip()

    def put(self, rel, content):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def run_cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        old_argv, old_env, old_cwd = sys.argv, dict(os.environ), os.getcwd()
        try:
            sys.argv = [str(CLI), *args, "--json"]
            os.environ.clear()
            os.environ.update(self.env)
            os.chdir(self.root)
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    rc = _BRIEF.main()
                except SystemExit as e:
                    rc = e.code if isinstance(e.code, int) else 1
        finally:
            os.chdir(old_cwd)
            sys.argv = old_argv
            os.environ.clear()
            os.environ.update(old_env)
        stdout, stderr = out.getvalue(), err.getvalue()
        self.assertEqual(int(rc or 0), code, stdout + stderr)
        self.assertNotIn("Traceback", stderr)
        return json.loads(stdout or stderr)

    def kit(self, name="global-siso-benchmark", alter_meta=False):
        skills = {item: (f"---\ndescription: {desc}\n---\n", None)
                  for item, desc in ((name, "Measure latency"), ("global-siso-release", "Ship a release"))}
        make_repo(self.root, harness_targets=["t3", "codex", "claude"], skills_map=skills, kit_version="2.9.1",
                  bad_meta={name} if alter_meta else ())

    def test_task_retrieval_and_scope(self):
        self.kit()
        self.put("EDGE-CASES.md", "latency\nsearch latency\nunasked details about bin/siso-find\n")
        self.put("bin/siso-find", "source")
        self.put("bin/tests/test_siso_find.py", "checks")
        self.put("unrelated/README.md", "unasked\n")
        result = self.run_cli("--repo", "bin", "search latency", "--path", "bin/siso-find")
        self.assertEqual(result["matched_pins"], 2)
        self.assertEqual(result["skills"], [".codex/skills/global-siso-benchmark/SKILL.md"])
        self.assertEqual(result["tests"], ["bin/tests/test_siso_find.py"])
        self.assertEqual(result["references"], ["EDGE-CASES.md:3"])
        self.assertNotIn("unasked", json.dumps(result))
        self.assertEqual(self.run_cli("latency", "--path", "bin/release")["skills"], result["skills"])
        self.assertEqual(len(self.run_cli("--list")["skills"]), 2)
        self.assertFalse(self.run_cli("--check")["errors"])

    def test_drift_in_another_copy_quarantines_only_that_skill(self):
        self.kit()
        self.put(".claude/skills/global-siso-benchmark/SKILL.md", "drift")
        result = self.run_cli("--list", code=1)
        self.assertEqual(result["skills"], [".codex/skills/global-siso-release/SKILL.md"])
        self.assertIn(".claude/", result["errors"][0])
        self.run_cli("--check", code=1)

    def test_stale_eval_pin_even_when_lock_matches(self):
        self.kit(alter_meta=True)
        self.assertEqual(self.run_cli("--check", code=1)["matched_pins"], 1)

    def test_changed_manifest_and_malformed_lock_are_refused(self):
        self.kit()
        self.put(MANIFEST, "{}")
        self.run_cli("--list", code=2)
        self.put("agent-kit.lock", '{"files":{}, "files":{}}')
        self.run_cli("--check", code=2)
        (self.root / "agent-kit.lock").unlink()
        self.run_cli("--list", code=2)

    def test_lock_drift_and_missing_manifest_do_not_fall_back_to_source(self):
        self.kit()
        path = self.root / "agent-kit.lock"
        lock = json.loads(path.read_text())
        lock["ref"] = "sha256:" + "0" * 64
        path.write_text(json.dumps(lock))
        self.run_cli("--check", code=2)
        self.kit()
        (self.root / MANIFEST).unlink()
        self.run_cli("--list", code=2)

    def test_skill_symlink_is_never_routed_even_if_bytes_match(self):
        self.kit()
        path = self.root / ".codex/skills/global-siso-benchmark/SKILL.md"
        path.rename(self.tmp / "outside")
        path.symlink_to(self.tmp / "outside")
        self.assertEqual(len(self.run_cli("--list", code=1)["skills"]), 1)

    def test_no_kit_no_cross_repo_fallback(self):
        self.put("DECISIONS.md", "Something about releases")
        self.assertEqual(self.run_cli("release")["kit"], "absent")
        self.run_cli("--check", code=1)
        self.run_cli("--repo", str(self.tmp), code=2)
        for path in ("../outside", "/etc/hosts", ".credentials/file", ":(glob)*", ".", "a/../b"):
            self.run_cli("--path", path, code=2)

    def test_source_drift_without_refreshing_pins(self):
        self.put("skills/speed/SKILL.md", "new")
        meta = self.put("skills/speed/skill.json", json.dumps({"skillSha256": sha(b"old")}))
        original = meta.read_bytes()
        self.assertEqual(self.run_cli("--list", code=1)["skills"], [])
        self.assertEqual(meta.read_bytes(), original)
        self.put("skills/speed/SKILL.md", "old")
        self.assertEqual(self.run_cli("--list")["skills"], ["skills/speed/SKILL.md"])

    def test_other_worktree_edits_only_on_selected_file(self):
        self.put("src/x.ts", "original")
        self.put("src/x.test.ts", "test")
        self.git("add", ".")
        self.git("commit", "-qm", "private subject")
        other = self.tmp / "other lane"
        self.git("worktree", "add", "-q", "--detach", str(other))
        (other / "src/x.ts").write_text("different")
        self.git("-C", str(other), "add", "src/x.ts")
        result = self.run_cli("--path", "src/x.ts")
        self.assertEqual(result["edits"], [str(other)])
        self.assertEqual(result["tests"], ["src/x.test.ts"])
        self.assertEqual(result["commits"], [self.git("rev-parse", "--short", "HEAD")])
        self.assertNotIn("private subject", json.dumps(result))
        self.assertEqual(self.run_cli("--path", "src/x.test.ts")["edits"], [])
        (other / "src/new.ts").write_text("local")
        self.assertEqual(self.run_cli("--path", "src/new.ts")["edits"], [str(other)])

    @unittest.skipUnless(INSTALL.exists(), "private repo file absent in public export")
    def test_install_twice_and_use_outside_source(self):
        harnesses = [self.tmp / name for name in (".codex", ".claude", ".gemini/config")]
        for folder in harnesses:
            folder.mkdir(parents=True)
        for _ in range(2):
            subprocess.run([INSTALL], cwd=self.root, env=self.env, check=True, capture_output=True)
        for name in ("siso-brief", "siso-resume", "siso-overlap", "quiet-pass"):
            for folder in harnesses:
                self.assertFalse((folder / "skills" / name).exists())
            exe = self.tmp / ".local/bin" / name
            self.assertEqual(exe.read_bytes(), (BASE / "bin" / name).read_bytes())
            self.assertTrue(os.access(exe, os.X_OK))
        binary = self.tmp / ".local/bin/siso-brief"
        out = subprocess.check_output([binary, "--json"], cwd=self.root, env=self.env)
        self.assertEqual(json.loads(out)["repo"], str(self.root))

    def test_decisions_require_corroboration_and_abstain_on_ambiguity(self):
        command = runpy.run_path(str(CLI))
        pick = command["choose_decision"]
        item = dict(id="A", title="Recurring job", tags=["model"], summary="Check the input.",
                    topicPairs=[["poll timer", "idle unchanged"]])
        self.assertEqual(pick({"poll", "idle", "model"}, [item]), "A  Check the input.")
        self.assertIsNone(pick({"poll", "idle"}, [item]))
        self.assertIsNone(pick({"poll", "timer", "job"}, [item]))
        self.assertIsNone(pick({"timer", "idle", "job"}, [item, dict(item, id="B")]))
        self.assertIsNone(pick({"cron", "idle", "job"}, [dict(item, topicPairs=[["idle", "idle"]])]))

    def test_edited_advice_never_reaches_output_or_breaks_project_lookup(self):
        self.kit()
        cmd = self.tmp / ".local/share/siso-brief/scripts/siso-brief"  # where the installer puts it
        cmd.parent.mkdir(parents=True)
        shutil.copy2(CLI, cmd)
        other = self.tmp / "changed"
        other.write_text(json.dumps({"atoms": [{"id": "changed", "title": "job", "topicPairs": [["timer", "idle"]],
                                                "summary": "unreviewed text"}]}))
        path = cmd.with_name("bedrock-harness.json")
        for symlink in (False, True):
            if symlink:
                path.unlink()
                path.symlink_to(other)
            else:
                path.write_bytes(other.read_bytes())
            data = json.loads(inproc.run([cmd, "--json", "timer idle job"], cwd=self.root, env=self.env, check=True).stdout)
            self.assertNotIn("candidate", data)
            self.assertEqual(data["matched_pins"], 2)

    @unittest.skipUnless(INSTALL.exists(), "private repo file absent in public export")
    def test_install_preserves_existing_cli(self):
        other = self.tmp / ".local/bin/siso-resume"
        other.parent.mkdir(parents=True)
        other.write_text("keep this")
        self.assertNotEqual(subprocess.run([INSTALL], env=self.env, capture_output=True).returncode, 0)
        self.assertEqual(other.read_text(), "keep this")
        self.assertFalse((self.tmp / ".local/bin/siso-brief").exists())

    def publish_lesson(self, *, status="PROVEN", retired=(), other=(), **override):
        """A separate local remote-tracking ref. Never use the developer's own checkout."""
        self.env.pop("SISO_ECOSYSTEM_REPO", None)
        self.bedrock = self.tmp / "Projects/siso-ecosystem"
        if not (self.bedrock / ".git").exists():
            shutil.copytree(self._tmpl_repo, self.bedrock, dirs_exist_ok=True)
        self.atom = dict(id="ops-capability-owner-routing", status=status, evidenceRef="fixture@abc/map",
                         claim="UI Bank compiler discovery returned the vendor. Check the installed owner.")
        key = "12-compounded-discoveries"
        shard = dict(schema="siso.corpus-stratum/1", id=key, atoms=[self.atom, *other], tombstones=retired)
        data = json.dumps(shard).encode()
        self.shard = self.bedrock / "corpus" / (key + ".json")
        self.shard.parent.mkdir(exist_ok=True)
        self.shard.write_bytes(data)
        entry = dict(id=key, schema=shard["schema"], path=self.shard.name, sha256=sha(data),
                     bytes=len(data), itemCount=1 + len(other) + len(retired))
        entry.update(override)
        self.shard.with_name("corpus-index.json").write_text(json.dumps(
            dict(schema="siso.corpus-index/1", entries=[entry])))
        return self.publish_ref()

    def publish_ref(self):
        def upstream(*args):
            return self.git("-C", str(self.bedrock), *args)
        upstream("add", "-A")
        upstream("commit", "-qm", "fixture", "--allow-empty")
        upstream("update-ref", "refs/remotes/origin/main", "HEAD")
        return upstream("rev-parse", "HEAD")[:7]

    def test_consumer_reads_one_pinned_lesson_without_a_local_kit(self):
        rev = self.publish_lesson()
        data = self.run_cli("ui", "bank")
        ref = f"siso-ecosystem@{rev}#{self.atom['id']}"
        self.assertEqual((data["kit"], data["errors"], data["references"]), ("absent", [], [ref]))
        self.assertEqual(data["corpus"], dict(id=self.atom["id"], claim=self.atom["claim"],
                         evidence=self.atom["evidenceRef"], source=f"siso-ecosystem@{rev}:corpus/{self.shard.name}"))
        self.assertFalse((self.root / "corpus").exists())
        self.assertFalse((self.tmp / ".local/share/siso-brief").exists())
        out = inproc.run([CLI, "UI Bank"], cwd=self.root, env=self.env, text=True, check=True).stdout
        self.assertIn(ref, out)
        self.assertIn(self.atom["claim"], out)

    def test_two_fresh_orient_sessions_get_the_claim_and_source(self):
        rev = self.publish_lesson()
        self.put("README.md", "Unrelated consumer")
        self.git("add", "README.md")
        self.git("commit", "-qm", "fixture")
        helpers = self.tmp / "helpers"
        helpers.mkdir()
        for tool in ("siso-brief", "siso-capabilities"):
            (helpers / tool).symlink_to(BASE / "bin" / tool)
        def orient(topic, *args, real=False):
            cmd = [BASE / "bin/siso-orient", "--topic", topic, *args]
            kw = dict(cwd=self.root, env=dict(self.env, SISO_CHAIN_HELPERS_DIR=str(helpers)), text=True, check=True)
            return (subprocess.run(cmd, capture_output=True, **kw) if real else inproc.run(cmd, deep=True, **kw)).stdout
        ref = f"siso-ecosystem@{rev}#{self.atom['id']}"
        for real in (True, False):
            out = orient("ui bank", real=real)
            self.assertLess(len(out.encode()), 2048)
            self.assertEqual(out.count(ref), 1)
            self.assertEqual(out.count(self.atom["claim"]), 1)
            self.assertIn("VERDICT OK", out)
        b = json.loads(orient("ui bank", "--json"))["brief"]
        self.assertEqual((b["status"], b["refs"], b["lesson"]), ("ok", [ref], self.atom["claim"]))
        self.assertNotIn("lesson", json.loads(orient("quantum toaster", "--json"))["brief"])

    def test_generic_ambiguous_and_single_word_topics_abstain(self):
        self.publish_lesson()
        for topic in ("water the orchids", "quantum toaster recipe", "ui", "bank", "owner", "routing", "test check"):
            data = self.run_cli(topic)
            self.assertEqual(data["references"], [])
            self.assertNotIn("corpus", data)
        self.publish_lesson(other=[dict(self.atom, id="ops-other")])
        self.assertEqual(self.run_cli("ui bank")["references"], [])
        self.assertEqual(self.run_cli("ops-other")["corpus"]["id"], "ops-other")

    def test_lesson_integrity_expiry_and_retirement(self):
        self.publish_lesson()
        def silent(*args):
            data = self.run_cli(*args, "ui bank")
            self.assertEqual(data["references"], [])
            self.assertNotIn("corpus", data)
        for override in ("", str(self.tmp / "absent")):
            self.env["SISO_ECOSYSTEM_REPO"] = override
            silent()
        del self.env["SISO_ECOSYSTEM_REPO"]
        self.shard.write_text("dirty zebra canary")
        self.assertEqual(self.run_cli("dirty zebra")["references"], [])
        self.assertEqual(self.run_cli("ui bank")["corpus"]["id"], self.atom["id"])
        for delta in (timedelta(days=31), -timedelta(minutes=10)):
            silent("--now", (datetime.now(timezone.utc) + delta).isoformat())
        superseding = dict(self.atom, id="ops-new", claim="Another discovery", supersedes=self.atom["id"])
        for change in (dict(sha256="0"*64), dict(itemCount=99), dict(retired=[self.atom["id"]]),
                       dict(other=[superseding]), dict(status="DRAFT")):
            self.publish_lesson(**change)
            silent()
        self.publish_lesson()
        target = self.shard.rename(self.shard.with_name("other.json"))
        self.shard.symlink_to(target.name)
        self.publish_ref()
        silent()
        self.shard.unlink()
        self.publish_lesson()
        self.git("-C", str(self.bedrock), "update-ref", "-d", "refs/remotes/origin/main")
        silent()

    def test_local_docs_keep_priority(self):
        rev = self.publish_lesson()
        make_repo(self.root, harness_targets=["t3", "codex", "claude"],
                  skills_map={"global-siso-ui-router": ("---\ndescription: UI Bank compiler\n---\n", None)})
        self.put("EDGE-CASES.md", "notes\nui bank local routing note\n")
        data = self.run_cli("ui bank")
        self.assertEqual(data["matched_pins"], 1)
        self.assertEqual(data["skills"], [".codex/skills/global-siso-ui-router/SKILL.md"])
        self.assertEqual(data["references"], ["EDGE-CASES.md:2", f"siso-ecosystem@{rev}#{self.atom['id']}"])
        for mode in ("--list", "--check"):
            self.assertNotIn("corpus", self.run_cli(mode))


if __name__ == "__main__":
    unittest.main()
