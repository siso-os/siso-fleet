"""quiet-pass: PASS is one line, FAIL shows ranked root causes + tail, zero-test/all-skipped fail closed."""
from concurrent.futures import ThreadPoolExecutor
import fcntl
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = str(ROOT / "bin" / "quiet-pass")
SISO_RUN = str(ROOT / "bin" / "siso-run")
INSTALL = str(ROOT / "agents" / "install-brief.sh")


def _load_qp_module():
    loader = importlib.machinery.SourceFileLoader("quiet_pass_mod", SCRIPT)
    spec = importlib.util.spec_from_loader("quiet_pass_mod", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


QP_MOD = _load_qp_module()


class BurstPermissions(unittest.TestCase):
    def test_new_and_existing_slots_match_room(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp):
            path = Path(tmp) / ".local/state/siso/room-v1/burst-slots/slot-0.lock"
            with QP_MOD._acquire_burst_slot():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            inode = path.stat().st_ino
            path.chmod(0o644)
            with QP_MOD._acquire_burst_slot():
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.stat().st_ino, inode)
            path.unlink()
            other = Path(tmp) / "other"
            other.touch(mode=0o644)
            other.chmod(0o644)
            path.symlink_to(other)
            self.assertIsNone(QP_MOD._acquire_burst_slot())
            self.assertEqual(other.stat().st_mode & 0o777, 0o644)


ACQUIRE = ("import importlib.machinery, importlib.util, sys, time\n"
           "l = importlib.machinery.SourceFileLoader('qp', sys.argv[1])\n"
           "s = importlib.util.spec_from_loader(l.name, l)\n"
           "m = importlib.util.module_from_spec(s)\n"
           "l.exec_module(m)\n"
           "t = time.monotonic()\n"
           "fh = m._acquire_burst_slot()\n"
           "print(fh is not None, round(time.monotonic() - t, 2))\n")


class BurstWait(unittest.TestCase):
    """Every slot busy: poll all of them for a bounded wait, never block on one (18 Dec: a nested quiet-pass
    blocked 17 min on the slot its own ancestor `siso-room burst` held)."""

    def hold(self, home, first=0, last=3):
        d = Path(home) / ".local/state/siso/room-v1/burst-slots"
        d.mkdir(parents=True, mode=0o700, exist_ok=True)
        held = []
        for i in range(first, last + 1):
            fh = os.fdopen(os.open(d / f"slot-{i}.lock", os.O_CREAT | os.O_RDWR, 0o600), "r+b")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            held.append(fh)
        self.addCleanup(lambda: [fh.close() for fh in held])
        return held

    def env(self, home, wait):
        env = dict(os.environ, HOME=home, SISO_QUIET_PASS_BURST_WAIT=str(wait))
        env.pop("SISO_IN_BURST_SLOT", None)
        return env

    def acquire(self, home, wait):
        p = subprocess.run([sys.executable, "-c", ACQUIRE, SCRIPT], env=self.env(home, wait), capture_output=True,
                           text=True, timeout=30)
        got, secs = p.stdout.split()
        return got == "True", float(secs)

    def test_all_slots_busy_runs_without_one_after_the_wait(self):
        with tempfile.TemporaryDirectory() as home:
            self.hold(home)
            got, secs = self.acquire(home, 0.5)
        self.assertFalse(got)
        self.assertLess(secs, 5)

    def test_a_slot_freed_during_the_wait_is_taken(self):
        with tempfile.TemporaryDirectory() as home:
            held = self.hold(home)
            threading.Timer(0.5, held[0].close).start()
            got, secs = self.acquire(home, 20)
        self.assertTrue(got)
        self.assertLess(secs, 10)

    def test_inside_a_siso_room_burst_it_never_waits_for_a_second_slot(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as empty:
            self.hold(home, first=1)   # the burst takes slot-0; every other slot stays busy
            t = time.monotonic()
            subprocess.run([sys.executable, str(ROOT / "bin" / "siso-room.py"), "burst", "--slots", "1", "--timeout", "5",
                            "--", sys.executable, SCRIPT, "--", sys.executable, "-m", "unittest", "discover", "-s",
                            empty], env=self.env(home, 600), capture_output=True, text=True, timeout=60)
        self.assertLess(time.monotonic() - t, 30)


def qp(*args, env=None):
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env)


def siso_run(*args, env=None):
    return subprocess.run([SISO_RUN, *args], capture_output=True, text=True, env=env)


def _run_pairs(fixtures, env):
    # Only child processes overlap. Keep subtests, assertions and cleanup
    # on the unittest thread in fixture order.
    with ThreadPoolExecutor(max_workers=4) as pool:
        pairs = []
        for name, code, expected in fixtures:
            cmd = (sys.executable, "-c", code)
            direct = pool.submit(qp, "--label", name, "--", *cmd)
            compat = pool.submit(siso_run, *cmd, env=env)
            pairs.append((name, expected, direct, compat))
        yield from pairs


def _unlink_log(stdout: str) -> str:
    lines = stdout.splitlines()
    assert lines and lines[-1].startswith("log: "), f"missing log line in:\n{stdout}"
    log = lines[-1][5:]
    assert os.path.isfile(log), f"log file missing: {log}"
    os.unlink(log)
    return log


def _unlink_siso_run_log(stdout: str) -> None:
    for ln in stdout.splitlines():
        if ln.startswith("log: "):
            p = ln[5:]
            if os.path.isfile(p):
                os.unlink(p)
        elif " -> " in ln:
            p = ln.rsplit(" -> ", 1)[1].strip()
            if os.path.isfile(p):
                os.unlink(p)


HOSTILE_ROOTCAUSE_FIXTURES = (
    (
        "no_path_line_error_above_noise",
        "import sys\n"
        "print('ERROR: invoice total mismatch')\n"
        "for i in range(30): print('trailing noise', i)\n"
        "sys.exit(1)\n",
        ("ERROR: invoice total mismatch",),
    ),
    (
        "tsc_error_after_25_info_path_lines_and_npm_boilerplate",
        "import sys\n"
        "for i in range(25): print(f'info src/ok.ts:{i+1}: loaded module')\n"
        "print(\"src/pay.ts(88,12): error TS2322: Type 'string' is not assignable to type 'number'.\")\n"
        "for i in range(20): print(f'npm ERR! lifecycle noise {i}')\n"
        "sys.exit(1)\n",
        ("src/pay.ts(88,12): error TS2322",),
    ),
    (
        "oxlint_miette_diagnostic_after_noise",
        "import sys\n"
        "for i in range(25): print(f'src/ok.ts:{i+1}: checked')\n"
        "print('  × eslint(no-unused-vars): Variable x is declared but never used.')\n"
        "print('   ╭─[src/app.ts:12:7]')\n"
        "print('12 │ const x = 1;')\n"
        "for i in range(20): print(f'summary line {i}')\n"
        "sys.exit(1)\n",
        ("eslint(no-unused-vars)", "src/app.ts:12:7"),
    ),
    (
        "pytest_assertion_diff_blank_lines_and_summary",
        "import sys\n"
        "for i in range(25): print(f'tests/a.py:{i+1}: setup ok')\n"
        "print('=== FAILURES ===')\n"
        "print()\n"
        "print('___ test_calc ___')\n"
        "print()\n"
        "print('    def test_calc():')\n"
        "print('>       assert calc(2) == 5')\n"
        "print('E       AssertionError: assert 4 == 5')\n"
        "print('tests/test_calc.py:12: AssertionError')\n"
        "print('=== short test summary info ===')\n"
        "for i in range(20): print(f'teardown {i}')\n"
        "sys.exit(1)\n",
        ("E       AssertionError: assert 4 == 5", "tests/test_calc.py:12: AssertionError"),
    ),
    (
        "vitest_ansi_colored_assertion_diff",
        "import sys\n"
        "for i in range(25): print(f'src/a.test.ts:{i+1}: pass')\n"
        "print('\\x1b[31mFAIL\\x1b[0m src/math.test.ts > adds')\n"
        "print('\\x1b[31mAssertionError: expected 3 to be 4\\x1b[0m')\n"
        "print()\n"
        "print('- Expected')\n"
        "print('+ Received')\n"
        "print('- 4')\n"
        "print('+ 3')\n"
        "print(' ❯ src/math.test.ts:7:22')\n"
        "for i in range(20): print(f'cleanup {i}')\n"
        "sys.exit(1)\n",
        ("AssertionError: expected 3 to be 4", "src/math.test.ts:7:22"),
    ),
    (
        "node_test_spec_assertion_after_noise",
        "import sys\n"
        "for i in range(25): print(f'src/ok.js:{i+1}: ok')\n"
        "print('✖ failing tests:')\n"
        "print()\n"
        "print('test at src/calc.test.js:12:1')\n"
        "print('✖ adds numbers (1.2ms)')\n"
        "print('  AssertionError [ERR_ASSERTION]: 1 !== 2')\n"
        "print('    actual: 1')\n"
        "print('    expected: 2')\n"
        "for i in range(20): print(f'footer {i}')\n"
        "sys.exit(1)\n",
        ("AssertionError [ERR_ASSERTION]: 1 !== 2",),
    ),
    (
        "go_test_failure_after_noise",
        "import sys\n"
        "for i in range(25): print(f'pkg/a.go:{i+1}: debug')\n"
        "print('--- FAIL: TestBilling (0.01s)')\n"
        "print('    billing_test.go:44: expected 100, got 99')\n"
        "print('FAIL')\n"
        "for i in range(20): print(f'ok  pkg/other{i} 0.01s')\n"
        "sys.exit(1)\n",
        ("--- FAIL: TestBilling", "billing_test.go:44: expected 100, got 99"),
    ),
    (
        "cargo_panic_and_rustc_error_after_noise",
        "import sys\n"
        "for i in range(25): print(f'src/a.rs:{i+1}: trace')\n"
        "print(\"thread 'tests::pay' panicked at src/pay.rs:31:9:\")\n"
        "print('assertion `left == right` failed')\n"
        "print('  left: 4')\n"
        "print(' right: 5')\n"
        "for i in range(20): print(f'test result noise {i}')\n"
        "sys.exit(1)\n",
        ("panicked at src/pay.rs:31:9", "left: 4", "right: 5"),
    ),
    (
        "python_traceback_after_warnings_and_cleanup",
        "import sys\n"
        "for i in range(25): print(f'lib/x.py:{i+1}: DeprecationWarning: old api')\n"
        "print('Traceback (most recent call last):')\n"
        "print('  File \"src/real.py\", line 9, in settle')\n"
        "print(\"KeyError: 'total'\")\n"
        "for i in range(20): print('cleanup line', i)\n"
        "sys.exit(1)\n",
        ('File "src/real.py", line 9, in settle', "KeyError: 'total'"),
    ),
)

EMPTY_AND_SKIPPED_FIXTURES = (
    ("node_tap_zero", "TAP version 13\n1..0\n# tests 0\n# pass 0\n# fail 0\n", "EMPTY"),
    ("node_spec_zero", "ℹ tests 0\nℹ suites 0\nℹ pass 0\nℹ fail 0\n", "EMPTY"),
    ("node_tap_all_skipped", "TAP version 13\n# tests 3\n# pass 0\n# fail 0\n# skipped 3\n", "SKIPPED-ALL"),
    ("node_spec_all_skipped", "ℹ tests 3\nℹ pass 0\nℹ fail 0\nℹ skipped 3\n", "SKIPPED-ALL"),
    ("pytest_collected_zero", "collected 0 items\n\n=== no tests ran in 0.01s ===\n", "EMPTY"),
    ("pytest_lowercase_no_tests_ran", "=== no tests ran in 0.02s ===\n", "EMPTY"),
    ("pytest_all_deselected", "collected 4 items / 4 deselected / 0 selected\n=== 4 deselected in 0.01s ===\n", "EMPTY"),
    ("pytest_all_skipped", "=== 3 skipped in 0.01s ===\n", "SKIPPED-ALL"),
    ("vitest_no_files", "No test files found, exiting with code 0\n", "EMPTY"),
    ("vitest_all_skipped", " Test Files  1 skipped (1)\n      Tests  3 skipped (3)\n", "SKIPPED-ALL"),
    ("jest_no_tests", "No tests found, exiting with code 0\n", "EMPTY"),
    ("jest_zero_total", "Tests:       0 total\n", "EMPTY"),
    ("jest_all_skipped", "Tests:       3 skipped, 3 total\n", "SKIPPED-ALL"),
    ("unittest_zero", "----------------------------------------------------------------------\nRan 0 tests in 0.000s\n\nOK\n", "EMPTY"),
    ("unittest_all_skipped", "sss\n----------------------------------------------------------------------\nRan 3 tests in 0.001s\n\nOK (skipped=3)\n", "SKIPPED-ALL"),
    ("mocha_zero_passing", "  0 passing (2ms)\n", "EMPTY"),
    ("go_no_test_files", "?   \texample.com/pkg\t[no test files]\n", "EMPTY"),
    ("cargo_zero_tests", "running 0 tests\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n", "EMPTY"),
    ("cargo_all_ignored", "running 3 tests\ntest result: ok. 0 passed; 0 failed; 3 ignored; 0 measured; 0 filtered out\n", "SKIPPED-ALL"),
)


class QuietPass(unittest.TestCase):
    def test_pass_is_one_line_and_hides_the_noise(self):
        r = qp("--label", "noisy", "--", sys.executable, "-c", "[print('noise', i) for i in range(501)]")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(r.stdout.splitlines()), 1)
        self.assertTrue(r.stdout.startswith("PASS noisy (501 lines hidden"), r.stdout)

    def test_fail_keeps_exit_code_locations_and_tail(self):
        code = "import sys\nfor i in range(100): print('ok', i)\nprint('src/app.ts:42: boom')\nprint('last line')\nsys.exit(3)"
        r = qp("--tail", "2", "--", sys.executable, "-c", code)
        self.assertEqual(r.returncode, 3)
        out = r.stdout.splitlines()
        self.assertTrue(out[0].startswith("FAIL "), out[0])
        self.assertIn("src/app.ts:42: boom", out)
        self.assertIn("last line", out)
        self.assertNotIn("ok 5", out)
        self.assertTrue(out[-1].startswith("log: "))
        log = out[-1][5:]
        with open(log) as f:
            self.assertIn("ok 5", f.read())  # the full log is kept on FAIL
        os.unlink(log)

    def test_stderr_is_captured_too(self):
        r = qp("--", sys.executable, "-c", "import sys; print('a.py:1 bad', file=sys.stderr); sys.exit(1)")
        self.assertEqual(r.returncode, 1)
        self.assertIn("a.py:1 bad", r.stdout)
        _unlink_log(r.stdout)

    def test_out_of_memory_says_so_and_only_when_this_command_caused_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            for before, after, rc, said in ((0, 2, 137, True), (3, 3, 1, False), (0, 1, 0, False)):
                log = Path(tmp) / f"{before}-{after}-{rc}"
                counts = [(before, " (one command may use 3 GB here)"), (after, " (one command may use 3 GB here)")]
                with self.subTest(rc=rc, after=after), patch.object(QP_MOD, "_memory_kills", side_effect=counts):
                    got = QP_MOD._exec_with_watchdog(["sh", "-c", f"exit {rc}"], str(log), dict(os.environ), None, False)
                    self.assertEqual(got[0], rc)
                    self.assertEqual("ran out of memory (one command may use 3 GB here); the kernel stopped 2" in log.read_text(), said)

    def test_missing_command_is_127(self):
        r = qp("--", "definitely-not-a-command-xyz")
        self.assertEqual(r.returncode, 127)
        self.assertIn("command not found", r.stdout)
        _unlink_log(r.stdout)

    # ---- adversarial fail-closed controls (Scout 2 Opus 5.5 + Scout 4 Astra) ----
    def test_zero_tests_node_tap_exits_5_empty(self):
        tap = "TAP version 13\n1..0\n# tests 0\n# suites 0\n# pass 0\n# fail 0\n"
        r = qp("--label", "node", "--", sys.executable, "-c", f"print({tap!r})")
        self.assertEqual(r.returncode, 5)
        self.assertTrue(r.stdout.startswith("EMPTY node (0 tests ran, exit 5"), r.stdout)
        _unlink_log(r.stdout)

    def test_all_skipped_unittest_and_node_exit_5(self):
        tap = "TAP version 13\n# tests 3\n# pass 0\n# fail 0\n# skipped 3\n"
        r1 = qp("--label", "node-skip", "--", sys.executable, "-c", f"print({tap!r})")
        self.assertEqual(r1.returncode, 5)
        self.assertTrue(r1.stdout.startswith("SKIPPED-ALL node-skip"), r1.stdout)
        _unlink_log(r1.stdout)

        ut = "sss\n----------------------------------------------------------------------\nRan 3 tests in 0.001s\n\nOK (skipped=3)\n"
        r2 = qp("--label", "ut-skip", "--", sys.executable, "-c", f"print({ut!r})")
        self.assertEqual(r2.returncode, 5)
        self.assertTrue(r2.stdout.startswith("SKIPPED-ALL ut-skip"), r2.stdout)
        _unlink_log(r2.stdout)

    def test_error_line_without_path_line_above_tail_is_surfaced(self):
        code = (
            "import sys\n"
            "print('ERROR: invoice total mismatch')\n"
            "for i in range(30): print('trailing noise', i)\n"
            "sys.exit(1)\n"
        )
        r = qp("--label", "inv", "--", sys.executable, "-c", code)
        self.assertEqual(r.returncode, 1)
        self.assertIn("ERROR: invoice total mismatch", r.stdout)
        _unlink_log(r.stdout)

    def test_python_traceback_beats_25_preceding_warnings(self):
        code = (
            "import sys\n"
            "for i in range(25): print(f'lib/x.py:{i+1}: DeprecationWarning: old api')\n"
            "print('Traceback (most recent call last):')\n"
            "print('  File \"src/real.py\", line 9, in settle')\n"
            "print(\"KeyError: 'total'\")\n"
            "for i in range(20): print('cleanup line', i)\n"
            "sys.exit(1)\n"
        )
        r = qp("--label", "py", "--", sys.executable, "-c", code)
        self.assertEqual(r.returncode, 1)
        self.assertIn('File "src/real.py", line 9, in settle', r.stdout)
        self.assertIn("KeyError: 'total'", r.stdout)
        warn_lines = [ln for ln in r.stdout.splitlines() if "DeprecationWarning" in ln]
        self.assertLessEqual(len(warn_lines), 5)
        _unlink_log(r.stdout)

    def test_bash_pipeline_gets_pipefail_guard(self):
        r = qp("--label", "pipe", "--", "bash", "-c", "false | cat")
        self.assertNotEqual(r.returncode, 0)
        self.assertTrue(r.stdout.startswith("FAIL pipe"), r.stdout)
        _unlink_log(r.stdout)

    def test_siso_run_compat_wrapper_preserves_contract(self):
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, SISO_RUN_LOG_DIR=td)
            r = subprocess.run([SISO_RUN, sys.executable, "-c", "[print('ok', i) for i in range(50)]"],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertRegex(r.stdout.strip(), r"^PASS \(.*, 50 lines\)")

    @unittest.skipUnless(os.path.exists(INSTALL), "private repo file absent in public export")
    def test_agent_kit_install_exposes_quiet_pass_command_only(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            (home / ".claude" / "skills").mkdir(parents=True)
            (home / ".codex" / "skills").mkdir(parents=True)
            env = dict(os.environ, HOME=str(home))
            r = subprocess.run([INSTALL], cwd=td, env=env, capture_output=True, text=True, check=True)
            self.assertIn("Installed 4 commands", r.stdout)
            self.assertFalse((home / ".claude" / "skills" / "quiet-pass").exists())
            self.assertFalse((home / ".codex" / "skills" / "quiet-pass").exists())
            run_installed = subprocess.run(
                [str(home / ".local" / "bin" / "quiet-pass"), "--label", "smoke", "--", "true"],
                capture_output=True, text=True, env=env, check=True,
            )
            self.assertTrue(run_installed.stdout.startswith("PASS smoke (0 lines hidden"), run_installed.stdout)

    # ---- IDEA-017 + IDEA-035 + IDEA-036 + IDEA-070: hostile fixtures, shared parity, bounded RAM ----
    def test_hostile_root_cause_fixtures_100pct_through_both_entrypoints(self):
        """Every hostile failure fixture surfaces its real root cause through both quiet-pass and siso-run."""
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, SISO_RUN_LOG_DIR=td)
            for name, needles, direct, compat in _run_pairs(HOSTILE_ROOTCAUSE_FIXTURES, env):
                with self.subTest(fixture=name):
                    r_qp, r_sr = direct.result(), compat.result()
                    try:
                        self.assertEqual(r_qp.returncode, 1, f"{name} quiet-pass:\n{r_qp.stdout}")
                        self.assertEqual(r_sr.returncode, 1, f"{name} siso-run:\n{r_sr.stdout}")
                        self.assertTrue(r_qp.stdout.startswith(f"FAIL {name} (exit 1"), r_qp.stdout)
                        self.assertTrue(r_sr.stdout.startswith("FAIL exit=1 "), r_sr.stdout)
                        self.assertLessEqual(len(r_sr.stdout.splitlines()), 36)
                        for needle in needles:
                            self.assertIn(needle, r_qp.stdout, f"{name} quiet-pass missed {needle!r}")
                            self.assertIn(needle, r_sr.stdout, f"{name} siso-run missed {needle!r}")
                    finally:
                        _unlink_log(r_qp.stdout)
                        _unlink_siso_run_log(r_sr.stdout)

    def test_zero_test_and_all_skipped_fail_closed_through_both_entrypoints(self):
        """Zero-test and all-skipped exit-0 outputs exit 5 through both quiet-pass and siso-run."""
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, SISO_RUN_LOG_DIR=td)
            fixtures = ((name, f"print({payload!r}, end='')", tag)
                        for name, payload, tag in EMPTY_AND_SKIPPED_FIXTURES)
            for name, want_tag, direct, compat in _run_pairs(fixtures, env):
                with self.subTest(fixture=name):
                    r_qp, r_sr = direct.result(), compat.result()
                    try:
                        self.assertEqual(r_qp.returncode, 5, f"{name} quiet-pass:\n{r_qp.stdout}")
                        self.assertEqual(r_sr.returncode, 5, f"{name} siso-run:\n{r_sr.stdout}")
                        self.assertTrue(r_qp.stdout.startswith(f"{want_tag} {name} "), r_qp.stdout)
                        self.assertTrue(r_sr.stdout.startswith(f"{want_tag} "), r_sr.stdout)
                    finally:
                        _unlink_log(r_qp.stdout)
                        _unlink_siso_run_log(r_sr.stdout)

    def test_allow_empty_flag_and_env_opt_out_and_mixed_passing_suites_stay_green(self):
        """--allow-empty / QUIET_PASS_ALLOW_EMPTY=1 allow empty runs; multi-suite runs with >=1 pass stay green."""
        r = qp("--label", "ok", "--allow-empty", "--", sys.executable, "-c", "print('# tests 0')")
        self.assertEqual(r.returncode, 0, r.stdout)
        with tempfile.TemporaryDirectory() as td:
            env = dict(os.environ, SISO_RUN_LOG_DIR=td, QUIET_PASS_ALLOW_EMPTY="1")
            r_sr = siso_run(sys.executable, "-c", "print('# tests 0')", env=env)
            self.assertEqual(r_sr.returncode, 0, r_sr.stdout)

        mixed_cases = (
            ("cargo_unit_plus_zero_doctest",
             "running 5 tests\ntest result: ok. 5 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
             "running 0 tests\ntest result: ok. 0 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"),
            ("go_mixed_no_test_files_and_ok",
             "?   \texample.com/empty\t[no test files]\nok  \texample.com/real\t0.012s\n"),
            ("unittest_partial_skip",
             "..s\n----------------------------------------------------------------------\n"
             "Ran 3 tests in 0.001s\n\nOK (skipped=1)\n"),
            ("pytest_pass_and_skip",
             "=== 2 passed, 1 skipped in 0.04s ===\n"),
            ("vitest_pass_and_skip",
             " Test Files  1 passed (1)\n      Tests  4 passed | 1 skipped (5)\n"),
            ("jest_pass_and_skip",
             "Tests:       1 skipped, 4 passed, 5 total\n"),
        )
        with ThreadPoolExecutor(max_workers=4) as pool:   # only the child processes overlap; assertions stay in order here
            runs = [(name, pool.submit(qp, "--label", name, "--", sys.executable, "-c", f"print({payload!r}, end='')"))
                    for name, payload in mixed_cases]
            for name, run in runs:
                with self.subTest(suite=name):
                    r = run.result()
                    self.assertEqual(r.returncode, 0, f"{name} false-failed:\n{r.stdout}")

    def test_signal_timeout_permission_and_non_utf8_safety(self):
        # 1. Signal termination (SIGKILL) with zero stdout still surfaces signal root cause
        r_sig = qp("--label", "sig", "--", sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        try:
            self.assertEqual(r_sig.returncode, 137)
            self.assertIn("signal SIGKILL", r_sig.stdout)
        finally:
            _unlink_log(r_sig.stdout)

        # 2. Timeout kills hung child process and exits 124
        r_to = qp("--label", "hang", "--timeout", "0.2", "--", sys.executable, "-c", "import time; time.sleep(10)")
        try:
            self.assertEqual(r_to.returncode, 124)
            self.assertIn("timed out", r_to.stdout)
        finally:
            _unlink_log(r_to.stdout)

        # 3. Non-executable file exits 126 cleanly without traceback
        with tempfile.TemporaryDirectory() as td:
            nonexec = Path(td) / "nope.sh"
            nonexec.write_text("#!/bin/sh\necho hi\n")
            nonexec.chmod(0o644)
            r_perm = qp("--label", "perm", "--", str(nonexec))
            try:
                self.assertEqual(r_perm.returncode, 126)
                self.assertIn("not executable", r_perm.stdout)
            finally:
                _unlink_log(r_perm.stdout)

        # 4. Non-UTF8 binary + NUL bytes + carriage-return progress spam
        bin_code = (
            "import sys\n"
            "sys.stdout.buffer.write(b'\\xff\\xfe\\x80\\x00progress 10%\\rprogress 90%\\rERROR: bad byte\\x80 frame\\n')\n"
            "sys.stdout.buffer.flush()\n"
            "sys.exit(2)\n"
        )
        r_bin = qp("--label", "bin", "--", sys.executable, "-c", bin_code)
        try:
            self.assertEqual(r_bin.returncode, 2)
            self.assertIn("ERROR: bad byte", r_bin.stdout)
            self.assertNotIn("\x00", r_bin.stdout)
        finally:
            _unlink_log(r_bin.stdout)

    def test_repeated_lines_preserve_tail_and_failure_block(self):
        with tempfile.NamedTemporaryFile() as log:
            log.write(b"noise\nnoise\nFAIL example\ncontext\ncontext\n")
            log.flush()
            info = QP_MOD._stream_analyze(log.name, tail=5, maxloc=20)
        self.assertEqual(info["tail"], ["noise", "noise", "FAIL example", "context", "context"])
        self.assertEqual(info["last_block"], ["FAIL example", "context", "context"])

    def test_bounded_reader_keeps_next_line_and_unterminated_prefix(self):
        with tempfile.NamedTemporaryFile() as log:
            log.write(b"\nabc\nabcd\nabcde\nnext\nlast-long")
            log.flush()
            lines = list(QP_MOD._iter_bounded_lines(log.name, max_line_bytes=4, chunk_bytes=2))
        self.assertEqual(lines, ["", "abc", "abcd", "abcd", "next", "last"])

    def test_bounded_memory_on_50mb_single_line_and_multiline_stdout_floods(self):
        # 50 MB single line (no newlines!) followed by a real error line
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            chunk = b"x" * (1024 * 1024)
            for _ in range(50):
                tf.write(chunk)
            tf.write(b"\nERROR: survived 50MB single-line flood\n")
            single_path = tf.name
        try:
            tracemalloc.start()
            info = QP_MOD._stream_analyze(single_path, tail=12, maxloc=20)
            _, peak_single = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertLess(peak_single, 2 * 1024 * 1024, f"50MB single-line peak RAM too high: {peak_single} B")
            self.assertEqual(info["total_lines"], 2)
            self.assertTrue(any("survived 50MB single-line flood" in ln for ln in info["high_errors"]))
        finally:
            os.unlink(single_path)

        # 12 MB multi-line flood (~160k lines) with trailing root cause
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            block = (b"noise line with some padding 0123456789abcdefghijklmnopqrstuvwxyz0123456789\n" * 1000)
            for _ in range(160):
                tf.write(block)
            tf.write(b"src/flood.ts(9,4): error TS2551: Property foo does not exist\n")
            multi_path = tf.name
        try:
            tracemalloc.start()
            info = QP_MOD._stream_analyze(multi_path, tail=12, maxloc=20)
            _, peak_multi = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertLess(peak_multi, 2 * 1024 * 1024, f"multi-line flood peak RAM too high: {peak_multi} B")
            self.assertEqual(info["total_lines"], 160_001)
            self.assertTrue(any("TS2551" in ln for ln in info["high_errors"]))
        finally:
            os.unlink(multi_path)


if __name__ == "__main__":
    unittest.main()
