#!/usr/bin/env python3
"""Regression tests for Wave-10 Track 1 non-interactive pager hardening.

Covers:
  1. Real PTY reproduction of a `limactl shell` + `git log` pager hang:
     - Unhardened invocation allocates a PTY and blocks waiting on the pager (times out).
     - Hardened invocation sets GIT_PAGER=cat, PAGER=cat, LESS=-FRX (and stdin=/dev/null where
       appropriate) and finishes immediately with full git log output.
  2. Behavioral verification of governed helper paths (stdin-ignoring and stdin-preserving).
  3. Static CI gate `bin/check-pager-hardening.py` passing on HEAD and failing on planted defects.
"""
from __future__ import annotations

import errno
import fcntl
import importlib.machinery
import importlib.util
import os
import pty
import select
import shutil
import stat
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
BIN = ROOT / "bin"


def _load_py(name: str, path: Path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _mkexec(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def _make_git_repo(d: Path, commits: int = 40) -> Path:
    repo = d / "repo"
    repo.mkdir()
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@t",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@t",
        GIT_CONFIG_NOSYSTEM="1",
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True, env=env)
    target = repo / "log.txt"
    for i in range(commits):
        target.write_text(f"entry {i}\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "log.txt"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", f"commit-{i}"], check=True, env=env)
    return repo


def _run_in_pty(cmd: list[str], env: dict[str, str], timeout: float = 2.0) -> tuple[bool, int | None, str]:
    """Run cmd attached to a real PTY (stdout+stderr+stdin). Returns (timed_out, rc, output)."""
    master, slave = pty.openpty()
    # Set a short terminal height so git treats output as requiring a pager.
    import struct
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 10, 80, 0, 0))
    proc = subprocess.Popen(
        cmd,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env=env,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave)
    chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                timed_out = proc.poll() is None
                if timed_out:
                    import signal
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                break
            r, _, _ = select.select([master], [], [], min(0.05, rem))
            if r:
                try:
                    data = os.read(master, 8192)
                except OSError as exc:
                    if exc.errno == errno.EIO:
                        break
                    raise
                if not data:
                    break
                chunks.append(data)
            elif proc.poll() is not None:
                # Drain any remaining bytes.
                while True:
                    r2, _, _ = select.select([master], [], [], 0.02)
                    if not r2:
                        break
                    try:
                        data = os.read(master, 8192)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                break
    finally:
        os.close(master)
    rc = proc.wait(timeout=2.0)
    return timed_out, (None if timed_out else rc), b"".join(chunks).decode("utf-8", errors="replace")


class TestPtyLimactlGitLogHang(unittest.TestCase):
    """Reproduces the real PTY limactl + git-log pager hang and proves hardening eliminates it."""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="siso-pager-pty-"))
        self.addCleanup(shutil.rmtree, self.d, True)
        self.repo = _make_git_repo(self.d, commits=30)
        # Blocking pager that acts like `less` opening /dev/tty to wait for 'q' when attached to a PTY.
        self.pager = _mkexec(
            self.d / "blocking-pager",
            """
printf 'PAGER-WAITING\\n'
# Real pagers (less/more) read keystrokes from /dev/tty, not git's output pipe on stdin.
IFS= read -r -n 1 _ < /dev/tty || true
""",
        )
        # Fake `limactl shell <vm> -- <cmd...>` that faithfully executes `<cmd...>` inside the PTY.
        self.limactl = _mkexec(
            self.d / "limactl",
            """
if [ "$1" = "shell" ]; then
  shift
  while [ "$#" -gt 0 ]; do
    if [ "$1" = "--" ]; then shift; break; fi
    shift
  done
  exec "$@"
fi
exit 2
""",
        )

    def test_unhardened_pty_limactl_git_log_hangs_on_pager(self):
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("GIT_PAGER", "PAGER", "LESS")
        }
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["HOME"] = str(self.d)
        env["TERM"] = "xterm-256color"
        env["PAGER"] = str(self.pager)
        timed_out, rc, out = _run_in_pty(
            [str(self.limactl), "shell", "acme-ci", "--", "git", "-C", str(self.repo), "log", "--oneline"],
            env=env,
            timeout=2.0,
        )
        self.assertTrue(timed_out, f"expected unhardened PTY git log to hang on pager, got rc={rc} out={out[:200]!r}")
        self.assertIn("PAGER-WAITING", out)

    def test_hardened_pty_limactl_git_log_completes_without_hanging(self):
        env = dict(os.environ)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["HOME"] = str(self.d)
        env["TERM"] = "xterm-256color"
        # Even if a hostile parent sets PAGER to the blocking pager, the guest env wrapper wins.
        env["PAGER"] = str(self.pager)
        env["GIT_PAGER"] = str(self.pager)
        timed_out, rc, out = _run_in_pty(
            [
                str(self.limactl),
                "shell",
                "acme-ci",
                "--",
                "env",
                "GIT_PAGER=cat",
                "PAGER=cat",
                "LESS=-FRX",
                "git",
                "-C",
                str(self.repo),
                "log",
                "--oneline",
            ],
            env=env,
            timeout=3.0,
        )
        self.assertFalse(timed_out, f"hardened PTY git log hung! out={out[:300]!r}")
        self.assertEqual(rc, 0, out)
        self.assertNotIn("PAGER-WAITING", out)
        self.assertIn("commit-29", out)
        self.assertIn("commit-0", out)

    def test_stdin_devnull_plus_pager_env_preserves_full_output_and_exits_zero(self):
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=str(self.d), TERM="xterm-256color", PAGER=str(self.pager))
        p = subprocess.run(
            [
                str(self.limactl),
                "shell",
                "acme-ci",
                "--",
                "env",
                "GIT_PAGER=cat",
                "PAGER=cat",
                "LESS=-FRX",
                "git",
                "-C",
                str(self.repo),
                "log",
                "--oneline",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5.0,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertNotIn("PAGER-WAITING", p.stdout)
        self.assertIn("commit-29", p.stdout)
        self.assertIn("commit-0", p.stdout)


class TestHelperPathsAndStdinPreservation(unittest.TestCase):
    """Verifies governed Python/JS/shell helpers enforce -T, pager env, and proper stdin semantics."""

    def test_pulse_remote_argv_disables_pty_and_preserves_via_and_sql_stdin(self):
        pulse = _load_py("pulse_mod", BIN / "pulse.py")
        rem = pulse.Remote("acme-mac-mini")
        argv = rem.argv("sqlite3 -readonly -json ~/.t3/userdata/state.sqlite")
        self.assertEqual(argv[:5], ["ssh", "-T", "-o", "BatchMode=yes", "-o"])
        self.assertIn("export GIT_PAGER=cat PAGER=cat LESS=-FRX;", argv[-1])
        self.assertNotIn("-n", argv[:6])

        # Stdin SQL payload must still be passed through.
        with mock.patch.object(pulse.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "[]", "")
            rem.execute("SELECT 1")
        kw = run.call_args[1]
        self.assertEqual(kw["input"], "SELECT 1;\n")
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")
        self.assertEqual(kw["env"]["PAGER"], "cat")
        self.assertEqual(kw["env"]["LESS"], "-FRX")

        # `via` wrapper stays unwrapped so house-specific wrappers receive the plain command.
        via_rem = pulse.Remote("partner-mini", via="/opt/partner/mini.sh")
        self.assertEqual(via_rem.argv("echo hi"), ["/opt/partner/mini.sh", "echo hi"])

    def test_fleet_ssh_target_and_probe_pair(self):
        fleet = _load_py("fleet_mod", BIN / "fleet.py")
        with mock.patch.object(fleet.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "user bob\nhostname box\n", "")
            self.assertEqual(fleet.ssh_target("alias"), "bob@box")
        kw = run.call_args[1]
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")

        with mock.patch.object(fleet.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "key=k\nrc=0\n", "")
            row = fleet.probe_pair("src", "dst", "user@dst")
        self.assertEqual(row["result"], "ok")
        argv, kw = run.call_args[0][0], run.call_args[1]
        self.assertIn("-T", argv)
        self.assertIn("export GIT_PAGER=cat PAGER=cat LESS=-FRX;", argv[-1])
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["LESS"], "-FRX")

    def test_tailnet_ssh_ok_uses_T_devnull_and_pager_env(self):
        tailnet = _load_py("tailnet_mod", BIN / "tailnet.py")
        with mock.patch.object(tailnet.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            self.assertEqual(tailnet.ssh_ok("mini"), "ok")
        argv, kw = run.call_args[0][0], run.call_args[1]
        self.assertIn("-T", argv)
        self.assertIn("export GIT_PAGER=cat PAGER=cat LESS=-FRX;", argv[-1])
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["PAGER"], "cat")

    def test_room_mini_disables_pty_and_preserves_mac_probe_stdin(self):
        room = _load_py("room_mod", BIN / "room.py")
        with mock.patch.object(room.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "free_gib=40\ncores=8\nload1=1\nmem_gib=8\nagents=0\ntests=0\n", "")
            res = room.mini()
        self.assertEqual(res["free_gib"], 40.0)
        argv, kw = run.call_args[0][0], run.call_args[1]
        self.assertIn("-T", argv)
        self.assertNotIn("-n", argv)
        self.assertIn("export GIT_PAGER=cat PAGER=cat LESS=-FRX; bash -s", argv[-1])
        self.assertEqual(kw["input"], room.MAC_PROBE)
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")

    def test_siso_machine_audit_lima_guest_env_and_devnull(self):
        mod = _load_py("machine_audit_mod", BIN / "siso-machine-audit")
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "/dev/vda1 100 40 60 40% /\n", "")
            mod._probe_lima_guest_disk("/fake/limactl", "worker-ci", {"PATH": "/usr/bin"})
        argv, kw = run.call_args[0][0], run.call_args[1]
        self.assertEqual(argv[:7], ["/fake/limactl", "shell", "worker-ci", "--", "env", "GIT_PAGER=cat", "PAGER=cat"])
        self.assertEqual(argv[7], "LESS=-FRX")
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")
        self.assertEqual(kw["env"]["PAGER"], "cat")
        self.assertEqual(kw["env"]["LESS"], "-FRX")

    def test_siso_vm_admit_list_all_vms_env_and_devnull(self):
        mod = _load_py("vm_admit_mod", BIN / "siso-vm-admit")
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(mod.shutil, "which", return_value=sys.executable), \
                 mock.patch.object(mod.subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, "", "")
                mod.list_all_vms([td])
        kw = run.call_args[1]
        self.assertIs(kw["stdin"], subprocess.DEVNULL)
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")
        self.assertEqual(kw["env"]["PAGER"], "cat")
        self.assertEqual(kw["env"]["LESS"], "-FRX")

    def test_context_compiler_env_sets_all_three_pager_vars(self):
        mod = _load_py("ctx_comp_mod", ROOT / "tools" / "control_plane" / "context_compiler.py")
        env = mod._env()
        self.assertEqual(env["GIT_PAGER"], "cat")
        self.assertEqual(env["PAGER"], "cat")
        self.assertEqual(env["LESS"], "-FRX")

    def test_quiet_pass_exports_noninteractive_pager_env_to_child(self):
        qp = BIN / "quiet-pass"
        with tempfile.TemporaryDirectory() as td:
            out_file = Path(td) / "env.txt"
            r = subprocess.run(
                [
                    sys.executable,
                    str(qp),
                    "--allow-empty",
                    "--",
                    sys.executable,
                    "-c",
                    f"import os; open({str(out_file)!r},'w').write(os.environ.get('GIT_PAGER','')+'|'+os.environ.get('PAGER','')+'|'+os.environ.get('LESS',''))",
                ],
                env=dict(os.environ, GIT_PAGER="less", PAGER="less", LESS=""),
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(out_file.read_text(encoding="utf-8"), "cat|cat|-FRX")

    def test_private_guest_runner_preserves_stdin_into_limactl_shell(self):
        """The runner only a private checkout has, named by its overlay. Without the overlay there is none to run."""
        runner = _load_py("check_pager_runner", BIN / "check-pager-hardening.py").PRIVATE.get("guest_runner")
        for script, payload in [(runner["script"], runner["payload"])] if runner else []:
            self._assert_runner_streams(script, payload)

    def _assert_runner_streams(self, script, payload):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "bin").mkdir()
            (d / "stub").mkdir()
            shutil.copy(BIN / script, d / "bin" / script)
            (d / "bin" / payload).write_text("#!/bin/sh\necho tidy-payload\n", encoding="utf-8")
            captured = d / "captured"
            argv_log = d / "argv"
            _mkexec(
                d / "stub" / "limactl",
                f"""
printf '%s\\n' "$*" >> "{argv_log}"
case "$*" in
  *{payload}.new*) cat > "{captured}" ;;
esac
""",
            )
            env = dict(os.environ, PATH=f"{d / 'stub'}:/usr/bin:/bin", HOME=str(d))
            r = subprocess.run(
                [str(d / "bin" / script), "floor"],
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("sudo env GIT_PAGER=cat PAGER=cat LESS=-FRX", argv_log.read_text(encoding="utf-8"))
            self.assertIn("tidy-payload", captured.read_text(encoding="utf-8"))

    def test_siso_agent_scope_dry_run_exits_zero(self):
        r = subprocess.run(
            ["bash", str(BIN / "siso-agent-scope"), "--dry-run", "--", "true"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemd-run", r.stdout)

    def test_siso_repo_vault_on_store_preserves_stdin_and_disables_pty(self):
        mod = _load_py("repo_vault_mod", BIN / "siso-repo-vault")
        with mock.patch.object(mod.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "", "")
            mod.on_store("vault", "echo hi", "a b")
        argv, kw = run.call_args[0][0], run.call_args[1]
        self.assertEqual(argv[:4], ["ssh", "-T", "-o", "BatchMode=yes"])
        self.assertIn("export GIT_PAGER=cat PAGER=cat LESS=-FRX;", argv[-1])
        self.assertEqual(kw["input"], "echo hi")
        self.assertNotIn("stdin", kw)
        self.assertEqual(kw["env"]["GIT_PAGER"], "cat")


class TestCheckPagerHardeningGate(unittest.TestCase):
    """Proves bin/check-pager-hardening.py passes on HEAD and bites planted regressions."""

    def test_only_a_public_copy_may_omit_private_scripts(self):
        checker = _load_py("check_pager", BIN / "check-pager-hardening.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skipped = []
            errors = checker.check_all(root, skipped=skipped)
            self.assertEqual(set(skipped), {"bin/seat-route", "bin/siso-owner-status"})
            self.assertTrue(any("bin/daily.py:1 [missing-file]" in e for e in errors))
            (root / "factory").mkdir()
            errors = checker.check_all(root)
            for path in skipped:
                self.assertTrue(any(f"{path}:1 [missing-file]" in e for e in errors))

    def test_gate_passes_on_repo_head(self):
        checker = _load_py("check_pager", BIN / "check-pager-hardening.py")
        errors = checker.check_all(ROOT)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_gate_fails_on_planted_unhardened_ssh_and_missing_env(self):
        checker = _load_py("check_pager_neg", BIN / "check-pager-hardening.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "bad.py"
            bad.write_text(
                'import subprocess\nsubprocess.run(["ssh", "-o", "BatchMode=yes", "host", "git log"])\n',
                encoding="utf-8",
            )
            errs = checker.check_file(root, {"path": "bad.py", "env": True, "ssh_T": True})
            self.assertTrue(any("pager-env-missing" in e for e in errs), errs)
            self.assertTrue(any("ssh-pty-enabled" in e for e in errs), errs)

    def test_gate_fails_on_planted_dash_n_for_stdin_streaming_helper(self):
        checker = _load_py("check_pager_neg2", BIN / "check-pager-hardening.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bad = root / "mini.sh"
            bad.write_text(
                "export GIT_PAGER=cat PAGER=cat LESS=-FRX\n"
                'on_mini() { ssh -T -n -o BatchMode=yes "$H" "$1"; }\n',
                encoding="utf-8",
            )
            errs = checker.check_file(root, {"path": "mini.sh", "env": True, "ssh_T": True, "preserve_stdin_re": r"^on_mini\(\)"})
            self.assertTrue(any("stdin-clobbered" in e for e in errs), errs)

    def test_cli_help_prints_usage_and_exits_zero(self):
        script = BIN / "check-pager-hardening.py"
        for flag in ("--help", "-h"):
            r = subprocess.run(
                [sys.executable, str(script), flag],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("usage:", r.stdout.lower())
            self.assertIn("root", r.stdout)
            self.assertNotIn("missing-file", r.stdout + r.stderr)
            self.assertEqual(r.stderr, "")

    def test_cli_unknown_flag_rejected_as_usage_error(self):
        script = BIN / "check-pager-hardening.py"
        r = subprocess.run(
            [sys.executable, str(script), "--definitely-not-a-flag"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("usage:", r.stderr.lower())
        self.assertNotIn("missing-file", r.stdout + r.stderr)

    def test_cli_explicit_root_argument_still_supported(self):
        script = BIN / "check-pager-hardening.py"
        r = subprocess.run(
            [sys.executable, str(script), str(ROOT)],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("PASS:", r.stdout)


if __name__ == "__main__":
    unittest.main()
