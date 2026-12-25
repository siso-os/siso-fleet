#!/usr/bin/env python3
"""Dedicated tests for FD-37 (runtime audit effective branch/head/drift + dirty release refusal),
FD-38 (host-native Linux/macOS service failure detection once + explicit unavailable/unsupported probes),
and FD-39 (factory-daily Linux root fix, cutoff, stage isolation, atomic refresh preserving prior date on failure)."""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

BIN = Path(__file__).resolve().parent.parent
REPO = BIN.parent
sys.path.insert(0, str(REPO / "tools"))

from control_plane import friction as F  # noqa: E402

_rs_loader = importlib.machinery.SourceFileLoader("siso_runtime_sync_fd37", str(BIN / "siso-runtime-sync"))
_rs_spec = importlib.util.spec_from_loader("siso_runtime_sync_fd37", _rs_loader)
rs = importlib.util.module_from_spec(_rs_spec)
_rs_loader.exec_module(rs)

_daily_spec = importlib.util.spec_from_file_location("daily_fd39", str(BIN / "daily.py"))
daily = importlib.util.module_from_spec(_daily_spec)
with mock.patch.dict(os.environ, SISO_OVERLAY=str(BIN / "tests/fixtures/overlay")):   # its own houses, not the fleet's
    _daily_spec.loader.exec_module(daily)

GIT_ENV = dict(
    os.environ,
    GIT_CONFIG_GLOBAL=os.devnull,
    GIT_CONFIG_NOSYSTEM="1",
    GIT_AUTHOR_NAME="test",
    GIT_AUTHOR_EMAIL="test@example.invalid",
    GIT_COMMITTER_NAME="test",
    GIT_COMMITTER_EMAIL="test@example.invalid",
)
OMARCHY_URL = "https://github.com/sisodias/siso-omarchy.git"
CANARY = "CANARY-PRIVATE-CMDLINE-sk-99999"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
        env=GIT_ENV,
    ).stdout.strip()


def make_repo(path: Path, files: dict, url: str = OMARCHY_URL, commits: int = 1) -> list:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "remote", "add", "origin", url)
    shas = []
    for n in range(commits):
        for rel, text in files.items():
            f = path / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text if n == 0 else f"{text}# rev {n}\n")
            if rel.startswith("bin/"):
                f.chmod(0o755)
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", f"c{n}")
        shas.append(git(path, "rev-parse", "HEAD"))
    git(path, "update-ref", "refs/remotes/origin/main", shas[-1])
    return shas


class FD37RuntimeAuditTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.home = Path(self._td.name) / "home"
        self.ws = self.home / "SISO_Workspace"
        self.projects = self.home / "Projects"
        self.bin = self.home / ".local" / "bin"
        self.share = self.home / ".local" / "share"
        self.bin.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        self.src = self.ws / "_data" / "worktrees" / "siso-os" / "main"
        self.shas = make_repo(
            self.src,
            {
                "bin/siso-brief": "#!/usr/bin/env python3\nprint('v2')\n",
                "bin/siso-map.mjs": "#!/usr/bin/env node\nconsole.log('map')\n",
                "README.md": "siso-os\n",
            },
            commits=2,
        )
        # Seed a stale managed copy of siso-brief so promotion refusal is observable.
        root = self.share / "siso-brief"
        (root / "scripts").mkdir(parents=True)
        (root / rs.MARKER).touch()
        self.copy = root / "scripts" / "siso-brief"
        self.copy.write_text("#!/usr/bin/env python3\nprint('v1')\n")
        self.copy.chmod(0o755)
        (self.bin / "siso-brief").symlink_to(self.copy)

    def env(self, **kw):
        kw.setdefault("skip", ("daemon", "disk"))
        return rs.Env(self.home, self.ws, self.projects, real_home=Path("/nonexistent-real-home"), **kw)

    def test_audit_reports_effective_branch_head_and_clean_drift(self):
        env = self.env()
        rep = rs.report(env, rs.collect(env), 0.0)
        src = rep["source"]
        self.assertTrue(src["verified"])
        self.assertEqual(src["branch"], "main")
        self.assertEqual(src["head"], self.shas[-1])
        self.assertEqual(src["origin_main"], self.shas[-1])
        self.assertEqual((src["ahead"], src["behind"], src["dirty"], src["dirty_count"]), (0, 0, False, 0))
        self.assertEqual(src["drift"]["status"], "clean")
        self.assertEqual(src["drift"]["reasons"], [])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rs.print_report(rep)
        text = buf.getvalue()
        self.assertIn("branch main", text)
        self.assertIn(self.shas[-1][:12], text)
        self.assertIn("verified", text)

    def test_dirty_checkout_refused_as_release_source_even_for_non_tool_files(self):
        # Even a dirty README.md or untracked file makes the checkout unverified and refuses promotion.
        (self.src / "README.md").write_text("local edit\n")
        env = self.env()
        items = rs.collect(env)
        rep = rs.report(env, items, 0.0)
        src = rep["source"]
        self.assertFalse(src["verified"])
        self.assertTrue(src["dirty"])
        self.assertEqual(src["dirty_count"], 1)
        self.assertIn("README.md", src["dirty_paths"])
        self.assertEqual(src["drift"]["status"], "drifted")
        self.assertIn("dirty:1", src["drift"]["reasons"])
        self.assertIn("dirty", src["why"])
        by_id = {i["id"]: i for i in items}
        self.assertEqual(by_id["bin.source-unverified"]["severity"], "error")
        self.assertFalse(by_id["bin.stale.siso-brief"]["auto_fix"])
        res = rs.apply(self.env(), dry=False, backup_root=None)
        self.assertEqual(res["changed"], 0)
        self.assertIn("v1", self.copy.read_text(), "dirty checkout must never promote into ~/.local/bin")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rs.print_report(rep)
        self.assertIn("REFUSED", buf.getvalue())

    def test_dirty_main_falls_through_to_verified_live_release(self):
        # Put worktrees/siso-os/main on a dirty feature branch, and provide a clean detached siso-os-live.
        git(self.src, "switch", "-q", "-c", "feat/agency-control-plane-v0")
        (self.src / "README.md").write_text("dirty feature work\n")
        live = self.share / "siso-os-live"
        live_shas = make_repo(
            live,
            {
                "bin/siso-brief": "#!/usr/bin/env python3\nprint('v2-live')\n",
                "bin/siso-map.mjs": "#!/usr/bin/env node\nconsole.log('map')\n",
            },
        )
        git(live, "checkout", "-q", "--detach", "HEAD")

        env = self.env()
        items = rs.collect(env)
        rep = rs.report(env, items, 0.0)
        self.assertTrue(rep["source"]["verified"])
        self.assertEqual(rep["source"]["path"], str(live.resolve()))
        self.assertEqual(rep["source"]["branch"], "(detached)")
        self.assertEqual(rep["source"]["head"], live_shas[-1])
        self.assertEqual(rep["source"]["drift"]["status"], "clean")

    def test_audit_reports_ahead_behind_and_feature_branch_drift(self):
        # Create a commit ahead of origin/main while 1 behind origin/main (diverged main).
        git(self.src, "reset", "-q", "--hard", self.shas[0])
        (self.src / "local.txt").write_text("ahead commit\n")
        git(self.src, "add", "local.txt")
        git(self.src, "commit", "-q", "-m", "local ahead")
        head = git(self.src, "rev-parse", "HEAD")

        env = self.env()
        items = rs.collect(env)
        rep = rs.report(env, items, 0.0)
        src = rep["source"]
        self.assertFalse(src["verified"])
        self.assertEqual((src["branch"], src["head"], src["ahead"], src["behind"]), ("main", head, 1, 1))
        self.assertIn("ahead:1", src["drift"]["reasons"])
        self.assertIn("behind:1", src["drift"]["reasons"])


class FD38FrictionServiceFailureTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)

    def test_linux_failed_user_service_appears_once_without_leaking_description(self):
        systemd_out = (
            f"● factory-daily.service loaded failed failed Factory morning {CANARY}\n"
            "factory-daily.service loaded failed failed duplicate entry\n"
            "UNIT LOAD ACTIVE SUB DESCRIPTION\n"
            "2 loaded units listed.\n"
        )
        rep = F.report(
            days=7,
            top=10,
            t3_db=os.path.join(self._td.name, "missing.sqlite"),
            sessions_dirs=[os.path.join(self._td.name, "no-sessions")],
            corrections_paths=[os.path.join(self._td.name, "no-corr.jsonl")],
            disk_path=self._td.name,
            systemd_text=systemd_out,
            system="Linux",
        )
        m = rep["machine"]
        self.assertEqual(m["os"], "Linux")
        self.assertEqual(m["service_manager"], "systemd-user")
        self.assertEqual(m["service_probe"], {"manager": "systemd-user", "status": "ok", "available": True, "reason": None})
        self.assertEqual([u["unit"] for u in m["failed_systemd_units"]], ["factory-daily.service"])
        self.assertEqual([s["unit"] for s in m["failed_services"]], ["factory-daily.service"])
        self.assertEqual(m["failed_launch_agents"], [])
        matches = [q for q in rep["action_queue"] if "factory-daily.service" in q["sink"]]
        self.assertEqual(len(matches), 1, "Linux failed user service must appear exactly once")
        self.assertIn("systemctl --user status factory-daily.service", matches[0]["fix"])
        self.assertNotIn(CANARY, json.dumps(rep))
        rendered = F.render(rep)
        self.assertNotIn(CANARY, rendered)
        self.assertIn("failing services (systemd-user) 1", rendered)

    def test_macos_failed_launch_agent_appears_once(self):
        launchctl_out = (
            "PID\tStatus\tLabel\n"
            "-\t0\tcom.siso.ok\n"
            "-\t1\tcom.siso.broken\n"
            "-\t1\tcom.siso.broken\n"
            "-\t5\tcom.unrelated.app\n"
        )
        rep = F.report(
            days=7,
            top=10,
            t3_db=os.path.join(self._td.name, "missing.sqlite"),
            sessions_dirs=[os.path.join(self._td.name, "no-sessions")],
            corrections_paths=[os.path.join(self._td.name, "no-corr.jsonl")],
            disk_path=self._td.name,
            launchctl_text=launchctl_out,
            system="Darwin",
        )
        m = rep["machine"]
        self.assertEqual(m["os"], "Darwin")
        self.assertEqual(m["service_manager"], "launchd")
        self.assertEqual(m["service_probe"]["status"], "ok")
        self.assertEqual([a["label"] for a in m["failed_launch_agents"]], ["com.siso.broken"])
        self.assertEqual([s["unit"] for s in m["failed_services"]], ["com.siso.broken"])
        self.assertEqual(m["failed_systemd_units"], [])
        matches = [q for q in rep["action_queue"] if "com.siso.broken" in q["sink"]]
        self.assertEqual(len(matches), 1, "macOS failed launch agent must appear exactly once")
        self.assertIn("launchctl kickstart", matches[0]["fix"])

    def test_unavailable_and_unsupported_probes_are_marked_explicitly(self):
        def boom(_argv):
            raise FileNotFoundError("systemctl")

        rep_unavail = F.report(
            days=7, top=5,
            t3_db=os.path.join(self._td.name, "m.sqlite"),
            sessions_dirs=[os.path.join(self._td.name, "s")],
            corrections_paths=[os.path.join(self._td.name, "c")],
            disk_path=self._td.name,
            system="Linux",
            run_probe=boom,
        )
        probe = rep_unavail["machine"]["service_probe"]
        self.assertEqual((probe["status"], probe["available"]), ("unavailable", False))
        self.assertIn("FileNotFoundError", probe["reason"])
        self.assertIn("service probe unavailable", F.render(rep_unavail))

        def bad_exit(argv):
            return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")

        rep_bus = F.report(
            days=7, top=5,
            t3_db=os.path.join(self._td.name, "m.sqlite"),
            sessions_dirs=[os.path.join(self._td.name, "s")],
            corrections_paths=[os.path.join(self._td.name, "c")],
            disk_path=self._td.name,
            system="Linux",
            run_probe=bad_exit,
        )
        self.assertEqual(rep_bus["machine"]["service_probe"]["status"], "unavailable")

        rep_unsup = F.report(
            days=7, top=5,
            t3_db=os.path.join(self._td.name, "m.sqlite"),
            sessions_dirs=[os.path.join(self._td.name, "s")],
            corrections_paths=[os.path.join(self._td.name, "c")],
            disk_path=self._td.name,
            system="FreeBSD",
        )
        self.assertEqual(rep_unsup["machine"]["service_manager"], "unsupported")
        self.assertEqual(rep_unsup["machine"]["service_probe"]["status"], "unsupported")
        self.assertFalse(rep_unsup["machine"]["service_probe"]["available"])
        self.assertIn("service probe unsupported", F.render(rep_unsup))


class FD39DailyFreshnessAndAtomicRefreshTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name) / "repo"
        self.out = Path(self._td.name) / "board"
        (self.root / "factory" / "lanes").mkdir(parents=True)
        self.out.mkdir(parents=True)
        self.saved = {
            k: getattr(daily, k)
            for k in (
                "R", "OUT_DIR", "LOG", "STATUS", "LATEST", "INTENT",
                "stopped_line", "corrections_line",
                "mini_disk_line", "laptop_disk_line", "fleet_block",
                "cost_block", "landing_block", "read_quota", "backlog_line",
                "NOW", "YDAY",
            )
        }
        daily.R = str(self.root)
        daily.OUT_DIR = str(self.out)
        daily.LOG = str(self.out / "daily.jsonl")
        daily.STATUS = str(self.out / "status.json")
        daily.LATEST = str(self.out / "daily-latest.md")
        daily.INTENT = str(self.root / "intent.json")
        (self.root / "intent.json").write_text("{}\n")   # neither list: the page names the two it looked for
        lists = re.search(r"no list under (\w+) or (\w+)", daily.intent_waits()[2]).groups()
        (self.root / "intent.json").write_text(json.dumps(dict.fromkeys(lists, [])) + "\n")
        daily.read_quota = lambda: ([], "stub")
        daily.backlog_line = lambda: "- **Review backlog:** stub"
        daily.stopped_line = lambda: "0 of 1 at 06:30Z"
        daily.corrections_line = lambda: "- corrections: stub"
        daily.mini_disk_line = daily.laptop_disk_line = lambda: []
        daily.fleet_block = lambda: ["## The fleet", ""]
        daily.cost_block = lambda: ["## Cost per clean PR (7 days)", ""]
        daily.landing_block = lambda: ["## Landing (last 24 h)", "", "- **ACME:** landed 1 in 24 h · 0 ready · 0 drafts · owner busy", ""]

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(daily, k, v)

    def _seed_factory_data(self, at_iso: str):
        houses = {n: {"live": {}, "releases": [], "broke": [], "not_live_yet": []} for n in ("ACME", "Ørn B", "SISO")}
        (self.root / "factory" / "releases.json").write_text(json.dumps({"measured_at": at_iso, "houses": houses}))
        (self.root / "factory" / "asks.json").write_text(
            json.dumps({"measured_at": at_iso, "houses": {n: {"days": {}} for n in houses}, "calls_to_agent_zero": {}})
        )

    @unittest.skipUnless((REPO / "factory").is_dir(), "no files/ in a public copy")
    def test_factory_daily_unit_template_targets_verified_live_release(self):
        unit = (REPO / "files" / "home" / ".config" / "systemd" / "user" / "factory-daily.service").read_text()
        self.assertIn("ExecStart=/usr/bin/python3 %h/.local/share/siso-os-live/bin/daily.py", unit)
        self.assertNotIn("%h/Projects/siso-os/bin/daily.py", unit)

    def test_resolve_read_cmd_skips_broken_wrapper_and_prefers_installed_share(self):
        fake_home = Path(self._td.name) / "fake_home"
        broken_wrapper = fake_home / ".local" / "bin" / "siso-read"
        broken_wrapper.parent.mkdir(parents=True)
        broken_wrapper.write_text('#!/bin/sh\nexec node "/nonexistent/worktree/siso-read.mjs" "$@"\n')
        broken_wrapper.chmod(0o755)
        missing_read = str(fake_home / "gone" / "siso-read.mjs")

        # Without any installed copy, broken wrapper is skipped and an explicit resolve error is returned.
        cmd, err = daily.resolve_read_cmd(env={}, home=str(fake_home), read_path=missing_read,
                                          which=lambda c: str(broken_wrapper) if c == "siso-read" else None)
        self.assertIsNone(cmd)
        self.assertIn("siso-read not installed", err)

        # Installing into ~/.local/share/siso-read resolves cleanly.
        share_mjs = fake_home / ".local" / "share" / "siso-read" / "agents" / "harness" / "read" / "siso-read.mjs"
        share_mjs.parent.mkdir(parents=True)
        share_mjs.write_text("// siso-read\n")
        cmd2, err2 = daily.resolve_read_cmd(env={}, home=str(fake_home), read_path=missing_read,
                                            which=lambda c: str(broken_wrapper) if c == "siso-read" else None)
        self.assertEqual(cmd2, ["node", str(share_mjs)])
        self.assertIsNone(err2)

    def test_publish_isolates_add_stage_failure_without_running_deploy(self):
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            trace = "Error: Cannot find module '/missing/siso-read.mjs'\n    at wrapModuleLoad\nNode.js v22.23.5\n"
            return subprocess.CompletedProcess(argv, 1, "", trace)

        ok, why = daily.publish("/tmp/page.md", day="2026-12-12", read_cmd=["node", "/fake/siso-read.mjs"], runner=fake_run)
        self.assertFalse(ok)
        self.assertEqual(len(calls), 1, "must stop immediately after failing add stage without calling deploy")
        self.assertIn("publish:add(factory-today)", why)
        self.assertIn("Cannot find module", why)
        self.assertNotIn("Node.js v22", why)

    def test_two_successive_daily_outputs_have_fresh_cutoffs_and_separate_timer_health(self):
        t1 = datetime(2026, 12, 12, 6, 30, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 13, 6, 30, 0, tzinfo=timezone.utc)
        self._seed_factory_data("2026-12-12T06:00:00Z")
        timer_ok = lambda: {
            "available": True, "status": "ok", "service_state": "inactive", "service_result": "success",
            "last_exit_status": 0, "last_exit_at": None, "timer_state": "active", "next_trigger": None, "reason": None,
        }

        buf1 = io.StringIO()
        with contextlib.redirect_stdout(buf1):
            rc1 = daily.run_daily(
                argv=["--no-measure"], now=t1, out_dir=str(self.out),
                publish_fn=lambda p, d: (True, "signed-out 302"), timer_fn=timer_ok,
            )
        self.assertEqual(rc1, 0)
        p1 = (self.out / "daily-2026-12-11.md").read_text()
        self.assertIn("Data cutoff 2026-12-12T06:30:00Z", p1)
        self.assertIn("- **Data cutoff:** 2026-12-12T06:30:00Z.", p1)
        self.assertIn("- **Last successful publication:** UNKNOWN", p1)
        self.assertIn("- **Timer health (factory-daily):** timer active; service inactive (result success, exit 0).", p1)

        self._seed_factory_data("2026-12-13T06:00:00Z")
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc2 = daily.run_daily(
                argv=["--no-measure"], now=t2, out_dir=str(self.out),
                publish_fn=lambda p, d: (True, "signed-out 302"), timer_fn=timer_ok,
            )
        self.assertEqual(rc2, 0)
        p2 = (self.out / "daily-2026-12-12.md").read_text()
        self.assertIn("Data cutoff 2026-12-13T06:30:00Z", p2)
        self.assertIn("- **Last successful publication:** day 2026-12-11 (cutoff 2026-12-12T06:30:00Z", p2)
        self.assertIn("- **Timer health (factory-daily):** timer active", p2)
        self.assertEqual((self.out / "daily-latest.md").read_text(), p2)
        st = json.loads((self.out / "status.json").read_text())
        self.assertEqual((st["last_success"]["day"], st["last_success"]["cutoff_at"]), ("2026-12-12", "2026-12-13T06:30:00Z"))
        self.assertEqual((st["last_published"]["day"], st["last_published"]["cutoff_at"]), ("2026-12-12", "2026-12-13T06:30:00Z"))
        log_rows = [json.loads(ln) for ln in (self.out / "daily.jsonl").read_text().splitlines() if ln.strip()]
        self.assertEqual([r["cutoff_at"] for r in log_rows], ["2026-12-12T06:30:00Z", "2026-12-13T06:30:00Z"])

    def test_failed_refresh_keeps_previous_date_visible_atomically(self):
        t1 = datetime(2026, 12, 12, 6, 30, 0, tzinfo=timezone.utc)
        t2 = datetime(2026, 12, 13, 6, 30, 0, tzinfo=timezone.utc)
        self._seed_factory_data("2026-12-12T06:00:00Z")
        timer_fail = lambda: {
            "available": True, "status": "failed", "service_state": "failed", "service_result": "exit-code",
            "last_exit_status": 1, "last_exit_at": None, "timer_state": "active", "next_trigger": None, "reason": None,
        }

        with contextlib.redirect_stdout(io.StringIO()):
            rc1 = daily.run_daily(
                argv=["--no-measure"], now=t1, out_dir=str(self.out),
                publish_fn=lambda p, d: (True, "signed-out 302"), timer_fn=timer_fail,
            )
        self.assertEqual(rc1, 0)
        prior_latest = (self.out / "daily-latest.md").read_text()
        self.assertIn("# Factory: 2026-12-11", prior_latest)

        # Next day publish fails -> prior date must remain visible in daily-latest.md and status.json.
        self._seed_factory_data("2026-12-13T06:00:00Z")
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = daily.run_daily(
                argv=["--no-measure"], now=t2, out_dir=str(self.out),
                publish_fn=lambda p, d: (False, "publish:resolve: siso-read not installed"), timer_fn=timer_fail,
            )
        self.assertEqual(rc2, 1)
        self.assertFalse((self.out / "daily-2026-12-12.md").exists(), "failed refresh must not publish new dated file")
        self.assertEqual((self.out / "daily-latest.md").read_text(), prior_latest)
        self.assertEqual([p.name for p in self.out.glob("*.tmp")], [], "no staging temp files left behind")
        st = json.loads((self.out / "status.json").read_text())
        self.assertEqual(st["last_success"]["day"], "2026-12-11")
        self.assertEqual(st["last_published"]["day"], "2026-12-11")
        self.assertEqual(st["last_attempt"]["status"], "failed")
        self.assertEqual(st["last_attempt"]["failed_stage"], "publish")
        self.assertEqual(st["last_attempt"]["day"], "2026-12-12")
        self.assertEqual(st["timer_health"]["status"], "failed")

        # Render crash also preserves prior date atomically.
        def boom_page(_now, _st, _tm):
            raise RuntimeError("broken render")

        with contextlib.redirect_stdout(io.StringIO()):
            rc3 = daily.run_daily(
                argv=["--no-measure"], now=t2, out_dir=str(self.out),
                page_fn=boom_page, publish_fn=lambda p, d: (True, "signed-out 302"), timer_fn=timer_fail,
            )
        self.assertEqual(rc3, 1)
        self.assertEqual((self.out / "daily-latest.md").read_text(), prior_latest)
        st3 = json.loads((self.out / "status.json").read_text())
        self.assertEqual(st3["last_published"]["day"], "2026-12-11")
        self.assertEqual(st3["last_attempt"]["failed_stage"], "render")

    def test_failed_collection_cannot_advance_freshness(self):
        with contextlib.redirect_stdout(io.StringIO()):
            rc = daily.run_daily(argv=["--no-publish"], out_dir=str(self.out),
                                 measure_fn=lambda: 1, timer_fn=lambda: {})
        self.assertEqual(rc, 1)
        status = json.loads((self.out / "status.json").read_text())
        self.assertEqual(status["last_attempt"]["failed_stage"], "measure")
        self.assertIsNone(status["last_success"])
        self.assertFalse((self.out / "daily-latest.md").exists())

    def test_keep_numbers_skips_detached_release_and_feature_branch(self):
        repo = Path(self._td.name) / "release-repo"
        make_repo(repo, {"factory/releases.json": '{"measured_at":"2026-12-12T00:00:00Z"}\n'})
        git(repo, "checkout", "-q", "--detach", "HEAD")
        (repo / "factory" / "releases.json").write_text('{"measured_at":"2026-12-13T00:00:00Z"}\n')
        daily.R = str(repo)
        self.assertEqual(daily.keep_numbers(), "skipped (HEAD)")
        git(repo, "checkout", "-q", "-b", "feat/x")
        self.assertEqual(daily.keep_numbers(), "skipped (feat/x)")


if __name__ == "__main__":
    unittest.main()
