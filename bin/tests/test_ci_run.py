"""bin/ci-run: parallel longest-first runner, inventory/known-red gating, and reusing a pass while nothing it read has changed.
Run: python3 -m unittest discover -s bin/tests -p 'test_ci_run.py'
"""
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch

CI_RUN = Path(__file__).resolve().parent.parent / "ci-run"
linux = unittest.skipUnless(sys.platform == "linux", "bin/ftrace.c follows programs on Linux only")


def load():
    loader = importlib.machinery.SourceFileLoader("ci_run", str(CI_RUN))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


SLEEP_SUITE = '''
import os, tempfile, time, unittest
class T(unittest.TestCase):
    def test_it(self):
        d = tempfile.gettempdir()
        probe = os.path.join(d, "probe")
        self.assertFalse(os.path.exists(probe), "another suite shares this TMPDIR")
        open(probe, "w").write("x")
        with open(os.environ["CI_RUN_PROBE"], "a") as fh:
            fh.write(d + "\\n")
        # Told to meet the other suite, it waits until that one has started too: they only meet when they run side by side.
        end = time.monotonic() + 120
        while os.environ.get("CI_RUN_MEET") and len(open(os.environ["CI_RUN_PROBE"]).read().split()) < 2:
            self.assertLess(time.monotonic(), end, "the other suite never started")
            time.sleep(0.05)
        time.sleep(float(os.environ.get("CI_RUN_SLEEP", "0")))
'''


def w(root: Path, rel: str, text: str):
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    end = "\nif __name__ == '__main__': unittest.main()\n" if "/tests/test_" in rel else ""
    p.write_text(textwrap.dedent(text).lstrip() + end)


def git_commit(root: Path, msg: str = "fixture"):
    g = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(g + ["add", "-A"], check=True, capture_output=True)
    subprocess.run(g + ["commit", "-q", "--no-verify", "-m", msg], check=True, capture_output=True)


class CiRunTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpl_td = tempfile.TemporaryDirectory()
        cls._tmpl = Path(cls._tmpl_td.name) / "repo"
        r = cls._tmpl
        inv = {"schema": "siso.ci-inventory/1", "known_red": {
            "test_red.py": {"owner": "CI owner", "why": "fixture", "failing": ["test_red.T.test_x"]},
            "test_fixed.py": {"owner": "CI owner", "why": "fixture", "failing": ["test_fixed.T.test_x"]},
        }}
        w(r, "bin/ci-inventory.json", json.dumps(inv))
        w(r, "bin/check-rows.py", "print('rows ok')\n")
        w(r, "factory/DECISIONS.md", "# Decisions\n")
        w(r, "steps/repo-map/check_homes.py", "import sys\nassert sys.argv[1:] == ['--offline']\n")
        w(r, "tools/evals/siso-eval.py", "print('eval ok')\n")
        w(r, "bin/tests/test_slow_a.py", SLEEP_SUITE)
        w(r, "bin/tests/test_slow_b.py", SLEEP_SUITE)
        w(r, "bin/tests/test_red.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('red')\n")
        w(r, "bin/tests/test_fixed.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        w(r, "bin/tests/test_dep.py", '''
            import os, subprocess, sys, unittest
            HERE = os.path.dirname(os.path.abspath(__file__))
            SCRIPT = os.path.join(HERE, '..', 'tool.py')
            class T(unittest.TestCase):
                def test_x(self):
                    out = subprocess.run([sys.executable, SCRIPT], capture_output=True, text=True)
                    self.assertEqual(out.stdout.strip(), "42", out.stderr)
            ''')
        w(r, "bin/tool.py", "import sys, os\nsys.path.insert(0, os.path.dirname(__file__))\nimport helperlib\nprint(helperlib.ANSWER)\n")
        w(r, "bin/helperlib.py", "ANSWER = 42\n")
        subprocess.run(["git", "init", "-q", str(r)], check=True, capture_output=True)
        git_commit(r)
        # ci-run builds bin/ftrace.c with gcc into its cache folder, and every test starts a new folder: build it once here
        # and put a copy in each. If this build fails, each test builds its own as before.
        built = Path(cls._tmpl_td.name) / "tracer"
        built.mkdir()
        cls._tracer = load().tracer(built)

    @classmethod
    def tearDownClass(cls):
        cls._tmpl_td.cleanup()

    def setUp(self):
        self.mod = load()
        self.mod.SH_SUITES = []
        self.mod.SLOW_HINTS = ["test_slow_b.py"]
        self.mod.NODE_SUITES = {}
        self.mod.PY_SCRIPTS = []
        self.td = Path(tempfile.mkdtemp())
        self.root = self.td / "repo"
        shutil.copytree(self._tmpl, self.root)
        self.probe = self.td / "probe.txt"
        self.parent_tmp = self.td / "tmp"
        self.parent_tmp.mkdir()
        self.cache = self.td / "cache"
        if self._tracer:
            self.cache.mkdir()
            shutil.copy2(self._tracer, self.cache)
        self.env = {"CI_RUN_PROBE": str(self.probe), "TMPDIR": str(self.parent_tmp),
                    "SISO_OVERLAY": str(self.root)}   # the fixture's own, whatever this run was started with
        self.cwd = os.getcwd()

    def tearDown(self):
        os.chdir(self.cwd)
        shutil.rmtree(self.td, ignore_errors=True)

    def known_red(self, **pins):
        inv = {"schema": "siso.ci-inventory/1", "known_red": {
            "test_%s.py" % k: {"owner": "CI owner", "why": "fixture", "failing": v} for k, v in pins.items()}}
        w(self.root, "bin/ci-inventory.json", json.dumps(inv))

    def run_ci(self, *args, extra_env=None):
        merged = dict(self.env, **(extra_env or {}))
        old = {k: os.environ.get(k) for k in list(merged) + ["GITHUB_ACTIONS"]}
        os.environ.update(merged)
        os.environ.pop("GITHUB_ACTIONS", None)
        tempfile.tempdir = None
        out = io.StringIO()
        t0 = time.monotonic()
        try:
            rc = self.mod.main(["--root", str(self.root), *args], out=out)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            tempfile.tempdir = None
            os.chdir(self.cwd)
        return rc, out.getvalue(), time.monotonic() - t0

    @staticmethod
    def verdicts(text):
        res, cur = {}, None
        for line in text.splitlines():
            m = re.match(r"== (.*)", line)
            if m:
                cur = m.group(1)
                res[cur] = [False, False]
            elif cur and line.startswith("FAILED: "):
                res[cur][0] = True
            elif cur and line.startswith("passed before, and none of the "):
                res[cur][1] = True
        summary = [line for line in text.splitlines()
                   if line.startswith(("KNOWN RED", "  test_", "NEW FAILURE", "NOW GREEN", "NOW PASSING", "CI PASS", "CI FAIL"))]
        return {k: v[0] for k, v in res.items()}, {k for k, v in res.items() if v[1]}, summary

    def test_job_override_precedence(self):
        with patch.dict(os.environ, SISO_CI_JOBS="6"), patch.object(self.mod, "worker_count", return_value=1) as count:
            for args, expected in [([], 6), (["-j", "3"], 3)]:
                self.run_ci("--inventory", *args)
                count.assert_called_with(expected)

    def test_worker_limits(self):
        with patch.object(os, "process_cpu_count", return_value=12, create=True), patch.object(Path, "read_text") as read:
            read.side_effect = FileNotFoundError
            self.assertEqual(self.mod.worker_count(None), 8)
            read.side_effect = None
            read.return_value = "MemTotal: 3000000 kB\nMemAvailable: 2700000 kB"
            self.assertEqual(self.mod.worker_count(8), 2)
            read.return_value = "MemTotal: 8000000 kB\nMemAvailable: 2500000 kB"
            self.assertEqual(self.mod.worker_count(None), 2)
            self.assertEqual(self.mod.worker_count(1), 1)
            read.return_value = "MemTotal: 8000000 kB\nMemAvailable: 900000 kB"
            self.assertEqual(self.mod.worker_count(8), 1)

    def test_known_red_and_now_green_fail_the_run(self):
        rc, out, _ = self.run_ci("--jobs", "4")
        self.assertEqual(rc, 1, out)
        self.assertIn("KNOWN RED (red on main, pinned cases not gating):\n  test_red.py [CI owner]: test_red.T.test_x\n", out)
        self.assertIn("NOW GREEN but still in known_red: test_fixed.py -- delete from known_red in bin/ci-inventory.json", out)
        self.assertTrue(out.rstrip().endswith("CI FAIL"), out[-300:])
        self.known_red(red=["test_red.T.test_x"])
        rc, out, _ = self.run_ci("--jobs", "4")
        self.assertEqual(rc, 0, out)
        self.assertIn("  test_red.py [CI owner]: test_red.T.test_x\n", out)
        self.assertNotIn("NEW FAILURE", out)
        self.assertTrue(out.rstrip().endswith("CI PASS"))

    def test_one_more_failure_in_a_known_red_suite_fails_and_old_ones_are_reported_apart(self):
        self.known_red(red=["test_red.T.test_x"])
        w(self.root, "bin/tests/test_red.py", "import unittest\nclass T(unittest.TestCase):\n"
          "    def test_x(self): self.fail('red')\n    def test_y(self): self.fail('newly broken')\n")
        for jobs in ("1", "4"):
            rc, out, _ = self.run_ci("--jobs", jobs)
            self.assertEqual(rc, 1, out)
            self.assertIn("NEW FAILURE in known-red test_red.py (gating; the pinned list never grows): test_red.T.test_y\n", out)
            self.assertIn("  test_red.py [CI owner]: test_red.T.test_x\n", out)
            self.assertIn("FAILED (1): test_red.py (new failure)", out)
            self.assertTrue(out.rstrip().endswith("CI FAIL"))

    def test_known_red_import_error_or_unreadable_crash_is_never_the_old_red(self):
        self.known_red(red=["test_red.T.test_x"])
        w(self.root, "bin/tests/test_red.py", "import no_such_module_ci_run\n")
        rc, out, _ = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"NEW FAILURE in known-red test_red.py .*unittest\.loader\._FailedTest\.test_red")
        self.assertIn("NOW PASSING but still pinned in known-red test_red.py: test_red.T.test_x", out)
        w(self.root, "bin/tests/test_red.py", "import os\nos._exit(3)\n")
        rc, out, _ = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 1, out)
        self.assertIn("<test_red.py exited non-zero with no FAIL/ERROR case in its output>", out)

    def test_a_pinned_case_that_passes_must_be_unpinned(self):
        self.known_red(red=["test_red.T.test_x", "test_red.T.test_gone"])
        rc, out, _ = self.run_ci("--jobs", "2")
        self.assertEqual(rc, 1, out)
        self.assertIn("NOW PASSING but still pinned in known-red test_red.py: test_red.T.test_gone -- delete from its "
                      "`failing` list in bin/ci-inventory.json", out)
        self.assertNotIn("NEW FAILURE", out)

    def test_failing_cases_reads_every_unittest_header_shape(self):
        text = textwrap.dedent("""\
            FAIL: test_a (mod.C.test_a)
            ERROR: test_b (mod.C)
            FAIL: test_c (mod.C.test_c) [two]
            FAIL: test_c (mod.C.test_c) (n=2)
            ERROR: setUpClass (mod.D)
            UNEXPECTED SUCCESS: test_d (mod.C.test_d)
            not a header: FAIL: test_e (mod.C.test_e)
            """)
        self.assertEqual(self.mod.failing_cases(text), {
            "mod.C.test_a", "mod.C.test_b", "mod.C.test_c [two]", "mod.C.test_c (n=2)",
            "mod.D.setUpClass", "mod.C.test_d"})

    def test_real_inventory_pins_are_exact_and_owned(self):
        inv = self.mod.load_inventory(CI_RUN.parent.parent)
        for suite, e in inv["known_red"].items():
            self.assertTrue((CI_RUN.parent / "tests" / suite).is_file(), suite)
            self.assertTrue(e["owner"].strip() and e["why"].strip(), suite)
            self.assertTrue(e["failing"], suite)
            for case in e["failing"]:
                self.assertRegex(case, r"^%s\.\w+\.\w+( .+)?$" % re.escape(suite[:-3]))

    def write_inventory(self, rel, **kinds):
        w(self.root, rel, json.dumps({"schema": "siso.ci-inventory/1", **kinds}))

    def two_inventories(self):
        """The same two files in both checkouts below: a public list, and beside it the private one."""
        portable = {"tools/x/test_x.py": {"by": "bin/tests/test_x_runner.py", "owner": "X owner", "why": "fixture"}}
        private = {"files/desk/test_desk.py": {"owner": "Desk owner", "needs": "a desk", "why": "fixture"}}
        w(self.root, "tools/x/test_x.py", "import unittest\n")
        w(self.root, "bin/tests/test_x_runner.py", "import unittest\nRUNS = 'tools/x/test_x.py'\n")
        w(self.root, "files/desk/test_desk.py", "import unittest\n")
        self.write_inventory("bin/ci-inventory.json", nested=portable)
        self.write_inventory("factory/overlay/ci-inventory.json", host_only=private)
        return portable, private

    def test_a_public_checkout_has_only_the_portable_entries_and_no_rows_job(self):
        portable, _ = self.two_inventories()
        shutil.rmtree(self.root / "factory")
        shutil.rmtree(self.root / "files")
        self.assertTrue((self.root / "bin/check-rows.py").is_file())
        env = {k: v for k, v in os.environ.items() if k != "SISO_OVERLAY"}
        for overlay in ({"SISO_OVERLAY": "0"}, {"SISO_OVERLAY": ""}, {}):
            with self.subTest(overlay), patch.dict(os.environ, {**env, **overlay}, clear=True):
                inv = self.mod.load_inventory(self.root)
                self.assertEqual(inv, {"known_red": {}, "nested": portable, "host_only": {}, "excluded": {}})
                self.assertNotIn("rows", [j.key for j in self.mod.plan(self.root, inv)])
        # The program itself, from the public copy: with no private list its own suites are the portable ones only.
        for rel in ("ci-run", "ci-suite", "ci-gitconfig"):
            shutil.copy2(CI_RUN.with_name(rel), self.root / "bin" / rel)
        shutil.copytree(CI_RUN.parents[1] / "tools/control_plane", self.root / "tools/control_plane",
                        ignore=shutil.ignore_patterns("__pycache__", "test*"))
        with patch.dict(os.environ, SISO_OVERLAY="0"):
            public = load()
        missing = {"bin/siso-map.test.mjs", "bin/tests/ci-smoke-seat-route.sh"}
        (self.root / "tools/evals/siso-eval.py").unlink()
        for rel in [*public.SH_SUITES, *public.NODE_SUITES, *public.PY_SCRIPTS]:
            if rel in missing:
                continue
            self.assertFalse(rel.startswith(("factory/", "files/", "lab/", "bin/mini-")), rel)
            w(self.root, rel, "# a stand-in for the suite of this name\n")
        keys = {job.key for job in public.plan(self.root)}
        self.assertTrue(keys.isdisjoint(missing | {"eval0", "eval1"}))
        p = subprocess.run([str(self.root / "bin/ci-run"), "--inventory"], capture_output=True, text=True, timeout=60,
                           env={**env, "SISO_OVERLAY": "0", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("1 nested, 0 host-only, 0 excluded, 0 unwired", p.stdout)
        self.assertTrue(p.stdout.endswith("INVENTORY PASS\n"), p.stdout)

    def test_a_private_checkout_adds_the_overlay_entries_and_holds_them_to_the_same_rules(self):
        portable, private = self.two_inventories()
        with patch.dict(os.environ):
            os.environ.pop("SISO_OVERLAY", None)   # found because the checkout has a factory/
            inv = self.mod.load_inventory(self.root)
        self.assertEqual(inv, {"known_red": {}, "nested": portable, "host_only": private, "excluded": {}})
        self.assertIn("rows", [j.key for j in self.mod.plan(self.root, inv)])
        rc, out, _ = self.run_ci("--inventory")
        self.assertEqual(rc, 0, out)
        self.assertIn("1 nested, 1 host-only, 0 excluded, 0 unwired", out)
        for overlay, kinds, wrong in (
                ({"SISO_OVERLAY": "0"}, {"host_only": private}, "UNWIRED test files/desk/test_desk.py"),
                ({}, {"host_only": {**private, "files/desk/test_gone.py": private["files/desk/test_desk.py"]}},
                 "stale host_only entry files/desk/test_gone.py"),
                ({}, {"host_only": private, "nested": portable},
                 "factory/overlay/ci-inventory.json: nested already in bin/ci-inventory.json: tools/x/test_x.py"),
                ({}, {"host_only": {**private, **portable}}, "tools/x/test_x.py is listed twice (nested and host_only)"),
                ({}, {"host_only": private, "known_red": {"test_none.py": {"owner": "o", "why": "w", "failing": ["x"]}}},
                 "stale known_red entry test_none.py"),
                ({}, {"host_only": []}, "factory/overlay/ci-inventory.json: host_only must be an object"),
                ({}, {"schema": None}, "factory/overlay/ci-inventory.json: schema is not siso.ci-inventory/1"),
                ({}, {"schema": "other/1"}, "factory/overlay/ci-inventory.json: schema is not siso.ci-inventory/1")):
            with self.subTest(wrong):
                self.write_inventory("factory/overlay/ci-inventory.json", **{k: v for k, v in kinds.items() if k != "schema"})
                if "schema" in kinds:
                    w(self.root, "factory/overlay/ci-inventory.json", json.dumps(kinds))
                rc, out, _ = self.run_ci("--inventory", extra_env=overlay)
                self.assertEqual(rc, 1, out)
                self.assertIn(wrong, out)

    def test_a_test_file_that_runs_nothing_by_hand_is_refused_and_git_starts_no_tidy_up(self):
        quiet = self.root / "bin/tests/test_quiet.py"
        quiet.write_text("import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('never seen')\n")
        self.assertEqual(subprocess.run([sys.executable, str(quiet)]).returncode, 0)
        tidy = self.suite("tidy", "f = lambda *a: subprocess.run(['git', *a], cwd=ROOT, capture_output=True, text=True).stdout.strip(); "
                          "self.assertEqual([f('config', 'maintenance.auto'), f('-c', 'maintenance.auto=true', 'config', 'maintenance.auto')], ['false', 'true'])")
        out = self.run_ci("--jobs", "4")[1]
        self.assertIn("bin/tests/test_quiet.py: `python3 bin/tests/test_quiet.py` runs no test", out)
        self.assertIs(self.verdicts(out)[0][tidy], False, out)

    def test_a_gating_failure_fails_and_is_named(self):
        w(self.root, "bin/tests/test_boom.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('boom')\n")
        self.known_red(red=["test_red.T.test_x"])
        rc, out, _ = self.run_ci("--jobs", "3")
        self.assertEqual(rc, 1)
        self.assertIn("FAILED: test_boom.py", out)
        self.assertIn("AssertionError: boom", out)
        self.assertRegex(out, r"wall [\d.]+s, processor \d+s, jobs 3, ")

    def test_suites_run_side_by_side_each_with_its_own_tmpdir(self):
        rc1, out1, _ = self.run_ci("--jobs", "1")
        dirs1 = self.probe.read_text().split()
        self.probe.unlink()
        self.mod.worker_count = lambda n: n  # also on a machine with little memory left
        rc4, out4, _ = self.run_ci("--jobs", "4", extra_env={"CI_RUN_MEET": "1"})
        dirs4 = self.probe.read_text().split()
        self.assertEqual((rc1, rc4), (1, 1))
        for dirs in (dirs1, dirs4):
            self.assertEqual(len(dirs), 2)
            self.assertNotEqual(dirs[0], dirs[1])
            for d in dirs:
                self.assertEqual(Path(d).parent.resolve(), self.parent_tmp.resolve())
                self.assertFalse(Path(d).exists())
        v1, _, s1 = self.verdicts(out1)
        v4, _, s4 = self.verdicts(out4)
        self.assertEqual(list(v1), list(v4))
        self.assertEqual((v1, s1), (v4, s4))

    def test_a_cancelled_job_stops_the_run(self):
        """22 Dec: GitHub cancelled a run by killing the shell above it, and ci-run kept the worker busy for 36 more minutes."""
        env = dict(os.environ, **self.env, CI_RUN_SLEEP="60", GITHUB_ACTIONS="true")
        shell = subprocess.Popen(["sh", "-c", '"$@"; exit $?', "sh", sys.executable, str(CI_RUN), "--root", str(self.root), "--jobs", "4"],
                                 env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            until = time.monotonic() + 30
            while not (self.probe.exists() and len(self.probe.read_text().split()) == 2):
                self.assertLess(time.monotonic(), until, "the two slow suites never started")
                time.sleep(0.05)
            t0 = time.monotonic()
        finally:
            shell.kill()
        out = shell.communicate(timeout=90)[0]   # ends when ci-run, the last holder of the pipe, is gone
        self.assertLess(time.monotonic() - t0, 30, out)
        self.assertIn("ci-run: interrupted", out)
        self.assertEqual(list(self.parent_tmp.iterdir()), [], "a stopped suite left its folder behind")

    def test_a_suite_that_hangs_is_stopped_and_named_with_all_it_started(self):
        self.suite("hangs", "print('here', flush=True); subprocess.run(['sleep', '47.11'])")
        with patch.object(self.mod, "SUITE_LIMIT", 2):
            rc, out, _ = self.run_ci("--jobs", "4")
        self.assertEqual(rc, 1, out)
        self.assertIn("ci-run: stopped test_hangs.py: still running after 2 seconds, so it hangs", out)
        self.assertNotIn("sleep 47.11", subprocess.run(["ps", "-Ao", "args="], capture_output=True, text=True).stdout)

    def test_longest_first(self):
        jobs = self.mod.plan(self.root)
        order = [j.key for j in self.mod.start_order(jobs)]
        self.assertEqual(order[0], "test_slow_b.py")
        self.assertEqual([j.key for j in jobs][:2], ["inventory", "rows"])

    def cached(self, *args):
        """Suites whose earlier pass was reused, after checking the run's own verdicts."""
        return self.verdicts(self.run_ci("--jobs", "4", "--cache-dir", str(self.cache), *args)[1])[1]

    def suite(self, name, body):
        w(self.root, "bin/tests/test_%s.py" % name, "import os, socket, subprocess, unittest\nROOT = %r\nclass T(unittest.TestCase):\n"
          "    def test_x(self):\n        %s\n" % (str(self.root.resolve()), body))
        return "unittest test_%s.py" % name

    @linux
    def test_a_pass_is_reused_with_the_same_verdict(self):
        rc0, cold, _ = self.run_ci("--jobs", "1")
        rc1, first, _ = self.run_ci("--jobs", "4", "--cache-dir", str(self.cache))
        rc2, warm, _ = self.run_ci("--jobs", "4", "--cache-dir", str(self.cache))
        self.assertEqual({rc0, rc1, rc2}, {1})
        v0, _, s0 = self.verdicts(cold)
        v1, c1, s1 = self.verdicts(first)
        v2, c2, s2 = self.verdicts(warm)
        self.assertEqual((v0, s0), (v1, s1))
        self.assertEqual((v0, s0), (v2, s2))
        self.assertEqual(c1, set())
        self.assertIn("unittest test_dep.py", c2)
        for never in ("test_fixed.py", "test_red.py", "test_slow_a.py"):   # known red twice, and one that writes outside its own folder
            self.assertNotIn("unittest " + never, c2)
        self.assertRegex(warm, r"runs every time: test_slow_a.py [\d.]+s, writes outside its own temp folder: ")

    @linux
    def test_an_edit_reruns_only_what_read_that_file(self):
        other = self.suite("other", "self.assertTrue(open(ROOT + '/bin/check-rows.py').read())")
        self.cached()
        self.suite("new", "pass")
        (self.root / "bin/helperlib.py").write_text("ANSWER = 41\n")
        rc, out, _ = self.run_ci("--jobs", "4", "--cache-dir", str(self.cache))
        self.assertEqual(rc, 1)
        self.assertIn("FAILED: test_dep.py", out)
        self.assertIn(other, self.verdicts(out)[1])
        self.assertNotIn("unittest test_dep.py", self.verdicts(out)[1])
        (self.root / "bin/helperlib.py").write_text("ANSWER = 40 + 2\n")
        self.assertNotIn("unittest test_dep.py", self.cached())
        (self.root / "bin/helperlib.py").write_text("ANSWER = 42\n")   # two pull requests taking turns: both passes are kept
        self.assertIn("unittest test_dep.py", self.cached())

    @linux
    def test_absent_files_listings_and_the_run_bit_count_as_read(self):
        absent = self.suite("absent", "os.path.exists(ROOT + '/opt.txt')")
        listing = self.suite("listing", "os.listdir(ROOT + '/steps')")
        runs = self.suite("runs", "os.access(ROOT + '/bin/tool.py', os.X_OK)")
        self.cached()
        self.assertLessEqual({absent, listing, runs}, self.cached())
        w(self.root, "steps/new.txt", "")
        self.assertEqual({absent, listing, runs} & self.cached(), {absent, runs})
        w(self.root, "opt.txt", "")
        self.assertEqual({absent, listing, runs} & self.cached(), {listing, runs})
        (self.root / "bin/tool.py").chmod(0o755)
        self.assertEqual({absent, listing, runs} & self.cached(), {absent, listing})

    @linux
    def test_network_and_git_history_are_never_reused_but_its_own_server_and_temp_folder_are(self):
        net = self.suite("net", "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).connect(('192.0.2.1', 9))")
        git = self.suite("git", "subprocess.run(['git', '-C', ROOT, 'log', '-1'], check=True, capture_output=True)")
        mine = self.suite("mine", "open(os.environ['TMPDIR'] + '/scratch', 'w').write('x')")
        own = self.suite("own", "s = socket.create_server(('127.0.0.1', 0)); socket.create_connection(s.getsockname()).close()")
        tracked = self.suite("tracked", "subprocess.run(['git', '-C', ROOT, 'ls-files'], check=True, capture_output=True)")
        self.cached()
        self.assertEqual({net, git, own, mine, tracked} & self.cached(), {own, mine, tracked})
        git_commit(self.root)
        self.assertEqual({net, git, own, mine, tracked} & self.cached(), {own, mine})

    @linux
    def test_what_leaves_no_mark_outside_is_reused(self):
        """22 Dec: these four reran a dozen suites on every pull request."""
        there = self.suite("there", "os.makedirs(ROOT + '/steps', exist_ok=True)")
        made = self.suite("made", "os.makedirs(ROOT + '/made', exist_ok=True)\n        os.rmdir(ROOT + '/made')")
        broken = self.suite("broken", "open(os.environ['TMPDIR'] + '/a\\nb', 'w').close()")
        look = self.suite("look", "os.path.exists(ROOT + '/a\\nb')")
        host = self.suite("host", "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).connect(('169.254.169.254', 80))")
        uv = self.suite("uv", "open(os.environ['UV_CACHE_DIR'] + '/wheel', 'w').close()")
        (self.td / "uv").mkdir()
        self.env["UV_CACHE_DIR"] = str(self.td / "uv")
        self.cached()
        self.assertEqual({there, made, broken, look, host, uv} & self.cached(), {there, broken, host, uv})

    @linux
    def test_a_program_whose_parent_is_gone_and_a_path_of_nothing_are_followed(self):
        w(self.root, "opt.txt", "")
        orphan = self.suite("orphan", "subprocess.run(['sh', '-c', '(sleep 0.2; cat %s/opt.txt; touch %s/gone) & exit 0' % (ROOT, os.environ['TMPDIR'])])\n"
                            "        while not os.path.exists(os.environ['TMPDIR'] + '/gone'): pass")
        nothing = self.suite("nothing", "__import__('ctypes').CDLL(None).access(None, 0)")   # what rg does to see whether a call exists
        self.cached()
        self.assertLessEqual({orphan, nothing}, self.cached())
        w(self.root, "opt.txt", "x")
        self.assertEqual({orphan, nothing} & self.cached(), {nothing})

    @linux
    def test_a_signal_at_the_wrong_moment_does_not_stop_the_tracer(self):
        """22 Dec: Linux answers POLLERR when a signal comes while it waits to look. The tracer took that for the end, stopped
        listening, and held main's test machine for 18 minutes. Here every third look is answered that way."""
        w(self.root, "flaky.h", """#define _GNU_SOURCE
            #include <poll.h>
            #include <signal.h>
            static int flaky(struct pollfd *on, nfds_t n, const struct timespec *t, const sigset_t *m) {
              static int looks;
              if (on->fd >= 0 && ++looks % 3 == 0) { on->revents = POLLERR; return 1; }
              return ppoll(on, n, t, m);
            }
            #define ppoll flaky
            """)
        tracer, trace = self.root / "tracer", self.root / "trace"
        subprocess.run(["cc", "-include", str(self.root / "flaky.h"), "-o", str(tracer), str(CI_RUN.with_name("ftrace.c"))], check=True)
        reads = "for i in range(50): open('/dev/null').close()\nopen(%r).close()" % str(self.root / "flaky.h")
        done = subprocess.run([str(tracer), str(trace), sys.executable, "-c", reads], timeout=20)
        self.assertEqual(done.returncode, 0)
        self.assertIn("%s\n" % (self.root / "flaky.h"), trace.read_text())   # what came after the signals was still recorded

    @linux
    def test_another_runner_reuses_the_pass_until_its_own_files_differ(self):
        """22 Dec: four runners on one box, each with its own passes. A pull request reran 52 suites that main had just passed."""
        note = self.suite("note", "open(os.path.expanduser('~/note')).read()")
        t = self.root / "bin/tests/test_note.py"
        t.write_text(t.read_text().replace(str(self.root.resolve()), "x"))   # the same bytes in both checkouts
        homes = [self.td / "h1", self.td / "h2"]
        for h in homes:
            w(h, "note", "same")
            shutil.copytree(self.root, h / "work/repo")
        def as_runner(i):
            self.root = homes[i] / "work/repo"
            with patch.object(self.mod.os, "getuid", return_value=4000 + i):
                return self.verdicts(self.run_ci("--jobs", "4", "--cache-dir", str(self.cache), extra_env={"HOME": str(homes[i])})[1])[1]
        self.assertEqual(as_runner(0), set())
        first = {f: f.read_bytes() for f in self.cache.glob("*.4000.json")}
        self.assertLessEqual({note, "unittest test_dep.py"}, as_runner(1))
        w(homes[1], "note", "different")
        self.assertEqual({note, "unittest test_dep.py"} & as_runner(1), {"unittest test_dep.py"})
        self.assertEqual({f: f.read_bytes() for f in self.cache.glob("*.4000.json")}, first, "a runner writes only its own file")
        self.assertTrue(list(self.cache.glob("*.4001.json")))
        self.assertEqual(self.cache.stat().st_mode & 0o7777, 0o2775, "the other runners can write here too")

    @linux
    def test_a_suite_that_cannot_be_followed_is_reused_by_the_files_it_names(self):
        w(self.root, "bin/tests/test_ci_run.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        w(self.root, "bin/tests/test_context_diet.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): pass\n")
        both = {"unittest test_ci_run.py", "unittest test_context_diet.py"}
        self.cached()
        self.assertEqual(both & self.cached(), {"unittest test_ci_run.py"})
        w(self.root, "bin/ftrace.c", "// changed")
        self.assertEqual(both & self.cached(), set())
        for f in self.mod.UNTRACED["test_ci_run.py"]:
            self.assertTrue((CI_RUN.parent.parent / f).is_file(), f)

    @linux
    def test_fresh_reruns_everything_and_old_passes_expire(self):
        self.cached()
        self.assertEqual(self.cached("--fresh"), set())
        self.assertIn("unittest test_dep.py", self.cached())
        with patch.object(self.mod, "KEEP_S", -1):
            self.assertEqual(self.cached(), set())

    @linux
    def test_without_tracing_every_suite_runs(self):
        self.cached()
        exe = self.mod.tracer(self.cache)
        self.assertEqual(subprocess.run([exe, os.devnull, "sh", "-c", "exit 3"]).returncode, 3)
        self.assertEqual(subprocess.run([exe, os.devnull, exe, os.devnull, "true"], capture_output=True, timeout=20).returncode, 125)
        with patch.object(self.mod, "tracer", return_value=None):
            self.assertEqual(self.cached(), set())

    @linux
    def test_env_version_change_misses_cache(self):
        self.cached()
        with patch.object(self.mod, "env_key", return_value="different-tool-version"):
            self.assertEqual(self.cached(), set())

    def test_no_cache_dir_means_cold(self):
        self.run_ci("--jobs", "4", "--cache-dir", str(self.cache))
        _, out, _ = self.run_ci("--jobs", "4")
        self.assertNotIn("passed before", out)

    def test_a_failing_suite_is_never_cached(self):
        w(self.root, "bin/tests/test_boom.py", "import unittest\nclass T(unittest.TestCase):\n    def test_x(self): self.fail('boom')\n")
        git_commit(self.root, "add boom")
        for _ in range(2):
            rc, out, _ = self.run_ci("--jobs", "4", "--cache-dir", str(self.cache))
            self.assertEqual(rc, 1)
            self.assertIn("FAILED: test_boom.py", out)
            self.assertNotIn("unittest test_boom.py", self.verdicts(out)[1])
        kept = {r["job"] for p in self.cache.glob("*.json") for r in json.loads(p.read_text())}
        self.assertFalse(kept & {"test_boom.py", "test_red.py", "test_fixed.py"}, kept)

    def test_cli_runs_as_a_program(self):
        p = subprocess.run([str(CI_RUN), "--help"], capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("--jobs", p.stdout)
        self.assertIn("--cache-dir", p.stdout)
        self.assertIn("--inventory", p.stdout)
        self.assertNotIn("--changed", p.stdout)


if __name__ == "__main__":
    unittest.main()
