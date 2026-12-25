"""Offline integration tests. All Git writes stay in disposable repositories."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import inproc


BIN = Path(__file__).resolve().parents[1]
CLI = BIN / "siso-overlap"
BRIEF = BIN / "siso-brief"


class OverlapTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.template = Path(tmp.name) / "repo"
        cls.template.mkdir()
        t = cls()
        t.root, t.env = cls.template, cls.environ(tmp.name)
        t.git("init", "-q")
        for path in ("both", "solo", "old", "space here", "other"):
            (t.root / path).write_text("initial")
        t.git("add", ".")
        t.git("commit", "-qm", "hidden subject")

    @staticmethod
    def environ(home):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1")
        return env

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root = self.tmp / "main repo"
        self.peer = self.tmp / "peer lane"
        shutil.copytree(self.template, self.root)
        self.env = self.environ(self.tmp)
        self.git("worktree", "add", "-q", "--detach", str(self.peer))

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", "-c", "maintenance.auto=false", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=cwd or self.root, env=self.env, text=True).strip()

    def run_cli(self, *args, code=0, cli=CLI, real=False):
        cmd, kw = [cli, "--json", *args], dict(cwd=self.root, env=self.env, text=True)
        result = subprocess.run(cmd, capture_output=True, **kw) if real else inproc.run(cmd, **kw)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        self.assertNotIn("hidden", result.stdout + result.stderr)
        return json.loads(result.stdout or result.stderr)

    def test_named_set_and_non_collision(self):
        (self.peer / "both").write_text("hidden staged")
        self.git("add", "both", cwd=self.peer)
        (self.peer / "both").write_text("hidden unstaged")
        (self.peer / "other").unlink()
        (self.root / "solo").write_text("hidden local")
        self.assertEqual(self.run_cli("solo", real=True)["matches"], [])
        data = self.run_cli("--path", "both", "solo", "./both", code=1)
        self.assertEqual(data["checked"], 1)
        self.assertTrue(data["complete"])
        self.assertEqual(data["matches"], [dict(path="both", worktree=str(self.peer),
                                                local=["named"], peer=["staged", "unstaged"])])

    def test_current_changes_literal_paths_and_rename_endpoints(self):
        new = "dir/[a]*\nfile"
        for tree in (self.root, self.peer):
            (tree / "dir").mkdir()
            (tree / new).write_text("hidden new")
        (self.root / "old").unlink()
        (self.root / "space here").write_text("hidden local")
        self.git("add", "space here")
        (self.root / "renamed").write_text("hidden new")
        self.git("mv", "old", "renamed", cwd=self.peer)
        (self.peer / "space here").unlink()
        self.env.update(GIT_DIR="/missing", GIT_INDEX_FILE="/missing")
        result = self.run_cli("--repo", "dir", code=1)
        self.assertEqual({m["path"]: (m["local"], m["peer"]) for m in result["matches"]},
                         {new: (["untracked"], ["untracked"]), "old": (["unstaged"], ["staged"]),
                          "renamed": (["untracked"], ["staged"]), "space here": (["staged"], ["unstaged"])})
        reverse = self.run_cli("--repo", self.peer, "--current", code=1)
        self.assertEqual({m["worktree"] for m in reverse["matches"]}, {str(self.root)})
        self.assertEqual(len(reverse["matches"]), 4)

    def test_commits_are_opt_in_and_use_each_side_of_merge_base(self):
        for tree, unique in ((self.root, "solo"), (self.peer, "other")):
            (tree / "both").write_text("hidden " + unique)
            (tree / unique).unlink()
            self.git("commit", "-qam", "hidden subject", cwd=tree)
        self.assertFalse(self.run_cli()["matches"])
        self.assertFalse(self.run_cli("both")["matches"])
        self.assertFalse(self.run_cli("--commits", "solo")["matches"])
        self.assertEqual(self.run_cli("--commits", "other", code=1)["matches"][0]["peer"], ["committed"])
        (self.peer / "both").write_text("hidden dirty")
        self.assertEqual(self.run_cli("--commits", code=1)["matches"],
                         [dict(path="both", worktree=str(self.peer), local=["committed"],
                               peer=["unstaged", "committed"])])

    def test_unavailable_and_replaced_worktrees_never_report_clear(self):
        missing = self.tmp / "missing"
        self.git("worktree", "add", "-q", "--detach", str(missing))
        missing.rename(self.tmp / "moved")
        self.assertFalse(self.run_cli("solo", code=2)["complete"])
        missing.mkdir()
        self.git("init", "-q", cwd=missing)
        (missing / "both").write_text("hidden unrelated")
        (self.peer / "both").unlink()
        data = self.run_cli("both", code=2)
        self.assertEqual([u["worktree"] for u in data["unchecked"]], [str(missing)])
        self.assertEqual([m["worktree"] for m in data["matches"]], [str(self.peer)])
        self.assertEqual(data["checked"], 1)

    def test_unrelated_history_preserves_dirty_matches_and_flags_incomplete(self):
        orphan = self.git("commit-tree", "HEAD^{tree}", "-m", "hidden unrelated root")
        self.git("checkout", "-q", "--detach", orphan, cwd=self.peer)
        (self.peer / "both").unlink()
        data = self.run_cli("--commits", "both", code=2)
        self.assertFalse(data["complete"])
        self.assertIn("merge-base", data["unchecked"][0]["reason"])
        self.assertEqual(data["matches"][0]["peer"], ["unstaged"])

    def test_reject_outside_or_invalid_inputs(self):
        for path in ("../outside", "/outside", ".", "dir/../both"):
            self.assertFalse(self.run_cli(path, code=2)["complete"])
        self.assertFalse(self.run_cli("--repo", self.tmp, code=2)["complete"])

    def test_git_invocations_per_set_vs_repeated_brief(self):
        # Count direct Git calls through PATH, without timing noisy process startup.
        wrapper = self.tmp / "git"
        counter = self.tmp / "count"
        self.env.update(REAL_GIT=shutil.which("git"), COUNTER=str(counter),
                        PATH=str(self.tmp) + os.pathsep + self.env["PATH"])
        wrapper.write_text('#!/bin/sh\necho git >> "$COUNTER"\nexec "$REAL_GIT" "$@"\n')
        wrapper.chmod(0o755)
        (self.peer / "both").unlink()
        names = ["both", "solo", "old", "other"]
        self.run_cli("both", code=1)
        one = len(counter.read_text().splitlines())
        counter.write_text("")
        found = self.run_cli(*names, code=1)["matches"]
        batch = len(counter.read_text().splitlines())
        counter.write_text("")
        expected = [(name, tree) for name in names
                    for tree in self.run_cli("--path", name, cli=BRIEF, real=name == names[0])["edits"]]
        repeated = len(counter.read_text().splitlines())
        self.assertEqual([(m["path"], m["worktree"]) for m in found], expected)
        self.assertEqual(batch, one)
        self.assertLess(batch, repeated)
        print(f"{len(names)} paths, 1 peer: {batch} Git calls vs {repeated} via siso-brief")


if __name__ == "__main__":
    unittest.main()
