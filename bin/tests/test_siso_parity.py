"""siso-parity: real calls only, a sandbox that holds, and a changed answer is always seen."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PATH = str(Path(__file__).resolve().parents[1] / "siso-parity")
loader = importlib.machinery.SourceFileLoader("siso_parity", PATH)
sp = importlib.util.module_from_spec(importlib.util.spec_from_loader("siso_parity", loader))
loader.exec_module(sp)


class Calls(unittest.TestCase):
    def test_only_calls_that_mean_the_same_when_replayed(self):
        text = """cd /x && FOO=1 bin/greet hello --to "two words" 2>&1 | head -3
echo hi | greet from-a-pipe
greet $NAME; greet *.txt
python3 ~/bin/greet.py list > /tmp/o; grep greet notes.md"""
        self.assertEqual(list(sp.plain_calls(text, {"greet"})), [("greet", ("hello", "--to", "two words")), ("greet", ("list",))])

    def test_one_habit_does_not_fill_the_list(self):
        calls = sp.collections.Counter({("ask", str(i)): 9 for i in range(8)} | {("status", "--json"): 1})
        self.assertEqual(len(sp.pick(calls, 12)), 3)


class Judge(unittest.TestCase):
    def test_noise_is_ignored_and_a_change_is_not(self):
        old, again = (0, "ok\nload 3.1\nfree"), (0, "ok\nload 9.4\nfree")
        self.assertEqual(sp.judge(old, (0, "ok\nload 7.7\nfree"), again), "same")
        self.assertEqual(sp.judge(old, (0, "ok\nload 7.7\nbusy"), again), "changed")
        self.assertEqual(sp.judge((0, "5 left"), (0, "6 left"), (0, "5 left")), "changed")
        self.assertEqual(sp.judge(old, (3, "ok"), again), "exit 0 became 3")
        self.assertEqual(sp.judge((1, "Operation not permitted"), (2, "error: invalid choice: 'verify'"), (1, "")), sp.BROKE)


class Gone(unittest.TestCase):
    def test_a_dropped_command_that_code_still_calls_is_refused_and_a_note_or_a_longer_name_is_not(self):
        with tempfile.TemporaryDirectory() as repo:
            def land(files, drop=()):
                for name, body in files.items():
                    (path := Path(repo, name)).parent.mkdir(exist_ok=True)
                    path.write_text(body)
                for name in drop:
                    Path(repo, name).unlink()
                for cmd in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
                    subprocess.run(["git", "-C", repo, *cmd], check=True)

            def gone():
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    return sp.main(["--gone", "--repo", repo, "--old", "HEAD~1"]), out.getvalue()

            land({"bin/old": "", "bin/old-er": "", "bin/run": "exec bin/old --now\n", "notes.md": "bin/old\n"})
            land({}, drop=["bin/old"])
            self.assertEqual(gone(), (1, "bin/old: GONE in HEAD, and bin/run:1 still calls it\n"))
            land({"bin/run": "exec bin/old-er\n"})
            subprocess.run(["git", "-C", repo, "reset", "-q", "--soft", "HEAD~2"], check=True)
            land({})
            self.assertEqual(gone()[0], 0)


@unittest.skipUnless(os.path.exists(sp.SANDBOX), "needs the macOS sandbox")
class Replay(unittest.TestCase):
    def test_a_real_call_is_replayed_and_can_change_nothing(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home).resolve()
            repo, mark, log = home / "repo", home / "mark", home / ".claude/projects/p/a.jsonl"
            (repo / "bin").mkdir(parents=True)
            log.parent.mkdir(parents=True)

            def land(files):
                for name, body in files.items():
                    (repo / "bin" / name).write_text("#!/bin/sh\n" + body)
                    (repo / "bin" / name).chmod(0o755)
                for cmd in (["init", "-q"], ["add", "bin"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x"]):
                    subprocess.run(["git", "-C", str(repo), *cmd], check=True)

            land({"greet": "echo hello $1\n", "mark": f"echo x > {mark}\n", "dropped": "echo hi\n"})
            land({"greet": "echo hullo $1\n", "dropped": "echo hi\n"})
            subprocess.run(["git", "-C", str(repo), "rm", "-q", "bin/dropped"], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "y"], check=True)
            log.write_text("".join(json.dumps({"cwd": str(home), "message": {"content": [
                {"type": "tool_use", "name": "Bash", "input": {"command": c}}]}}) + "\n" for c in ("greet bob", "mark", "dropped")))
            out = io.StringIO()
            with patch.object(sp, "HOME", str(home)), contextlib.redirect_stdout(out):
                code = sp.main(["greet", "mark", "dropped", "--repo", str(repo), "--old", "HEAD~2"])
            self.assertEqual(code, 1)
            self.assertIn("changed: greet bob", out.getvalue())
            self.assertIn("+ hullo bob", out.getvalue())
            self.assertIn("mark: 1 real calls, 1 different; 1 not compared", out.getvalue())
            self.assertIn("dropped: GONE", out.getvalue())
            self.assertFalse(mark.exists())


if __name__ == "__main__":
    unittest.main()
