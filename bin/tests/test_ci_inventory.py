"""bin/ci-run's test inventory (FD-47): every test file runs, runs nested in a suite that runs, or is listed with an
owner and a reason. Run: python3 -m unittest discover -s bin/tests -p 'test_ci_inventory.py'
A throwaway git repo holds one of each kind: a glob-wired unittest suite, a listed .sh suite, a
traced nested suite (and a nested-in-nested one), a host-only test and fixtures/helpers that are not tests. Proves: that
tree passes on and off CI; a newly added unwired test (anywhere, any naming, committed or not) fails; a new
bin/tests/test_*.py needs no inventory edit, but must run its tests when run by hand; stale, ownerless and untraceable entries fail; a full run gates on it; the
real repo's inventory passes."""
import importlib.machinery, importlib.util, io, json, os, re, subprocess, sys, tempfile, textwrap, unittest
from pathlib import Path

CI_RUN = Path(__file__).resolve().parent.parent / "ci-run"
ROOT = CI_RUN.parent.parent


def load():
    loader = importlib.machinery.SourceFileLoader("ci_run_inventory", str(CI_RUN))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


# An upper limit on elapsed time under 20 seconds: green on a quiet machine, red on a busy one, whatever the code does.
SHORT_LIMIT = re.compile(r"assert(?:Less|LessEqual)\(.*(?:monotonic\(\)|perf_counter\(\)|time\.time\(\)|elapsed|seconds'\]|_ms'\]).*?,\s*([\d.]+)(?:\s*,.*)?\)\s*(?:#.*)?$")


def times_the_machine(line):
    hit = SHORT_LIMIT.search(line)
    return bool(hit) and float(hit[1]) < (20_000 if "_ms" in line or "* 1000" in line else 20)


PASS = "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\nif __name__ == '__main__': unittest.main()\n"


class NoTestTimesTheMachine(unittest.TestCase):
    """22 Dec 2026: 15 suites went red on good code because the machine was busy. Check what happened, or count processor time
    (time.process_time, resource.getrusage); a limit that only catches a hang can be 20 seconds or more."""

    def test_no_short_limit_on_elapsed_time(self):
        tests = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*test_*.py", ":!bin/tests/test_ci_inventory.py"],
                               capture_output=True, text=True, check=True).stdout.split()
        bad = [f"{f}:{n}" for f in tests for n, line in enumerate((ROOT / f).read_text("utf-8", "replace").splitlines(), 1)
               if times_the_machine(line)]
        self.assertEqual([], bad)

    def test_the_check_tells_them_apart(self):
        for line in ("self.assertLess(time.monotonic() - t0, 5, out)", "self.assertLess(s2['elapsed_ms'], 1500)", "self.assertLess(nested_elapsed, 5.0, f'x')",
                     "self.assertLess((time.perf_counter() - t0) * 1000, 3000)   # generous", "self.assertLess(s['held_seconds'], 2)"):
            self.assertTrue(times_the_machine(line), line)
        for line in ("self.assertLess(time.monotonic() - t, 30)", "self.assertLess(time.process_time() - t, 2)", "self.assertLess(len(x), 5)",
                     "self.assertLess(time.monotonic(), end, 'waited too long')"):
            self.assertFalse(times_the_machine(line), line)


class Inventory(unittest.TestCase):
    def setUp(self):
        self.mod = load()
        self.mod.SH_SUITES = ["bin/tests/run-all.test.sh"]
        self.mod.NODE_SUITES, self.mod.PY_SCRIPTS = {}, []
        self.mod.EVAL_CMDS = []
        self.mod.ROWS_CMD = self.mod.SKILLS_CMD = [sys.executable, "-c", "pass"]
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name) / "repo"
        self.w("steps/repo-map/check_homes.py", "import sys\nassert sys.argv[1:] == ['--offline']\n")
        self.w("bin/tests/test_wired.py", PASS)
        self.w("bin/tests/run-all.test.sh", "#!/bin/bash\nnode --test lab/nested.test.mjs\n")
        self.w("lab/nested.test.mjs", "// runs lab/deeper.test.mjs too\nimport 'node:test'\n")
        self.w("lab/deeper.test.mjs", "import 'node:test'\n")
        self.w("bin/hw.test.sh", "#!/bin/bash\n# needs the real microphone\n")
        self.w("bin/tests/fixtures/test_planted.py", "raise SystemExit('fixture data, never a suite')\n")
        self.w("bin/tests/helperlib.py", "ANSWER = 42\n")   # imported module, no shebang: not a suite
        self.inv = {"schema": "siso.ci-inventory/1", "known_red": {},
                    "nested": {"lab/nested.test.mjs": {"by": "bin/tests/run-all.test.sh", "owner": "Lab owner",
                                                       "why": "run-all runs it"},
                               "lab/deeper.test.mjs": {"by": "lab/nested.test.mjs", "owner": "Lab owner",
                                                       "why": "nested runs it"}},
                    "host_only": {"bin/hw.test.sh": {"owner": "Voice owner", "needs": "a microphone",
                                                     "why": "records real audio"}},
                    "excluded": {}}
        self.save()
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "-C", str(self.root), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm",
                        "fixture"], check=True)

    def w(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(text))

    def save(self):
        self.w("bin/ci-inventory.json", json.dumps(self.inv, indent=1))

    def run_ci(self, *args, ci=False):
        out, cwd = io.StringIO(), os.getcwd()
        was = os.environ.pop("GITHUB_ACTIONS", None)
        if ci:
            os.environ["GITHUB_ACTIONS"] = "true"
        try:
            rc = self.mod.main(["--root", str(self.root), *args], out=out)
        finally:
            os.environ.pop("GITHUB_ACTIONS", None)
            if was is not None:
                os.environ["GITHUB_ACTIONS"] = was
            os.chdir(cwd)
        return rc, out.getvalue()

    def assertInventoryFails(self, needle):
        rc, out = self.run_ci("--inventory")
        self.assertEqual(rc, 1, out)
        self.assertIn(needle, out)
        self.assertIn("INVENTORY FAIL", out)

    def test_nested_and_host_only_pass_on_and_off_ci(self):
        for ci in (False, True):
            rc, out = self.run_ci("--inventory", ci=ci)
            self.assertEqual(rc, 0, out)
            self.assertIn("5 test files: 2 run here, 2 nested, 1 host-only, 0 excluded, 0 unwired", out)
            self.assertIn("nested    lab/deeper.test.mjs by lab/nested.test.mjs [Lab owner]", out)
            self.assertIn("host_only bin/hw.test.sh [Voice owner]", out)
            self.assertNotIn("fixtures", out)
            self.assertNotIn("helperlib", out)

    def test_a_new_unwired_test_fails_wherever_it_lands(self):
        for rel in ("tools/x/test_new.py", "bin/new.test.sh", "lab/other.test.ts", "bin/tests/smoke-new.sh",
                    "bin/thing_test.py"):
            with self.subTest(rel=rel):
                self.w(rel, "#!/bin/sh\n")   # uncommitted on purpose: a test being written counts already
                self.assertInventoryFails("UNWIRED test %s: nothing in ci-run runs it" % rel)
                (self.root / rel).unlink()
        rc, out = self.run_ci("--inventory")
        self.assertEqual(rc, 0, out)

    def test_a_new_bin_tests_unittest_suite_is_wired_by_the_glob(self):
        self.w("bin/tests/test_added_by_someone_else.py", PASS)
        rc, out = self.run_ci("--inventory")
        self.assertEqual(rc, 0, out)
        self.assertIn("0 unwired", out)

    def test_a_suite_that_runs_nothing_when_run_by_hand_fails(self):
        self.w("bin/tests/test_silent.py", PASS.replace("unittest.main()", ""))
        self.assertInventoryFails("bin/tests/test_silent.py: `python3 bin/tests/test_silent.py` runs no test and exits 0")

    def test_invalid_homes_block_ci(self):
        self.w("steps/repo-map/check_homes.py", "raise SystemExit(1)\n")
        rc, out = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 1, out)
        self.assertIn("FAILED: repository homes", out)
        self.assertIn("FAILED (1): homes", out)

    def test_a_full_run_gates_on_the_inventory(self):
        rc, out = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 0, out)
        self.w("tools/test_orphan.py", PASS)
        rc, out = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 1, out)
        self.assertIn("UNWIRED test tools/test_orphan.py", out)
        self.assertIn("FAILED: test inventory", out)
        self.assertIn("FAILED (1): inventory", out)
        self.assertTrue(out.rstrip().endswith("CI FAIL"))

    def test_stale_entries_fail(self):
        (self.root / "bin/hw.test.sh").unlink()
        self.assertInventoryFails("stale host_only entry bin/hw.test.sh: no such test file")
        self.w("bin/hw.test.sh", "#!/bin/bash\n")
        self.inv["excluded"]["bin/tests/test_wired.py"] = {"owner": "x", "why": "y"}
        self.save()
        self.assertInventoryFails("stale excluded entry bin/tests/test_wired.py: ci-run runs it")
        del self.inv["excluded"]["bin/tests/test_wired.py"]
        self.inv["known_red"]["test_gone.py"] = {"owner": "x", "why": "y", "failing": ["test_gone.T.test_x"]}
        self.save()
        self.assertInventoryFails("stale known_red entry test_gone.py")

    def test_ownerless_or_reasonless_entries_fail(self):
        self.inv["host_only"]["bin/hw.test.sh"]["owner"] = " "
        self.save()
        self.assertInventoryFails("host_only entry bin/hw.test.sh needs an owner and a why")
        self.inv["host_only"]["bin/hw.test.sh"] = {"owner": "Voice owner", "why": "audio"}
        self.save()
        self.assertInventoryFails("host_only entry bin/hw.test.sh needs `needs`")
        self.inv["host_only"]["bin/hw.test.sh"]["needs"] = "a microphone"
        self.inv["known_red"]["test_wired.py"] = {"owner": "CI owner", "why": "red", "failing": []}
        self.save()
        self.assertInventoryFails("known_red test_wired.py needs the exact failing cases")

    def test_nested_is_traced_not_trusted(self):
        # the runner does not name the file
        self.w("bin/tests/run-all.test.sh", "#!/bin/bash\nnode --test lab/something-else.test.mjs\n")
        self.assertInventoryFails("nested entry lab/nested.test.mjs: its runner bin/tests/run-all.test.sh never names it")
        # the runner itself runs nowhere (and so neither does what it runs)
        self.w("bin/tests/run-all.test.sh", "#!/bin/bash\nnode --test lab/nested.test.mjs\n")
        self.mod.SH_SUITES = []
        self.assertInventoryFails("nested entry lab/nested.test.mjs: its runner 'bin/tests/run-all.test.sh' does not run")

    def test_an_unreadable_inventory_fails_closed(self):
        self.w("bin/ci-inventory.json", "{not json")
        self.assertInventoryFails("bin/ci-inventory.json unreadable")

    def test_test_file_names(self):
        yes = ["bin/tests/test_a.py", "a/b.test.ts", "x/y_test.py", "lab/z.test.mjs", "bin/q-test.sh", "c/test_d.sh"]
        no = ["bin/tests/fixtures/test_a.py", "node_modules/p/a.test.js", "_archive/2026-01/x.test.ts", "bin/testing.py",
              "README.test.md", "bin/latest_tool.py"]
        for rel in yes + no:
            self.w(rel, "x\n")
        for rel in yes:
            self.assertTrue(self.mod.is_test_file(self.root, rel), rel)
        for rel in no:
            self.assertFalse(self.mod.is_test_file(self.root, rel), rel)

    def test_the_real_repo_inventory_passes(self):
        mod = load()
        out, cwd = io.StringIO(), os.getcwd()
        try:
            rc = mod.main(["--inventory", "--root", str(ROOT)], out=out)
        finally:
            os.chdir(cwd)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertIn("0 unwired", out.getvalue())


if __name__ == "__main__":
    unittest.main()
