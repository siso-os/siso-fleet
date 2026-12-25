import contextlib
import datetime
import io
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

room = runpy.run_path(str(Path(__file__).resolve().parents[1] / "agent-room"))
MIB = room["MIB"]
CALM = dict(disk_free_gib=20, load1=5.99, cores=8, desktop_cpu_pct=9.99,
            memory_stall_pct=1.99, budget_mib=512)


class Room(unittest.TestCase):
    def test_aggregate_only_and_half_open_runs(self):
        now = datetime.datetime(2026, 12, 11, tzinfo=datetime.timezone.utc)
        def stamp(hours):
            return (now - datetime.timedelta(hours=hours)).isoformat().replace("+00:00", "Z")

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "runs.db"
            with self.assertRaises(sqlite3.OperationalError):
                room["runs"](db, now)
            self.assertFalse(db.exists())
            with contextlib.closing(sqlite3.connect(db)) as c:
                c.execute("create table orchestration_v2_projection_runs (provider,status,requested_at,completed_at)")
                c.executemany("insert into orchestration_v2_projection_runs values (?,?,?,?)", [
                    ("claudeAgent", "completed", stamp(30), stamp(1)),
                    ("codex", "running", stamp(2), None),
                    ("codex-private", "running", stamp(1), None),
                    ("other-private", "completed", stamp(29), stamp(27)),
                ])
                c.commit()
            self.assertEqual(room["runs"](db, now), {"running": {"Codex": 2}, "peak_overlap_24h": 2})

    def test_renderer_and_agent_children_do_not_overlap(self):
        group = room["bucket"]
        scope = "/" + room["SLICE"] + "/sub.slice/t3code-codex-x.scope"
        self.assertEqual(group(scope, "node", b"/private/tf-mcp.ts"), "Token Factory MCP")
        self.assertEqual(group(scope, "chromium"), "Codex + other children")
        self.assertEqual(group(scope.replace("codex", "claude"), "node"), "Claude + other children")
        self.assertEqual(group("/app-Hyprland-env.scope", "t3code"), "T3 desktop + server")
        self.assertEqual(group("/session.slice", "owe-render"), "Desktop wallpaper")
        self.assertEqual(group("/app.slice/siso-isles-sky.service", "python3"), "SISO Isles theme")
        self.assertEqual(group("/app.slice/siso-voice-window.service", "python3"), "Voice notes server")
        self.assertEqual(group("/app.slice/superwhisper.service", "asr-worker"), "Dictation")
        self.assertEqual(group(scope, "owe-render"), "Codex + other children")
        self.assertEqual(group("/outside", "node"), "Node outside T3")
        self.assertEqual(group("/outside", "private"), "Other user processes")

    @patch("os.sched_getaffinity", return_value=set(range(8)), create=True)
    def test_tightest_shared_limit_and_host_reserve(self, _affinity):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            agents = root / room["SLICE"]
            codex = agents / "inner.slice/t3code-codex-x.scope"
            for d in [root / "session.slice", root / "app.slice/app-graphical.slice",
                      root / "app.slice/app-com.t3tools.T3Code-1.scope", agents, codex]:
                d.mkdir(parents=True, exist_ok=True)
                for kind in ["memory", "cpu"]:
                    (d / (kind + ".pressure")).write_text("some avg10=0 avg60=0.1\n")
            (root / "pressure").mkdir()
            (root / "pressure/memory").write_text("some avg10=0 avg60=1.5\n")
            (root / "meminfo").write_text("MemAvailable: 4194304 kB\n")
            (agents / "memory.events").write_text("oom_kill 4\n")
            (agents / "memory.swap.current").write_text(str(800 * MIB))
            for d in [agents, codex]:
                (d / "memory.max").write_text(str(6144 * MIB))
                (d / "memory.high").write_text("max" if d == codex else str(6000 * MIB))
                (d / "memory.current").write_text(str(3000 * MIB))
            measure = lambda: room["capacity"](root, root)
            self.assertEqual(measure()["cores"], 8)
            self.assertEqual(measure()["budget_mib"], 2048)
            self.assertEqual(measure()["memory_stall_pct"], 1.5)
            (codex / "memory.current").write_text(str(6100 * MIB))
            self.assertEqual(measure()["budget_mib"], 44)
            (agents / "memory.current").write_text(str(6010 * MIB))
            self.assertEqual(measure()["budget_mib"], 0)
            (agents / "memory.high").write_text("max")
            with self.assertRaises(ValueError):
                measure()

    def test_wait_at_each_boundary(self):
        self.assertFalse(room["reasons"](CALM, 512))
        for key, value in dict(disk_free_gib=19, load1=6, desktop_cpu_pct=10,
                               memory_stall_pct=2, budget_mib=511).items():
            self.assertTrue(room["reasons"]({**CALM, key: value}, 512), key)

    def test_cli_never_reports_fit_on_unknown(self):
        main = room["main"]
        for cap, live, code, verdict in [(CALM, {}, 0, "fits"), (CALM, None, 2, "unknown"),
                                        (None, {}, 2, "unknown"), (dict(CALM, load1=8), {}, 1, "wait")]:
            out = io.StringIO()
            with patch.dict(main.__globals__, processes=lambda: ({}, 0), capacity=lambda: cap,
                            runs=lambda *_: live), patch("sys.argv", ["agent-room", "--json", "--check-mib", "512"]), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(main(), code)
                self.assertEqual(json.loads(out.getvalue())["verdict"], verdict)


class Placement(unittest.TestCase):
    def setUp(self):
        self.route = dict(environmentId="env-a", projectId="project-a", isolation="worktree",
                          providerInstanceId="provider-a", model="Model-A")
        self.data = dict(complete=True, allowFallback=False, allowPrompts=False,
                         request=self.route, routes=[self.route])

    def check(self, data, code, reason, args=("--placement",), tty=False):
        def unexpected(*_):
            self.fail("placement must bypass the laptop audit")

        main = room["main"]
        source = io.StringIO(data if isinstance(data, str) else json.dumps(data))
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(main.__globals__, processes=unexpected, runs=unexpected, capacity=unexpected), \
                patch("sys.argv", ["agent-room", *args]), patch("sys.stdin", source), \
                patch.object(source, "isatty", return_value=tty), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = main()
        self.assertEqual((status, out.getvalue(), err.getvalue()), (code, reason + "\n", ""))

    def test_match_and_first_missing_field(self):
        self.check(dict(self.data, routes=[dict(self.route, model="other"), self.route]), 0, "route_match")
        self.check(dict(self.data, routes=[]), 1, "environment_absent")
        for field, value, reason in [
            ("environmentId", "env-b", "environment_absent"),
            ("projectId", "project-b", "project_absent"),
            ("isolation", "shared", "isolation_unsupported"),
            ("providerInstanceId", "provider-b", "provider_unavailable"),
            ("model", "model-a", "model_unavailable"),
        ]:
            with self.subTest(field=field):
                self.check(dict(self.data, routes=[{**self.route, field: value}]), 1, reason)

    def test_cannot_combine_routes(self):
        routes = [dict(self.route, projectId="other"), dict(self.route, isolation="shared")]
        self.check(dict(self.data, routes=routes), 1, "isolation_unsupported")
        routes = [dict(self.route, providerInstanceId="other"), dict(self.route, model="other")]
        self.check(dict(self.data, routes=routes), 1, "model_unavailable")

    def test_unattended_only(self):
        self.check(dict(self.data, allowFallback=True), 1, "fallback_forbidden")
        self.check(dict(self.data, allowPrompts=True), 1, "prompts_forbidden")
        self.check(dict(self.data, complete=False), 2, "incomplete_routes")
        self.check(self.data, 2, "stdin_required", tty=True)
        self.check(self.data, 2, "invalid_arguments", ("--placement", "--check-mib", "private"))

    def test_rejects_malformed_snapshot_even_after_match(self):
        duplicate = '{"allowPrompts":true,' + json.dumps(self.data)[1:]
        for bad in ["", "{private", duplicate, [], {}, dict(self.data, extra="private"),
                    dict(self.data, complete=1), dict(self.data, allowFallback=0),
                    dict(self.data, routes={}), dict(self.data, request=dict(self.route, model=" ")),
                    dict(self.data, request=dict(self.route, isolation="unknown"))]:
            self.check(bad, 2, "invalid_input")
        for bad_row in [None, {}, dict(self.route, model=1), dict(self.route, projectId=" padded"),
                        dict(self.route, model="a\nb"), dict(self.route, extra="private")]:
            self.check(dict(self.data, routes=[self.route, bad_row]), 2, "invalid_input")
        with patch.dict(room["main"].__globals__, PLACEMENT_LIMIT=8):
            self.check(self.data, 2, "input_too_large")


if __name__ == "__main__":
    unittest.main()
