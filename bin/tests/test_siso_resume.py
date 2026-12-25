"""Run the CLI against offline, disposable Git worktrees only."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

CLI = Path(__file__).resolve().parents[1] / "siso-resume"
SAVE = ("save", "--goal", "Fix sorting", "--next", "Cover ties", "--file", "src/a",
        "--check", "sort tests", "--status", "pass")


def git_env(home):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home), GIT_CONFIG_NOSYSTEM="1")
    return env


def git(root, env, *args):
    return subprocess.check_output(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                                    *args], cwd=root, env=env, text=True).strip()


class ResumeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.template = Path(tmp.name).resolve() / "repo"
        (cls.template / "src").mkdir(parents=True)
        (cls.template / "src/a").write_text("unique fixture contents")
        env = git_env(cls.template.parent)
        # No background tidy-up: every test copies this folder.
        for args in (("init", "-q"), ("config", "maintenance.auto", "false"), ("config", "gc.auto", "0"),
                     ("add", "src/a"), ("commit", "-qm", "initial")):
            git(cls.template, env, *args)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / "one repo"
        self.env = git_env(self.base)
        shutil.copytree(self.template, self.root)
        self.source = self.root / "src/a"
        self.record = self.root / ".git/siso-resume.json"

    def git(self, *args):
        return git(self.root, self.env, *args)

    def cli(self, *args, cwd=None, code=0, real=False):
        kw = dict(cwd=cwd or self.root, env=self.env, text=True)
        p = subprocess.run([CLI, *args], capture_output=True, **kw) if real else inproc.run([CLI, *args], **kw)
        self.assertEqual(p.returncode, code, p.stdout + p.stderr)
        self.assertNotIn("Traceback", p.stderr)
        return p.stdout + p.stderr

    def test_resume_and_clear(self):
        self.assertIn("No checkpoint", self.cli(code=1, real=True))
        self.cli(*SAVE, real=True)
        output = self.cli(cwd=self.source.parent, real=True)
        for expected in ("unchanged", "Fix sorting", "Cover ties", "src/a", "pass", "sort tests",
                         self.git("rev-parse", "HEAD")[:12]):
            self.assertIn(expected, output)
        self.assertNotIn(self.source.read_text(), output + self.record.read_text())
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.cli("clear", real=True)
        self.assertFalse(self.record.exists())

    def test_dirty_and_untracked_inputs(self):
        self.source.write_text("dirty")
        extra = self.root / "new test"
        extra.write_text("aa")
        self.cli(*SAVE, "--file", extra.name)
        (self.root / "unrelated").write_text("edit")
        self.cli("show")
        before = extra.stat()
        extra.write_text("ab")
        os.utime(extra, ns=(before.st_atime_ns, before.st_mtime_ns))
        stale = self.cli(code=1)
        self.assertIn("STALE", stale)
        self.assertIn("Previous check (rerun)", stale)
        extra.unlink()
        self.assertIn(extra.name, self.cli(code=1))
        extra.write_text("aa")
        self.source.chmod(0o755)
        self.assertIn("src/a", self.cli(code=1))
        self.source.unlink()
        self.source.symlink_to(extra)
        self.assertIn("STALE", self.cli(code=1))

    def test_branch_and_head_move_independently(self):
        self.cli(*SAVE)
        self.git("checkout", "-qb", "other")
        self.assertIn("branch", self.cli(code=1))
        self.cli(*SAVE)
        self.git("commit", "-qm", "new head", "--allow-empty")
        self.assertIn("STALE — recheck changes in HEAD", self.cli(code=1))

    def test_latest_check_is_a_note_only(self):
        self.cli(*SAVE)
        self.source.write_text("changed")
        self.cli(*SAVE[:7], "--status", "fail", "--check", "touch marker")
        output = self.cli()
        self.assertIn("fail", output)
        self.assertNotIn("pass", output)
        self.assertFalse((self.root / "marker").exists())

    def test_linked_worktrees_at_same_commit(self):
        other = self.base / "two"
        self.git("worktree", "add", "-q", "--detach", str(other))
        self.cli(*SAVE)
        self.env["GIT_DIR"] = str(self.root / ".git")
        self.assertIn("No checkpoint", self.cli("--repo", other, code=1))
        self.cli("save", "--goal", "Other task", "--next", "Review", "--file", "src/a", cwd=other)
        self.assertIn("untested", self.cli(cwd=other))
        self.assertNotIn("Other task", self.cli())
        self.cli("clear", cwd=other)
        self.assertIn("Fix sorting", self.cli())

    def test_invalid_save_preserves_last_checkpoint(self):
        self.cli(*SAVE)
        old = self.record.read_bytes()
        (self.base / "outside").write_text("outside")
        (self.root / "link").symlink_to(self.base)
        for path in ("../outside", "link/outside", ".git/HEAD", "src", "missing", str(self.source)):
            self.cli(*SAVE, "--file", path, code=2)
        self.cli(*SAVE, "--next", "one\ntwo", code=2)
        self.cli(*SAVE, "--goal", " ", code=2)
        self.cli(*SAVE[:7], "--status", "fail", code=2)
        self.assertEqual(old, self.record.read_bytes())
        self.record.write_text("{")
        self.cli(code=2)


if __name__ == "__main__":
    unittest.main()
