"""Tests for quiet-pass queue, nesting, fail-open resilience, watchdog, pruning, and red-team parity.

Runs identically on Linux and macOS (no persistent result cache, no joining).
"""
from __future__ import annotations

import errno
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = Path(os.environ.get("QUIET_PASS_SCRIPT", str(ROOT / "bin" / "quiet-pass")))


def _load_mod():
    loader = importlib.machinery.SourceFileLoader("quiet_pass_queue_under_test", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class TestQuietPassQueue(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="qp-queue-test-"))
        self.repo = self.tmp / "repo"
        self.state = self.tmp / "state"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@t")
        _git(self.repo, "config", "user.name", "t")
        (self.repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")

    def tearDown(self) -> None:
        for p in self.tmp.rglob("*"):
            try:
                if p.is_dir():
                    p.chmod(0o700)
            except OSError:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["SISO_RUN_STATE_DIR"] = str(self.state)
        for k in (
            "SISO_IN_BURST_SLOT", "SISO_IN_QUEUE_SLOT", "SISO_RUN_SLOTS",
            "SISO_RUN_FAST_SEC", "SISO_RUN_MAX_WAIT", "SISO_QUIET_PASS_BURST_WAIT",
            "SISO_RUN_QUEUE_ALL", "SISO_QUIET_PASS_BURST",
        ):
            env.pop(k, None)
        if extra:
            env.update(extra)
        return env

    def _run(self, qp_args: list[str], cmd: list[str], extra_env: dict[str, str] | None = None,
             cwd: Path | None = None, timeout: float = 30) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *qp_args, "--", *cmd],
            cwd=cwd or self.repo, env=self._env(extra_env), capture_output=True, text=True, timeout=timeout,
        )

    def _spawn(self, qp_args: list[str], cmd: list[str], extra_env: dict[str, str] | None = None,
               cwd: Path | None = None) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [sys.executable, str(SCRIPT), *qp_args, "--", *cmd],
            cwd=cwd or self.repo, env=self._env(extra_env),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )

    def _wait_for(self, pred, timeout: float = 60.0) -> None:  # ends as soon as pred holds; a busy CI machine needs the rest
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if pred():
                return
            time.sleep(0.02)
        self.fail("timed out waiting for synchronization condition")

    # ---- Nesting: a queued command calling quiet-pass never waits for its own slot ----
    def test_nesting_never_waits_for_own_slot_even_with_waiter_outside(self) -> None:
        (self.repo / "test_inner.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"
        )
        outer_started = self.tmp / "outer_started"
        allow_inner = self.tmp / "allow_inner"
        (self.repo / "outer.py").write_text(
            "import subprocess, sys, time\nfrom pathlib import Path\n"
            f"Path({str(outer_started)!r}).write_text('1')\n"
            f"while not Path({str(allow_inner)!r}).exists(): time.sleep(0.02)\n"
            f"r = subprocess.run([sys.executable, {str(SCRIPT)!r}, '--label', 'inner', '--', "
            "sys.executable, '-B', '-m', 'unittest', 'test_inner'], capture_output=True, text=True)\n"
            "print('INNER_OUT:', r.stdout.strip())\n"
            "print('INNER_ERR:', r.stderr.strip(), file=sys.stderr)\n"
            "sys.exit(r.returncode)\n"
        )
        # An inner run that did queue would sit behind the waiter for 600 s, so communicate() below would time out.
        extra = {"SISO_RUN_SLOTS": "1", "SISO_RUN_QUEUE_ALL": "1", "SISO_RUN_MAX_WAIT": "600"}
        p_outer = self._spawn(["--label", "outer"], [sys.executable, "outer.py"], extra)
        self._wait_for(lambda: outer_started.exists())

        # Start an unrelated waiter outside on the only slot to prove inner does NOT deadlock behind it
        p_waiter = self._spawn(["--label", "waiter"], [sys.executable, "-c", "print('waiter')"], extra)
        self._wait_for(lambda: any((self.state / "queue").glob("*.ticket")))

        allow_inner.write_text("go")
        out_o, err_o = p_outer.communicate(timeout=60)
        out_w, err_w = p_waiter.communicate(timeout=60)

        self.assertEqual(p_outer.returncode, 0, f"outer failed:\n{out_o}\n{err_o}")
        self.assertNotIn("waiting for slot", err_o)
        self.assertEqual(p_waiter.returncode, 0, f"waiter failed:\n{out_w}\n{err_w}")
        self.assertIn("waiting for slot", err_w)

    # ---- Fail-open resilience: full disk, unwritable state folder, corrupt durations ----
    def test_full_disk_still_runs_command_and_returns_real_exit_code(self) -> None:
        mod = _load_mod()
        marker = self.tmp / "ran_under_enospc"
        enospc = OSError(errno.ENOSPC, "No space left on device")

        # 1. Both state dir and TMPDIR fail with ENOSPC -> passthrough execution still runs cmd
        with patch.dict(os.environ, self._env({"SISO_RUN_QUEUE_ALL": "1"}), clear=True), \
             patch.object(mod, "_try_mkstemp", return_value=None), \
             patch.object(mod, "_acquire_queue_slot", return_value=(None, None)), \
             patch.object(mod, "_record_duration", side_effect=lambda *a, **kw: None):
            buf = io.StringIO()
            rc_ok = mod.run([sys.executable, "-c", f"open({str(marker)!r}, 'w').write('ok')"], out=buf)
            rc_fail = mod.run([sys.executable, "-c", "import sys; sys.exit(7)"], out=buf)
            rc_miss = mod.run(["definitely_no_such_cmd_enospc_xyz"], out=buf)
        self.assertEqual(rc_ok, 0)
        self.assertTrue(marker.is_file(), "command did not run when log creation hit ENOSPC")
        self.assertEqual(rc_fail, 7)
        self.assertEqual(rc_miss, 127)

        # 2. Real os.makedirs / os.write raising ENOSPC on state_dir only -> falls back to TMPDIR
        orig_write = os.write
        real_state = os.path.realpath(self.state)

        def fail_write_on_state(fd, data):
            raise enospc

        with patch.dict(os.environ, self._env({"SISO_RUN_QUEUE_ALL": "1"}), clear=True):
            # Force _try_mkstemp to fail with ENOSPC on state_dir while allowing TMPDIR
            orig_try = mod._try_mkstemp
            def state_full_try(d):
                if os.path.realpath(str(d)).startswith(real_state):
                    return None
                return orig_try(d)

            with patch.object(mod, "_try_mkstemp", side_effect=state_full_try), \
                 patch.object(Path, "write_text", side_effect=enospc):
                buf2 = io.StringIO()
                rc2 = mod.run([sys.executable, "-c", "print('hello')"], label="diskfull", out=buf2)
        self.assertEqual(rc2, 0, buf2.getvalue())
        self.assertTrue(buf2.getvalue().startswith("PASS diskfull (1 lines hidden"), buf2.getvalue())

        # 3. Direct _try_mkstemp probe catches ENOSPC cleanly and unlinks partial file
        with patch("os.write", side_effect=fail_write_on_state):
            self.assertIsNone(mod._try_mkstemp(self.tmp / "probe_full"))
        self.assertEqual(list((self.tmp / "probe_full").glob("quiet-pass-*")), [])
        _ = orig_write

    def test_unwritable_state_folder_and_tmpdir_still_run_command(self) -> None:
        # Case 1: file-as-directory path (fails with ENOTDIR even if running as root)
        blocker = self.tmp / "not_a_dir"
        blocker.write_text("file\n")
        bad_state = blocker / "state"
        marker1 = self.tmp / "ran_notdir"
        r1 = self._run(
            ["--label", "notdir"],
            [sys.executable, "-c", f"open({str(marker1)!r}, 'w').write('1'); print('ok')"],
            {"SISO_RUN_STATE_DIR": str(bad_state), "SISO_RUN_QUEUE_ALL": "1"},
        )
        self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
        self.assertTrue(marker1.is_file())
        self.assertNotIn("Traceback", r1.stdout + r1.stderr)

        # Case 2: chmod 0o500 read-only state folder AND read-only TMPDIR -> passthrough execution
        ro = self.tmp / "readonly"
        ro.mkdir()
        ro.chmod(0o500)
        marker2 = self.tmp / "ran_ro"
        r2 = self._run(
            ["--label", "ro"],
            [sys.executable, "-c", f"open({str(marker2)!r}, 'w').write('2')"],
            {"SISO_RUN_STATE_DIR": str(ro / "sub"), "TMPDIR": str(ro), "SISO_RUN_QUEUE_ALL": "1"},
        )
        self.assertEqual(r2.returncode, 0, r2.stdout + r2.stderr)
        self.assertTrue(marker2.is_file())
        self.assertNotIn("Traceback", r2.stdout + r2.stderr)

        r3 = self._run(
            ["--label", "rofail"],
            [sys.executable, "-c", "import sys; sys.exit(4)"],
            {"SISO_RUN_STATE_DIR": str(ro / "sub"), "TMPDIR": str(ro), "SISO_RUN_QUEUE_ALL": "1"},
        )
        self.assertEqual(r3.returncode, 4, r3.stdout + r3.stderr)
        self.assertNotIn("Traceback", r3.stdout + r3.stderr)

    def test_corrupt_durations_file_still_runs_and_heals(self) -> None:
        self.state.mkdir(parents=True, exist_ok=True)
        dur_p = self.state / "durations.json"
        payloads = (
            b"{truncated json",
            b"\xff\xfe\x00\x80not-utf8-binary",
            b"[1, 2, 3]",
            b'{"anykey": {"durs": [true, "bad", null, -5, 1e309], "ts": "nope"}}',
        )
        for idx, raw in enumerate(payloads):
            with self.subTest(case=idx):
                dur_p.write_bytes(raw)
                r = self._run(["--label", f"corrupt-{idx}"], [sys.executable, "-c", "print('ok')"])
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertTrue(r.stdout.startswith(f"PASS corrupt-{idx}"), r.stdout)
                self.assertNotIn("Traceback", r.stdout + r.stderr)
                healed = json.loads(dur_p.read_text("utf-8"))
                self.assertIsInstance(healed, dict)
                self.assertGreaterEqual(len(healed), 1)

    # ---- Queue fairness, fast bypass, busy stderr notice, max-wait escape ----
    def test_queue_fast_bypass_wait_line_and_max_wait(self) -> None:
        (self.repo / "test_fast.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
        started, release = self.tmp / "slow_started", self.tmp / "slow_release"
        (self.repo / "test_slow.py").write_text(
            "import time, unittest\nfrom pathlib import Path\n"
            f"class T(unittest.TestCase):\n    def test_s(self):\n        Path({str(started)!r}).write_text('1')\n"
            f"        while not Path({str(release)!r}).exists() and Path({str(self.tmp)!r}).exists(): time.sleep(0.02)\n"
        )
        (self.repo / "test_med.py").write_text(
            "import time, unittest\nclass T(unittest.TestCase):\n    def test_m(self): time.sleep(0.05)\n"
        )
        fast_cmd = [sys.executable, "-B", "-m", "unittest", "test_fast"]
        slow_cmd = [sys.executable, "-B", "-m", "unittest", "test_slow"]
        med_cmd = [sys.executable, "-B", "-m", "unittest", "test_med"]

        self.assertEqual(self._run([], fast_cmd, {"SISO_RUN_SLOTS": "1"}).returncode, 0)
        p_slow = self._spawn([], slow_cmd, {"SISO_RUN_SLOTS": "1", "SISO_RUN_FAST_SEC": "10"})
        self._wait_for(lambda: started.exists())

        # The slow job holds the only slot until released, so finishing at all proves the fast one did not wait for it.
        r_fast = self._run([], fast_cmd, {"SISO_RUN_SLOTS": "1", "SISO_RUN_FAST_SEC": "10"})
        self.assertEqual(r_fast.returncode, 0, r_fast.stdout)
        self.assertIsNone(p_slow.poll(), "the slow job must still hold the slot")
        self.assertEqual(r_fast.stderr, "", "bypassed fast command must not emit wait line")

        r_med = self._run([], med_cmd, {"SISO_RUN_SLOTS": "1", "SISO_RUN_MAX_WAIT": "0.35"})
        self.assertEqual(r_med.returncode, 0, r_med.stdout)
        self.assertIn("quiet-pass: waiting for slot", r_med.stderr)
        self.assertIn("test_slow", r_med.stderr)
        self.assertIn("max-wait", r_med.stderr)
        self.assertIn("starting anyway", r_med.stderr)
        self.assertIsNone(p_slow.poll(), "it must start while the slow job still holds the slot")
        release.touch()
        p_slow.communicate(timeout=60)

    # ---- another repo's own turn on a Mac (its mac-turn.sh) ----
    def test_one_place_instead_of_two_while_another_repo_has_the_turn(self) -> None:
        mod = _load_mod()
        env = {"SISO_RUN_STATE_DIR": str(self.state), "SISO_RUN_SLOTS": "2"}
        with patch.dict(os.environ, env), patch.object(mod, "_mac_turn_held", return_value=True) as turn:
            acquire = lambda: mod._acquire_queue_slot(cmd=["job"], max_wait=0.1, err_out=io.StringIO())[0]  # noqa: E731
            first = acquire()
            self.assertIsNotNone(first)
            self.assertIsNone(acquire(), "a second job may not run beside another repo's proof")
            turn.return_value = False
            second = acquire()
            self.assertIsNotNone(second, "both places are back when the proof ends")
            first.close()
            turn.return_value = True
            self.assertIsNone(acquire(), "a job in the other place counts too")
            second.close()

    def test_a_command_inside_a_mac_turn_never_waits(self) -> None:
        mod = _load_mod()
        ended = subprocess.Popen(["true"])
        ended.wait()
        for holder, waits in (("1", False), (str(os.getpid()), False),   # an older checkout; the holder's process number
                              (str(ended.pid), True), ("0", True), ("-1", True), ("", True), ("9" * 12, True)):
            with self.subTest(holder=holder), patch.dict(os.environ, {"ACME_MAC_TURN": holder, "SISO_RUN_QUEUE_ALL": "1"}):
                self.assertEqual(mod._should_queue(["pytest"], self.state, "k"), waits)

    @unittest.skipUnless(sys.platform == "darwin", "that turn only exists on the Macs")
    def test_sees_a_mac_turn_without_taking_it(self) -> None:
        mod = _load_mod()
        turn = self.tmp / ".local/state/acme-mac.turn"
        with patch.dict(os.environ, {"HOME": str(self.tmp)}):
            self.assertFalse(mod._mac_turn_held(), "no lock file: nothing changes")
            turn.parent.mkdir(parents=True)
            turn.touch()
            self.assertFalse(mod._mac_turn_held())
            job = subprocess.Popen(["lockf", "-k", "-s", "-t", "0", str(turn), "cat"], stdin=subprocess.PIPE)
            self._wait_for(mod._mac_turn_held)
            job.communicate()
            self.assertFalse(mod._mac_turn_held(), "free again when the job ends")

    # ---- Cross-OS child + grandchild death on runner SIGKILL ----
    def test_children_and_grandchildren_die_on_runner_sigkill(self) -> None:
        cpid_f, gpid_f = self.tmp / "c.pid", self.tmp / "g.pid"
        p = self._spawn([], ["sh", "-c", f"echo $$ > {cpid_f}; sleep 300 & echo $! > {gpid_f}; wait"])
        self._wait_for(lambda: cpid_f.exists() and gpid_f.exists() and cpid_f.read_text().strip() and gpid_f.read_text().strip())
        cpid, gpid = int(cpid_f.read_text().strip()), int(gpid_f.read_text().strip())

        def alive(pid: int) -> bool:
            try:
                os.kill(pid, 0)
                return True
            except ProcessLookupError:
                return False

        self.assertTrue(alive(cpid) and alive(gpid))
        p.send_signal(signal.SIGKILL)
        p.wait(timeout=60)
        assert p.stdout and p.stderr
        p.stdout.close()
        p.stderr.close()
        self._wait_for(lambda: not alive(cpid) and not alive(gpid))

    # ---- Age & size pruning of logs and durations ----
    def test_prune_logs_and_durations_by_age_and_size(self) -> None:
        ldir = self.state / "logs"
        ldir.mkdir(parents=True)
        old_log = ldir / "quiet-pass-old.log"
        old_log.write_bytes(b"x" * 1000)
        old_t = time.time() - 10 * 86400
        os.utime(old_log, (old_t, old_t))
        for i in range(3):
            p = ldir / f"quiet-pass-new-{i}.log"
            p.write_bytes(b"y" * 2048)
            mt = time.time() - (30 - i * 10)
            os.utime(p, (mt, mt))
        now = time.time()
        dur_data = {"expired": {"durs": [1.0], "ts": now - 30 * 86400}}
        for i in range(5):
            dur_data[f"k{i}"] = {"durs": [1.0], "ts": now - (50 - i * 5)}
        (self.state / "durations.json").write_text(json.dumps(dur_data), "utf-8")

        r = self._run([], ["true"], {
            "SISO_RUN_PRUNE_NOW": "1",
            "SISO_RUN_LOG_MAX_AGE_SEC": "86400",
            "SISO_RUN_LOG_MAX_BYTES": "3000",
            "SISO_RUN_DUR_MAX_ENTRIES": "2",
        })
        self.assertEqual(r.returncode, 0)
        self.assertFalse(old_log.exists(), "aged log was not pruned")
        rem_logs = list(ldir.glob("quiet-pass-new-*.log"))
        self.assertEqual(len(rem_logs), 1, f"expected size cap to keep 1 newest log, got {rem_logs}")
        self.assertEqual(rem_logs[0].name, "quiet-pass-new-2.log")
        durs_after = json.loads((self.state / "durations.json").read_text("utf-8"))
        self.assertNotIn("expired", durs_after)
        self.assertLessEqual(len(durs_after), 2)

    # ---- Red-team non-caching & quiet-pass parity controls ----
    def test_redteam_no_stale_pass_and_parity_controls(self) -> None:
        # 1. Gitignored fixture change
        (self.repo / ".gitignore").write_text("fix.json\n")
        (self.repo / "fix.json").write_text("ok\n")
        (self.repo / "t.py").write_text('import sys; sys.exit(0 if open("fix.json").read().strip()=="ok" else 1)\n')
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-qm", "x")
        self.assertEqual(self._run([], [sys.executable, "t.py"]).returncode, 0)
        (self.repo / "fix.json").write_text("bad\n")
        self.assertEqual(self._run([], [sys.executable, "t.py"]).returncode, 1)

        # 2. Side-effect script always runs
        (self.repo / "gen.sh").write_text("echo built > out\n")
        self.assertEqual(self._run([], ["sh", "gen.sh"]).returncode, 0)
        (self.repo / "out").unlink()
        self.assertEqual(self._run([], ["sh", "gen.sh"]).returncode, 0)
        self.assertTrue((self.repo / "out").is_file())

        # 3. HEAD commit change without tree change
        (self.repo / "h.py").write_text(
            'import subprocess,sys\n'
            'b=subprocess.run(["git","log","-1","--format=%s"],capture_output=True,text=True).stdout.strip()\n'
            'sys.exit(0 if b=="x" else 1)\n'
        )
        self.assertEqual(self._run([], [sys.executable, "h.py"]).returncode, 0)
        _git(self.repo, "commit", "-q", "--allow-empty", "-m", "bad")
        self.assertEqual(self._run([], [sys.executable, "h.py"]).returncode, 1)

        # 4. PATH tool swap
        p1, p2 = self.tmp / "p1", self.tmp / "p2"
        p1.mkdir(); p2.mkdir()
        for d, rc in ((p1, 0), (p2, 1)):
            t = d / "rt_tool"
            t.write_text(f"#!/bin/sh\nexit {rc}\n")
            t.chmod(0o755)
        (self.repo / "t.sh").write_text("#!/bin/sh\nrt_tool\n")
        base_path = os.environ.get("PATH", "")
        self.assertEqual(self._run([], ["sh", "t.sh"], {"PATH": f"{p1}:{base_path}"}).returncode, 0)
        self.assertEqual(self._run([], ["sh", "t.sh"], {"PATH": f"{p2}:{base_path}"}).returncode, 1)

        # 5. Exit codes (3, SIGKILL->137, missing->127), stdin=DEVNULL, zero phrase in real pass
        self.assertEqual(self._run([], ["sh", "-c", "exit 3"]).returncode, 3)
        self.assertEqual(self._run([], ["sh", "-c", "kill -9 $$"]).returncode, 137)
        self.assertEqual(self._run([], ["definitely_no_such_cmd_xyz"]).returncode, 127)
        r_in = subprocess.run([sys.executable, str(SCRIPT), "--", "cat"], input="hi\n",
                              cwd=self.repo, env=self._env(), capture_output=True, text=True, timeout=60)
        self.assertEqual(r_in.returncode, 0)
        self.assertTrue(r_in.stdout.startswith("PASS cat (0 lines hidden"), r_in.stdout)
        (self.repo / "test_zero_ok.py").write_text(
            'import unittest\nclass T(unittest.TestCase):\n'
            '    def test_a(self): print("collected 0 items in basket")\n'
        )
        r_z = self._run([], [sys.executable, "-B", "-m", "unittest", "test_zero_ok"])
        self.assertEqual(r_z.returncode, 0, r_z.stdout)


if __name__ == "__main__":
    unittest.main()
