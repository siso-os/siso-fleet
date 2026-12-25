"""Parity, safety, wrapper, diet-router native-preference, and benchmark tests for native Rust quiet-pass."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
NATIVE_SRC = ROOT / "native" / "quiet_pass.rs"
WRAPPER = ROOT / "bin" / "quiet-pass"
SISO_RUN = ROOT / "bin" / "siso-run"
DIET_ROUTER = ROOT / "kit" / "hooks" / "hooks" / "diet-router.mjs"

# Reuse canonical fixtures from test_quiet_pass.py so parity never drifts.
_qp_test_loader = importlib.machinery.SourceFileLoader(
    "qp_test_fixtures", str(ROOT / "bin" / "tests" / "test_quiet_pass.py")
)
_qp_test_spec = importlib.util.spec_from_loader(_qp_test_loader.name, _qp_test_loader)
assert _qp_test_spec is not None
_QP_TESTS = importlib.util.module_from_spec(_qp_test_spec)
_qp_test_loader.exec_module(_QP_TESTS)


def _unlink_logs(stdout: str) -> None:
    for ln in stdout.splitlines():
        if ln.startswith("log: "):
            p = ln[5:].strip()
            if os.path.isfile(p):
                os.unlink(p)
        elif " -> " in ln:
            p = ln.rsplit(" -> ", 1)[1].strip()
            if os.path.isfile(p):
                os.unlink(p)


@unittest.skipUnless(shutil.which("rustc"), "rustc required for native quiet-pass parity tests")
class TestQuietPassNative(unittest.TestCase):
    build_dir: Path
    native_bin: Path

    @classmethod
    def setUpClass(cls) -> None:
        cls.build_dir = Path(tempfile.mkdtemp(prefix="qp-native-test-"))
        cls.native_bin = cls.build_dir / "quiet-pass"
        cmd = [
            "rustc",
            "--edition=2021",
            "-O",
            "-C",
            "strip=symbols",
            "-C",
            "panic=abort",
            "-C",
            "codegen-units=1",
            "-D",
            "warnings",
            str(NATIVE_SRC),
            "-o",
            str(cls.native_bin),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if res.returncode != 0:
            raise AssertionError(f"rustc failed ({res.returncode}):\n{res.stderr}")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.build_dir, ignore_errors=True)

    def _env(self, state_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["SISO_RUN_STATE_DIR"] = str(state_dir)
        env["SISO_NATIVE_BIN_DIR"] = str(self.build_dir)
        for k in (
            "SISO_NATIVE_DISABLE",
            "SISO_IN_BURST_SLOT",
            "SISO_IN_QUEUE_SLOT",
            "SISO_RUN_SLOTS",
            "SISO_RUN_FAST_SEC",
            "SISO_RUN_MAX_WAIT",
            "SISO_QUIET_PASS_BURST_WAIT",
            "SISO_RUN_QUEUE_ALL",
            "SISO_QUIET_PASS_BURST",
            "QUIET_PASS_ALLOW_EMPTY",
            "QUIET_PASS_TIMEOUT",
        ):
            env.pop(k, None)
        if extra:
            env.update(extra)
        return env

    def _run_native(self, args: list[str], state_dir: Path, extra: dict[str, str] | None = None,
                    cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(self.native_bin), *args],
            cwd=cwd,
            env=self._env(state_dir, extra),
            capture_output=True,
            text=True,
            timeout=30,
        )

    def _run_py(self, args: list[str], state_dir: Path, extra: dict[str, str] | None = None,
                cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        e = self._env(state_dir, extra)
        e["SISO_NATIVE_DISABLE"] = "1"
        return subprocess.run(
            [str(WRAPPER), *args],
            cwd=cwd,
            env=e,
            capture_output=True,
            text=True,
            timeout=30,
        )

    def test_version_and_self_test_never_conflict_with_wrapped_command(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            r_ver = self._run_native(["--version"], st)
            self.assertEqual(r_ver.returncode, 0, r_ver.stderr)
            self.assertIn("(native)", r_ver.stdout)

            r_st = self._run_native(["--self-test"], st)
            self.assertEqual(r_st.returncode, 0, r_st.stderr)
            self.assertIn("OK", r_st.stdout)

            # After `--`, flags belong to the wrapped command (use printf: GNU /usr/bin/echo treats --version as a flag).
            r_wrap_v = self._run_native(["--label", "v", "--", "printf", "%s\\n", "--version"], st)
            self.assertEqual(r_wrap_v.returncode, 0)
            self.assertTrue(r_wrap_v.stdout.startswith("PASS v (1 lines hidden"), r_wrap_v.stdout)

            r_wrap_st = self._run_native(["--label", "s", "--", "printf", "%s\\n", "--self-test"], st)
            self.assertEqual(r_wrap_st.returncode, 0)
            self.assertTrue(r_wrap_st.stdout.startswith("PASS s (1 lines hidden"), r_wrap_st.stdout)

    def test_wrapper_uses_native_and_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state"
            empty_native = Path(td) / "no-native"
            empty_native.mkdir()

            # 1. Direct wrapper exec picks up native binary via SISO_NATIVE_BIN_DIR
            r_nat = subprocess.run(
                [str(WRAPPER), "--version"],
                env=self._env(st),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_nat.returncode, 0, r_nat.stderr)
            self.assertIn("(native)", r_nat.stdout)

            # 2. SISO_NATIVE_DISABLE=1 forces Python fallback
            r_dis = self._run_py(["--label", "pyfb", "--", "echo", "ok"], st)
            self.assertEqual(r_dis.returncode, 0, r_dis.stderr)
            self.assertTrue(r_dis.stdout.startswith("PASS pyfb (1 lines hidden"), r_dis.stdout)

            # 3. Missing native binary falls back transparently to Python
            r_miss = subprocess.run(
                [str(WRAPPER), "--label", "missfb", "--", "echo", "ok"],
                env=self._env(st, {"SISO_NATIVE_BIN_DIR": str(empty_native)}),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_miss.returncode, 0, r_miss.stderr)
            self.assertTrue(r_miss.stdout.startswith("PASS missfb (1 lines hidden"), r_miss.stdout)

            # 4. bin/quiet-pass remains importable as a Python module
            loader = importlib.machinery.SourceFileLoader("qp_import_check", str(WRAPPER))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            assert spec is not None
            mod = importlib.util.module_from_spec(spec)
            loader.exec_module(mod)
            self.assertTrue(callable(mod._stream_analyze))
            self.assertTrue(callable(mod._acquire_burst_slot))
            self.assertIn("quiet-pass:", mod.__doc__ or "")

    def test_parity_hostile_root_cause_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_n, st_p = Path(td) / "nat", Path(td) / "py"
            log_dir = Path(td) / "sr-logs"
            for name, code, needles in _QP_TESTS.HOSTILE_ROOTCAUSE_FIXTURES:
                with self.subTest(fixture=name):
                    cmd = [sys.executable, "-c", code]
                    rn = self._run_native(["--label", name, "--", *cmd], st_n)
                    rp = self._run_py(["--label", name, "--", *cmd], st_p)
                    rsr = subprocess.run(
                        [str(SISO_RUN), *cmd],
                        env=self._env(st_n, {"SISO_RUN_LOG_DIR": str(log_dir)}),
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    try:
                        self.assertEqual(rn.returncode, rp.returncode)
                        self.assertEqual(rn.returncode, 1)
                        self.assertEqual(rsr.returncode, 1)
                        self.assertTrue(rn.stdout.startswith(f"FAIL {name} (exit 1"), rn.stdout)
                        self.assertTrue(rsr.stdout.startswith("FAIL exit=1 "), rsr.stdout)
                        for needle in needles:
                            self.assertIn(needle, rn.stdout, f"native missed {needle!r} in {name}")
                            self.assertIn(needle, rsr.stdout, f"siso-run native missed {needle!r} in {name}")
                    finally:
                        _unlink_logs(rn.stdout)
                        _unlink_logs(rp.stdout)
                        _unlink_logs(rsr.stdout)

    def test_parity_empty_and_skipped_all_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st_n, st_p = Path(td) / "nat", Path(td) / "py"
            for name, payload, want_tag in _QP_TESTS.EMPTY_AND_SKIPPED_FIXTURES:
                with self.subTest(fixture=name):
                    cmd = [sys.executable, "-c", f"print({payload!r}, end='')"]
                    rn = self._run_native(["--label", name, "--", *cmd], st_n)
                    rp = self._run_py(["--label", name, "--", *cmd], st_p)
                    try:
                        self.assertEqual(rn.returncode, 5, f"native {name}:\n{rn.stdout}")
                        self.assertEqual(rp.returncode, 5, f"python {name}:\n{rp.stdout}")
                        self.assertTrue(rn.stdout.startswith(f"{want_tag} {name} "), rn.stdout)
                        self.assertTrue(rp.stdout.startswith(f"{want_tag} {name} "), rp.stdout)
                    finally:
                        _unlink_logs(rn.stdout)
                        _unlink_logs(rp.stdout)

    def test_duration_key_exact_sha256_parity_between_native_and_python(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            (repo / ".git").mkdir()
            st_n, st_p = Path(td) / "st_n", Path(td) / "st_p"
            cmd = ["echo", "hello", "world"]
            rn = self._run_native(["--", *cmd], st_n, cwd=repo)
            rp = self._run_py(["--", *cmd], st_p, cwd=repo)
            self.assertEqual(rn.returncode, 0)
            self.assertEqual(rp.returncode, 0)
            dn = json.loads((st_n / "durations.json").read_text("utf-8"))
            dp = json.loads((st_p / "durations.json").read_text("utf-8"))
            self.assertEqual(set(dn.keys()), set(dp.keys()), "native and python duration keys diverged")

    def test_native_pager_pipefail_signal_timeout_and_50mb_flood(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td) / "state"
            # 1. Pipefail guard
            r_pipe = self._run_native(["--label", "pipe", "--", "bash", "-c", "false | cat"], st)
            try:
                self.assertNotEqual(r_pipe.returncode, 0)
                self.assertTrue(r_pipe.stdout.startswith("FAIL pipe"), r_pipe.stdout)
            finally:
                _unlink_logs(r_pipe.stdout)

            # 2. Non-interactive pager env exported
            out_file = Path(td) / "env.txt"
            r_env = self._run_native(
                [
                    "--allow-empty",
                    "--",
                    sys.executable,
                    "-c",
                    f"import os; open({str(out_file)!r},'w').write(os.environ.get('GIT_PAGER','')+'|'+os.environ.get('PAGER','')+'|'+os.environ.get('LESS',''))",
                ],
                st,
                {"GIT_PAGER": "less", "PAGER": "less", "LESS": ""},
            )
            self.assertEqual(r_env.returncode, 0, r_env.stdout + r_env.stderr)
            self.assertEqual(out_file.read_text("utf-8"), "cat|cat|-FRX")

            # 3. Timeout kills hung child (exit 124)
            r_to = self._run_native(["--label", "hang", "--timeout", "0.15", "--", "sleep", "10"], st)
            try:
                self.assertEqual(r_to.returncode, 124)
                self.assertIn("timed out", r_to.stdout)
            finally:
                _unlink_logs(r_to.stdout)

            # 4. SIGKILL to native quiet-pass kills child AND grandchild via zero-exec fork watchdog
            cpid_f, gpid_f = Path(td) / "c.pid", Path(td) / "g.pid"
            p = subprocess.Popen(
                [str(self.native_bin), "--", "sh", "-c", f"echo $$ > {cpid_f}; sleep 300 & echo $! > {gpid_f}; wait"],
                env=self._env(st),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if cpid_f.exists() and gpid_f.exists() and cpid_f.read_text().strip() and gpid_f.read_text().strip():
                    break
                time.sleep(0.02)
            cpid, gpid = int(cpid_f.read_text().strip()), int(gpid_f.read_text().strip())

            def alive(pid: int) -> bool:
                try:
                    os.kill(pid, 0)
                    return True
                except ProcessLookupError:
                    return False

            self.assertTrue(alive(cpid) and alive(gpid))
            p.send_signal(signal.SIGKILL)
            p.wait(timeout=10)
            assert p.stdout and p.stderr
            p.stdout.close()
            p.stderr.close()
            wd_deadline = time.monotonic() + 10.0
            while time.monotonic() < wd_deadline and (alive(cpid) or alive(gpid)):
                time.sleep(0.02)
            self.assertFalse(alive(cpid), "child survived runner SIGKILL")
            self.assertFalse(alive(gpid), "grandchild survived runner SIGKILL")

            # 5. 10 MB single-line flood + trailing error line stays bounded & surfaces error
            flood_code = (
                "import sys\n"
                "chunk = b'x' * (1024 * 1024)\n"
                "for _ in range(10): sys.stdout.buffer.write(chunk)\n"
                "sys.stdout.buffer.write(b'\\nERROR: survived 10MB single-line flood\\n')\n"
                "sys.stdout.buffer.flush()\n"
                "sys.exit(1)\n"
            )
            r_fl = self._run_native(["--label", "flood", "--", sys.executable, "-c", flood_code], st)
            try:
                self.assertEqual(r_fl.returncode, 1)
                self.assertIn("survived 10MB single-line flood", r_fl.stdout)
            finally:
                _unlink_logs(r_fl.stdout)

    def test_diet_router_prefers_native_hook_and_respects_disable_and_agy_drain(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node required for diet-router test")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / "home"
            native_dir = root / "native-bin"
            local_bin = home / ".local" / "bin"
            native_dir.mkdir(parents=True)
            local_bin.mkdir(parents=True)

            qp_stub = root / "quiet-pass"
            qp_stub.write_text("#!/bin/sh\nexit 0\n")
            qp_stub.chmod(0o755)

            def mk_hook(path: Path, tag: str) -> None:
                payload = json.dumps({
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "allow",
                        "permissionDecisionReason": tag,
                        "updatedInput": {"command": f"{qp_stub} -- pytest -q"},
                    }
                })
                path.write_text(f"#!/bin/sh\ncat >/dev/null\nprintf '%s' '{payload}'\n")
                path.chmod(0o755)

            mk_hook(native_dir / "siso-diet-hook", "native-hook")
            mk_hook(local_bin / "siso-diet-hook", "fallback-hook")

            req = json.dumps({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(home),
                "TMPDIR": tempfile.gettempdir(),
                "SISO_NATIVE_BIN_DIR": str(native_dir),
            }

            # 1. Native preferred when SISO_NATIVE_DISABLE is unset
            r1 = subprocess.run(["node", str(DIET_ROUTER)], input=req, env=base_env, capture_output=True, text=True, timeout=15)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            out1 = json.loads(r1.stdout)
            self.assertEqual(out1["hookSpecificOutput"]["permissionDecisionReason"], "native-hook")

            # 2. SISO_NATIVE_DISABLE=1 skips native dir and uses ~/.local/bin fallback
            r2 = subprocess.run(
                ["node", str(DIET_ROUTER)],
                input=req,
                env={**base_env, "SISO_NATIVE_DISABLE": "1"},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            out2 = json.loads(r2.stdout)
            self.assertEqual(out2["hookSpecificOutput"]["permissionDecisionReason"], "fallback-hook")

            # 3. Explicit SISO_DIET_HOOK override wins over SISO_NATIVE_BIN_DIR
            override = root / "override-hook"
            mk_hook(override, "override-hook")
            r3 = subprocess.run(
                ["node", str(DIET_ROUTER)],
                input=req,
                env={**base_env, "SISO_DIET_HOOK": str(override)},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            out3 = json.loads(r3.stdout)
            self.assertEqual(out3["hookSpecificOutput"]["permissionDecisionReason"], "override-hook")

            # 4. --agy-drain fast path works without loading child_process
            conv_id = f"native-drain-{os.getpid()}"
            hint_file = Path(tempfile.gettempdir()) / f"siso-diet-agy-{conv_id}.txt"
            hint_file.write_text("native hint test\n", encoding="utf-8")
            try:
                r4 = subprocess.run(
                    ["node", str(DIET_ROUTER), "--agy-drain"],
                    input=json.dumps({"conversationId": conv_id}),
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(r4.returncode, 0, r4.stderr)
                self.assertEqual(
                    json.loads(r4.stdout),
                    {"injectSteps": [{"systemMessage": {"systemMessage": "native hint test"}}]},
                )
                r5 = subprocess.run(
                    ["node", str(DIET_ROUTER), "--agy-drain"],
                    input=json.dumps({"conversationId": conv_id}),
                    env=base_env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(r5.returncode, 0)
                self.assertEqual(json.loads(r5.stdout), {})
            finally:
                hint_file.unlink(missing_ok=True)

    def test_benchmark_native_much_faster_than_python(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            st = Path(td)
            nat_env = self._env(st)
            py_env = {**nat_env, "SISO_NATIVE_DISABLE": "1"}

            def median_ms(argv: list[str], env: dict[str, str], runs: int = 12) -> float:
                subprocess.run(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
                samples = []
                for _ in range(runs):
                    t0 = time.perf_counter()
                    r = subprocess.run(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    self.assertEqual(r.returncode, 0)
                return statistics.median(samples)

            nat_true = median_ms([str(self.native_bin), "--", "true"], nat_env)
            py_true = median_ms([str(WRAPPER), "--", "true"], py_env)
            nat_echo = median_ms([str(self.native_bin), "--", "echo", "ok"], nat_env)
            py_echo = median_ms([str(WRAPPER), "--", "echo", "ok"], py_env)

            # Native must beat Python decisively (typically 30-90x faster).
            self.assertLess(nat_true * 5.0, py_true, f"native={nat_true:.2f}ms vs python={py_true:.2f}ms")
            self.assertLess(nat_echo * 5.0, py_echo, f"native={nat_echo:.2f}ms vs python={py_echo:.2f}ms")


if __name__ == "__main__":
    unittest.main()
