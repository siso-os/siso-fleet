"""siso-chain run FILE / batch: fail-closed, resumable, one compact line per step."""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAIN = os.path.join(BIN, "siso-chain")
sys.path.insert(0, os.path.join(BIN, "..", "tools"))
from workflow_chain import recipe as R  # noqa: E402


def write(path, text):
    with open(path, "w") as f:
        f.write(text)


def read(path):
    with open(path) as f:
        return f.read()


def clean_env(**extra):
    e = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SISO_QUIET_PASS")}
    e.update(extra)
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "repo")
        os.makedirs(self.root)
        subprocess.run(["git", "init", "-q", self.root], check=True)
        self.calls = os.path.join(self.tmp, "calls.log")  # outside root: inputs must never match outputs
        self.spill = os.path.join(self.tmp, "spill")
        self._old = {k: os.environ.get(k) for k in ("SISO_SPILL_DIR", "SISO_QUIET_PASS", "TMPDIR")}
        os.environ["SISO_SPILL_DIR"] = self.spill
        os.environ["TMPDIR"] = self.tmp  # step logs land here and are removed with it
        tempfile.tempdir = None
        os.environ.pop("SISO_QUIET_PASS", None)  # the checkout's sibling bin/quiet-pass is used

    def tearDown(self):
        for k, v in self._old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        tempfile.tempdir = None
        shutil.rmtree(self.tmp, ignore_errors=True)

    def chain(self, steps, name="t", toml=None):
        if toml is not None:
            p = os.path.join(self.root, f"{name}.toml")
            with open(p, "w") as f:
                f.write(toml)
            return p
        p = os.path.join(self.root, f"{name}.json")
        with open(p, "w") as f:
            json.dump({"chain": {"name": name}, "step": steps}, f)
        return p

    def touch_cmd(self, tag, rc=0, say=""):
        return [sys.executable, "-c", f"import sys; open({self.calls!r},'a').write('{tag}\\n'); "
                                      f"sys.stderr.write({say!r}); raise SystemExit({rc})"]

    def run_chain(self, path, **kw):
        out = io.StringIO()
        rc = R.run_chain(path, self.root, out=out, **kw)
        return rc, out.getvalue()

    def ran(self):
        return read(self.calls).split() if os.path.exists(self.calls) else []


class Contract(Base):
    def test_one_line_per_step_and_ok(self):
        p = self.chain([{"id": "a", "run": self.touch_cmd("a")}, {"id": "b", "needs": ["a"], "run": self.touch_cmd("b")}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 0)
        lines = out.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertRegex(lines[0], r"^1/2 a PASS [\d.]+s 0B$")
        self.assertEqual(lines[-1], "CHAIN t OK (2/2)")
        self.assertEqual(self.ran(), ["a", "b"])

    # Control: a failing step stops the chain and reports which step failed, with the right exit code.
    def test_failure_stops_chain_names_step_rc_and_shows_error(self):
        p = self.chain([{"id": "a", "run": self.touch_cmd("a")},
                        {"id": "b", "run": self.touch_cmd("b", 3, say="fatal: the real reason\n")},
                        {"id": "c", "run": self.touch_cmd("c")}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 1)
        self.assertEqual(self.ran(), ["a", "b"])  # c never ran
        self.assertRegex(out, r"2/3 b FAIL rc=3 [\d.]+s \d+B log: \S+")
        self.assertIn("fatal: the real reason\n", out)  # the failing step's error stays visible
        self.assertIn("3/3 c BLOCKED", out)
        self.assertIn("CHAIN t FAIL at b (rc=3) (1/3) (resume: siso-chain run", out)
        rc, js = self.run_chain(p, as_json=True)
        d = json.loads(js)
        self.assertEqual((rc, d["verdict"], d["failed_at"], d["failed_rc"], d["exit"]), (1, "FAIL", "b", 3, 1))
        self.assertIn("fatal: the real reason", d["steps"][1]["error_tail"])
        self.assertEqual(d["steps"][2]["verdict"], "BLOCKED")

    def test_missing_program_is_rc_127_not_a_crash(self):
        p = self.chain([{"id": "a", "run": ["definitely-not-a-program-xyz"]}, {"id": "b", "run": ["true"]}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 1)
        self.assertIn("a FAIL rc=127", out)
        self.assertIn("command not found", out)

    def test_invalid_files_exit_2(self):
        bad = ([{"id": "a", "run": "echo hi"}],  # a string: no implicit shell
               [{"id": "a", "needs": ["zzz"], "run": ["true"]}],
               [{"id": "a", "run": ["true"]}, {"id": "a", "run": ["true"]}],
               [{"id": "a", "kind": "deploy", "run": ["true"]}],
               [{"id": "a", "run": ["true"], "bogus": 1}],
               [{"id": "a", "kind": "read", "run": ["true"], "until": {"max_s": 1}}],
               [])
        for steps in bad:
            rc, out = self.run_chain(self.chain(steps))
            self.assertEqual(rc, 2, steps)
            self.assertIn("INVALID", out)
        rc, out = self.run_chain(self.chain(None, toml="not [valid"))
        self.assertEqual(rc, 2)

    @unittest.skipUnless(os.path.isdir(os.path.join(BIN, "..", "agents", "chains")), "private repo file absent in public export")
    def test_shipped_recipes_parse(self):
        import glob
        found = glob.glob(os.path.join(BIN, "..", "agents", "chains", "*.toml"))
        self.assertTrue(found)
        for p in found:
            self.assertTrue(R.load_chain(p)["steps"], p)

    def test_toml_recipe(self):
        p = self.chain(None, name="tt", toml='[chain]\nname = "tt"\n[[step]]\nid = "a"\nrun = ["true"]\n'
                                             '[[step]]\nid = "b"\nkind = "read"\nneeds = ["a"]\nrun = ["true"]\n')
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 0)
        self.assertIn("CHAIN tt OK (2/2)", out)

    def test_verify_empty_fails_closed_via_quiet_pass(self):
        p = self.chain([{"id": "t", "kind": "verify", "run": [sys.executable, "-c", "print('Ran 0 tests')"]}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 1)
        self.assertIn("t EMPTY rc=5", out)

    def test_show_caps_output_behind_a_spill_handle(self):
        p = self.chain([{"id": "r", "show": True, "run": [sys.executable, "-c", "print('\\n'.join(map(str, range(3000))))"]}])
        rc, out = self.run_chain(p, cap=1000)
        self.assertEqual(rc, 0)
        self.assertLess(len(out), 1600)
        self.assertRegex(out, r"\[siso-spill [0-9a-f]{16} r ")

    def test_state_lives_in_git_dir_not_worktree(self):
        p = self.chain([{"id": "a", "run": ["true"]}])
        self.run_chain(p)
        self.assertTrue(os.path.isfile(os.path.join(self.root, ".git", "siso-chain", "t.json")))
        wt = os.path.join(self.tmp, "wt")
        subprocess.run(["git", "-C", self.root, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q",
                        "--allow-empty", "-m", "x"], check=True)
        subprocess.run(["git", "-C", self.root, "worktree", "add", "-q", wt], check=True)
        R.run_chain(p, wt, out=io.StringIO())
        self.assertFalse(os.path.exists(os.path.join(wt, ".siso-chain")))
        self.assertEqual(subprocess.run(["git", "-C", wt, "status", "--porcelain"], capture_output=True,
                                        text=True).stdout, "")


class Resume(Base):
    def test_resume_skips_passed_and_reruns_failed(self):
        flag = os.path.join(self.tmp, "flag")
        second = [sys.executable, "-c", f"import os; open({self.calls!r},'a').write('b\\n'); "
                                        f"raise SystemExit(0 if os.path.exists({flag!r}) else 1)"]
        p = self.chain([{"id": "a", "run": self.touch_cmd("a")}, {"id": "b", "run": second}])
        self.assertEqual(self.run_chain(p)[0], 1)
        open(flag, "w").close()
        rc, out = self.run_chain(p, resume=True)
        self.assertEqual(rc, 0)
        self.assertIn("a CACHED", out)
        self.assertEqual(self.ran(), ["a", "b", "b"])

    def test_input_change_invalidates_cache(self):
        src = os.path.join(self.root, "x.txt")
        write(src, "1")
        p = self.chain([{"id": "a", "inputs": ["*.txt"], "run": self.touch_cmd("a")}])
        self.run_chain(p)
        self.assertIn("a CACHED", self.run_chain(p, resume=True)[1])
        write(src, "2")
        self.assertIn("a PASS", self.run_chain(p, resume=True)[1])

    def test_crashed_side_effect_refuses_blind_retry(self):
        p = self.chain([{"id": "push", "kind": "remote", "run": self.touch_cmd("push")}])
        sp = R.state_file(self.root, "t")
        key = R.step_key(R.load_chain(p)["steps"][0], self.root, R.head(self.root))
        R.save(sp, {"chain": "t", "steps": {"push": {"key": key, "verdict": "STARTED"}}})
        rc, out = self.run_chain(p, resume=True)
        self.assertEqual(rc, 2)
        self.assertIn("push UNKNOWN", out)
        self.assertIn("INCOMPLETE at push", out)
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.run_chain(p, resume=True, force=("push",))[0], 0)
        self.assertEqual(self.run_chain(p, force=("nope",))[0], 2)

    def test_wait_until(self):
        flag = os.path.join(self.tmp, "ready")
        poll = [sys.executable, "-c", f"import sys; open({flag!r},'a').write('x'); "
                                      f"sys.exit(0 if len(open({flag!r}).read())>=3 else 1)"]
        p = self.chain([{"id": "ci", "kind": "wait", "run": poll, "until": {"every_s": 0, "max_s": 30}}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.strip().splitlines()), 2)
        never = [sys.executable, "-c", "raise SystemExit(4)"]
        p = self.chain([{"id": "ci", "kind": "wait", "run": never, "until": {"every_s": 0, "max_s": 0}}])
        rc, out = self.run_chain(p)
        self.assertEqual(rc, 1)
        self.assertIn("ci FAIL rc=4", out)


class Batch(Base):
    def batch(self, argv, **kw):
        out = io.StringIO()
        rc = R.run_batch(argv, self.root, out=out, **kw)
        return rc, out.getvalue()

    def test_many_reads_one_call_capped_with_exact_handle(self):
        big = [sys.executable, "-c", "print('\\n'.join('row %d' % i for i in range(4000)))"]
        rc, out = self.batch(["git", "-C", self.root, "status", "--short", ":::", *big], cap=500)
        self.assertEqual(rc, 0)
        self.assertIn("== 1 git rc=0", out)
        self.assertIn("(capped)", out)
        self.assertLess(len(out), 1200)
        self.assertTrue(out.rstrip().endswith("BATCH OK (2 steps)"))
        h = out.split("[siso-spill ", 1)[1].split(" ", 1)[0]
        exact = subprocess.run(big, capture_output=True).stdout
        got = subprocess.run([os.path.join(BIN, "siso-spill"), "cat", h], capture_output=True,
                             env=clean_env(SISO_SPILL_DIR=self.spill)).stdout
        self.assertEqual(got, exact)

    def test_failure_stops_batch_names_step_and_keeps_error_in_full(self):
        noisy_fail = [sys.executable, "-c", "import sys; print('o\\n' * 3000); sys.stderr.write('boom\\n'); "
                                            "raise SystemExit(6)"]
        rc, out = self.batch(["true", ":::", *noisy_fail, ":::", "touch", os.path.join(self.tmp, "never")], cap=500)
        self.assertEqual(rc, 1)
        self.assertIn("== 2 python", out)
        self.assertIn("rc=6", out)
        self.assertEqual(out.count("o\n"), 3000)  # failure output is never capped
        self.assertIn("boom\n", out)
        self.assertIn("== 3 touch BLOCKED", out)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "never")))
        self.assertIn("BATCH FAIL at 2 (rc=6) (1/3 passed)", out)
        rc, out = self.batch(["false", ":::", "touch", os.path.join(self.tmp, "ran")], keep_going=True)
        self.assertEqual(rc, 1)
        self.assertTrue(os.path.exists(os.path.join(self.tmp, "ran")))

    def test_invalid_batch_exits_2(self):
        for argv in ([], ["true", ":::"], [":::", "true"]):
            self.assertEqual(self.batch(argv)[0], 2, argv)


class CLI(Base):
    """The real bin/siso-chain from an unrelated cwd, with no PYTHONPATH."""

    def cli(self, *args):
        cwd = tempfile.mkdtemp(dir=self.tmp)
        r = subprocess.run([CHAIN, *args], capture_output=True, text=True, cwd=cwd,
                           env=clean_env(SISO_SPILL_DIR=self.spill, PATH="/usr/bin:/bin", TMPDIR=self.tmp))
        return r.returncode, r.stdout, r.stderr

    def test_run_and_batch_from_unrelated_cwd(self):
        p = self.chain([{"id": "a", "run": ["true"]}, {"id": "b", "run": ["false"]}, {"id": "c", "run": ["true"]}])
        rc, out, err = self.cli("run", p, "--repo", self.root)
        self.assertEqual(rc, 1, err)
        self.assertIn("CHAIN t FAIL at b (rc=1) (1/3)", out)
        rc, out, err = self.cli("run", p, "--repo", self.root, "--json")
        self.assertEqual(json.loads(out)["failed_at"], "b")
        rc, out, err = self.cli("batch", "--cap", "600", "--", "echo", "hi", ":::", "ls", "/")
        self.assertEqual(rc, 0, err)
        self.assertIn("== 1 echo rc=0 3B\nhi\n", out)
        rc, out, err = self.cli("batch", "--json", "--", "true", ":::", "false")
        self.assertEqual((rc, json.loads(out)["failed_at"]), (1, 2))
        rc, out, err = self.cli("--help")
        self.assertEqual(rc, 0)
        self.assertIn("batch", out)


if __name__ == "__main__":
    unittest.main()
