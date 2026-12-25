"""Exercise the real CLI, shared file and verified Git revision without any network."""
import concurrent.futures
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import work as W  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

A = "a" * 20
B = "b" * 20
CHECK = "python3 -B check.py"


def job(name, **kwargs):
    return dict({"id": name, "owner": "delivery", "title": "Check the receiver", "priority": "P0",
                 "repo": "example/app", "intentKeys": [A], "sourceId": "research-" + name,
                 "acceptance": "Consumer decodes one frame", "check": CHECK}, **kwargs)


class Work(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.template = Path(temp.name)
        repo = cls()
        repo.root = cls.template
        repo.git("init", "-q")
        repo.git("remote", "add", "origin", "https://github.com/example/app.git")
        (repo.root / "check.py").write_text("assert 2 + 2 == 4\n")
        cls.sha = repo.commit()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.file = self.home / "issues.jsonl"
        self.file.touch()
        self.root = self.home / "code"
        shutil.copytree(self.template, self.root)

    def git(self, *args):
        return W.git(self.root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid",
                     "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", "-c", "core.hooksPath=/dev/null", *args)

    def commit(self):
        self.git("add", ".")
        self.git("commit", "-qm", "test")
        return self.git("rev-parse", "HEAD")

    def cli(self, *args, expect=0):
        argv = [ROOT / "bin/siso-route", "work", "--ledger", self.file, *args]
        if expect is None:  # the concurrent claims: real processes contending for the file lock
            return subprocess.run([sys.executable, "-B", *argv], capture_output=True, text=True, timeout=15).returncode
        r = inproc.run([sys.executable, *argv], text=True)
        self.assertEqual(r.returncode, expect, r.stderr)
        return json.loads(r.stderr if expect else r.stdout)

    def add(self, name, **kwargs):
        with W.editing(self.file) as items:
            W.intake(items, job(name, **kwargs))

    def start(self, name, run=A):
        with W.editing(self.file) as items:
            W.claim(items, name, "delivery", run)

    def test_idempotent_promotion_and_input_trace(self):
        spec = self.home / "spec.json"
        spec.write_text(json.dumps(job("first")))
        first = self.cli("add", spec)
        self.assertEqual(first, self.cli("add", spec))
        self.assertEqual(self.cli("trace", A)["items"], [first])
        self.assertEqual(self.cli("trace", "research-first")["items"], [first])
        spec.write_text(json.dumps(job("other", sourceId="research-first")))
        self.cli("add", spec, expect=2)
        self.assertEqual(1, self.cli("audit")["total"])

    def test_multiple_steering_inputs_preserved_without_rewriting_claim(self):
        self.add("first")
        self.cli("link", "first", B)
        self.assertEqual(self.cli("link", "first", B)["intentKeys"], [A, B])
        self.start("first")
        self.cli("link", "first", "c" * 20, expect=2)
        self.assertEqual(self.cli("trace", B)["items"][0]["runKey"], A)

    def test_modified_acceptance_invalidates_proof(self):
        self.add("first")
        self.start("first")
        done = W.close(self.file, "first", A, self.root, self.sha, CHECK)
        self.assertFalse(W.proven(dict(done, acceptance="different")))
        self.assertFalse(W.proven(dict(done, receipt=dict(done["receipt"], tree=None))))

    def test_dependencies_concurrent_claim_and_verified_close(self):
        self.add("wait", blockedBy=["base"])
        self.assertRaises(ValueError, self.start, "wait")
        self.add("base")
        self.assertEqual(self.cli("audit")["ready"], ["base"])
        def attempt(_):
            return self.cli("claim", "base", "--owner", "delivery", "--run", A, expect=None)
        with concurrent.futures.ThreadPoolExecutor(4) as pool:
            self.assertEqual(sorted(pool.map(attempt, range(4))), [0, 2, 2, 2])
        self.assertRaises(ValueError, self.start, "wait")
        done = self.cli("close", "base", "--run", A, "--root", self.root, "--sha", self.sha,
                        "--pr", "11", "--check", CHECK)
        self.assertTrue(W.proven(done))
        self.assertEqual(done["receipt"]["tree"], self.git("rev-parse", "HEAD^{tree}"))
        self.assertEqual(self.cli("audit")["ready"], ["wait"])
        self.start("wait", B)

    def test_missing_fields_or_wrong_owner_hold_dispatch(self):
        for field in ("acceptance", "repo", "check", "owner", "title"):
            self.assertRaises(ValueError, self.add, "first", **{field: ""})
        self.add("first")
        with W.editing(self.file) as data:
            self.assertRaises(ValueError, W.claim, data, "first", "someone", A)
            data["first"].update(status="in_progress", check=None)
        self.assertEqual(self.cli("audit")["active_without_contract"], ["first"])

    def test_failed_dirty_wrong_or_changed_verification_remains_open(self):
        self.add("proof")
        self.start("proof")
        def fail(run=A, head=None, cmd=CHECK):
            self.assertRaises(ValueError, W.close, self.file, "proof", run, self.root, head or self.sha, cmd)
            self.assertEqual(W.rows(self.file.read_text())["proof"]["status"], "in_progress")
        fail(B)
        fail(head="0" * 40)
        fail(cmd="true")
        (self.root / "check.py").write_text("raise SystemExit(1)\n")
        fail()
        fail(head=self.commit())
        self.git("remote", "set-url", "origin", "https://github.com/other/app.git")
        fail(head=self.git("rev-parse", "HEAD"))

    def test_race_after_verification_requires_recheck(self):
        self.add("first")
        self.start("first")
        def change(*_):
            with W.editing(self.file) as data:
                data["first"]["acceptance"] = "extra condition"
        with mock.patch.object(W, "verify", side_effect=change):
            with self.assertRaisesRegex(ValueError, "changed"):
                W.close(self.file, "first", A, self.root, self.sha, CHECK)

    def test_two_runs_cannot_take_one_pr_or_revision(self):
        for name, run in (("first", A), ("other", B)):
            self.add(name)
            self.start(name, run)
        W.close(self.file, "first", A, self.root, self.sha, CHECK, 8)
        self.assertRaises(ValueError, W.close, self.file, "other", B, self.root, self.sha, CHECK, 9)
        (self.root / "data").write_text("moved")
        next_sha = self.commit()
        self.assertRaises(ValueError, W.close, self.file, "other", B, self.root, next_sha, CHECK, 8)
        self.assertTrue(W.proven(W.close(self.file, "other", B, self.root, next_sha, CHECK, 9)))

    def test_committed_view_is_stable_across_local_changes(self):
        path = self.root / W.FILE
        path.parent.mkdir()
        path.write_text(json.dumps(job("old")) + "\n")
        sha = self.commit()
        self.git("update-ref", "refs/remotes/origin/main", sha)
        clean, info = W.snapshot(self.root, path)
        path.write_text(json.dumps(job("local")) + "\n")
        again, dirty = W.snapshot(self.root, path)
        self.assertEqual(clean, again)
        self.assertEqual(info["ids_sha256"], dirty["ids_sha256"])
        self.assertEqual(dirty["local_delta"]["only_local"], ["local"])
        self.assertEqual(dirty["local_delta"]["only_committed"], ["old"])
        self.assertEqual(info["revision"], sha)
        path.write_text("bad")
        self.assertTrue(W.snapshot(self.root, path)[1]["local_error"])

    def test_malformed_input_does_not_get_rewritten(self):
        for bad in ("{", "{}\n", '{"id":"x"}\n' * 2):
            self.file.write_text(bad)
            self.assertRaises(ValueError, self.add, "next")
            self.assertEqual(self.file.read_text(), bad)

    def test_unverified_historical_closure_cannot_unblock(self):
        self.file.write_text('{"id":"old","status":"closed","receipt":"passed"}\n')
        self.add("child", blockedBy=["old"])
        self.assertEqual(self.cli("audit")["unverified_closed"], ["old"])
        self.assertRaises(ValueError, self.start, "child")


if __name__ == "__main__":
    unittest.main()
