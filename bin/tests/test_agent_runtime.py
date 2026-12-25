"""Offline tests of the local read-only fleet probe."""
import json
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from unittest import mock

AUDIT = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
probe = AUDIT["probe"]


def t3_db(home):
    """T3's database under `home`: the file the script itself looks for, so its name is written in one place."""
    asked = []
    with mock.patch.object(Path, "is_file", lambda path: asked.append(path)):
        AUDIT["turn_health"](home)
    return asked[0]


class Audit(unittest.TestCase):
    def test_missing_incompatible_then_compatible_without_reading_rows(self):
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            self.assertEqual(probe(home, lambda: None)["visibility"], "missing")
            self.assertFalse(db.exists())
            db.parent.mkdir(parents=True)
            with sqlite3.connect(db) as con:
                con.execute("create table orchestration_v2_projection_runs(run_id, thread_id, status, requested_at)")
                con.execute("create table orchestration_v2_projection_threads(thread_id, title, updated_at)")
                self.assertEqual(probe(home, lambda: "0.1.16")["visibility"], "unverified")
                con.execute("alter table orchestration_v2_projection_threads add column project_id")
                con.execute("insert into orchestration_v2_projection_threads values(1, 'PRIVATE', 2, 3)")
            con.close()
            state = home / ".local/state/t3-siso-update/state.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({"last":{"outcome":"patch_broke", "message":"PRIVATE"}}))
            before = db.read_bytes()
            self.assertEqual(probe(home, lambda: "0.1.18-nightly.1"),
                             dict(version="0.1.18-nightly.1", visibility="compatible", updater="patch_broke"))
            self.assertEqual(db.read_bytes(), before)
            self.assertIsNone(probe(home, lambda: "PRIVATE")["version"])

    def test_turn_health_detects_stalled_zombie_orphaned_and_unrecovered_without_leaking_titles(self):
        from datetime import datetime, timedelta, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        ts = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            with sqlite3.connect(db) as con:
                con.executescript(
                    """
                    CREATE TABLE orchestration_v2_projection_threads(
                        thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
                        updated_at TEXT, archived_at TEXT, deleted_at TEXT
                    );
                    CREATE TABLE orchestration_v2_projection_runs(
                        run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INT, status TEXT,
                        requested_at TEXT, completed_at TEXT
                    );
                    CREATE TABLE orchestration_v2_projection_turn_items(
                        thread_id TEXT, ordinal INT, updated_at TEXT
                    );
                    """
                )
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?)",
                    [
                        ("t-fresh", "p", "SECRET_FRESH", ts(10), None, None),
                        ("t-stalled", "p", "SECRET_STALLED", ts(60), None, None),
                        ("t-zombie", "p", "SECRET_ZOMBIE", ts(200), None, None),
                        ("t-arch", "p", "SECRET_ARCH", ts(300), ts(250), None),
                        ("t-fail", "p", "SECRET_FAIL", ts(120), None, None),
                        ("t-recovered", "p", "SECRET_RECOVERED", ts(50), None, None),
                    ],
                )
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                    [
                        ("r-fresh", "t-fresh", 1, "running", ts(20), None),
                        ("r-stalled", "t-stalled", 1, "running", ts(90), None),
                        ("r-zombie", "t-zombie", 1, "queued", ts(240), None),
                        ("r-arch", "t-arch", 1, "running", ts(300), None),
                        ("r-orphan", "t-missing", 1, "starting", ts(30), None),
                        ("r-fail", "t-fail", 1, "failed", ts(120), ts(119)),
                        ("r-recovered-fail", "t-recovered", 1, "failed", ts(60), ts(59)),
                        ("r-recovered-ok", "t-recovered", 2, "completed", ts(50), ts(49)),
                    ],
                )
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?)",
                    [
                        ("t-fresh", 1, ts(5)),
                        ("t-stalled", 1, ts(60)),
                        ("t-zombie", 1, ts(200)),
                    ],
                )
            con.close()
            # Default probe stays 3-key backward-compatible.
            base = mod["probe"](home, lambda: "0.1.18-nightly.1")
            self.assertEqual(set(base), {"version", "visibility", "updater"})
            # With include_turns=True, detects all anomaly classes without leaking titles.
            full = mod["probe"](home, lambda: "0.1.18-nightly.1", include_turns=True, now=now)
            turns = full["turns"]
            self.assertEqual(turns["status"], "attention")
            self.assertEqual(
                turns["counts"],
                {
                    "active": 5,
                    "stalled_active": 1,
                    "zombie_unclosed": 1,
                    "zombie_orphaned": 2,
                    "failed_unrecovered_24h": 1,
                    "uncompacted_context_tokens": 0,
                    "context_tokens_warning": 0,
                    "uncompacted_context_items": 0,
                    "context_items_warning": 0,
                    "child_pending_request_frozen": 0,
                    "child_pending_request_warning": 0,
                    "child_bg_task_hung_gt_15m": 0,
                    "oom_crash_unrecovered_24h": 0,
                },
            )
            self.assertEqual(turns["warnings"], [])
            kinds = {(s["kind"], s["run_id"]) for s in turns["samples"]}
            self.assertEqual(
                kinds,
                {
                    ("stalled_active", "r-stalled"),
                    ("zombie_unclosed", "r-zombie"),
                    ("zombie_orphaned", "r-arch"),
                    ("zombie_orphaned", "r-orphan"),
                },
            )
            self.assertNotIn("SECRET_", json.dumps(full))

    def test_turn_health_handles_missing_db(self):
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(mod["turn_health"](Path(temp))["status"], "missing")

    def test_threshold_constants_match_friction_and_fleet(self):
        import importlib.util
        root = Path(__file__).resolve().parents[2]
        audit = runpy.run_path(str(root / "bin/t3-fleet-audit"))
        f_spec = importlib.util.spec_from_file_location("friction", root / "tools/control_plane/friction.py")
        friction = importlib.util.module_from_spec(f_spec)
        f_spec.loader.exec_module(friction)
        self.assertEqual(audit["DEFAULT_CONTEXT_WARN_TOKENS"], friction.CONTEXT_WARN_TOKENS)
        self.assertEqual(audit["DEFAULT_CONTEXT_MAX_TOKENS"], friction.CONTEXT_MAX_TOKENS)
        self.assertEqual(audit["DEFAULT_CONTEXT_WARN_ITEMS"], friction.CONTEXT_WARN_ITEMS)
        self.assertEqual(audit["DEFAULT_CONTEXT_MAX_ITEMS"], friction.CONTEXT_MAX_ITEMS)
        self.assertEqual(audit["DEFAULT_CHILD_PENDING_FROZEN_MIN"], friction.CHILD_PENDING_FROZEN_MIN)
        self.assertEqual(audit["TERMINAL_REQUEST_STATES"], friction.TERMINAL_REQUEST_STATUSES)
        self.assertEqual(audit["DEFAULT_CHILD_BG_TASK_HUNG_MIN"], friction.CHILD_BG_TASK_HUNG_MIN)
        self.assertEqual(audit["DEFAULT_OOM_WINDOW_HOURS"], friction.OOM_WINDOW_HOURS)
        self.assertEqual(audit["OOM_FAILURE_CODES"], friction.OOM_FAILURE_CODES)

    def _build_full_db(self, path, now):
        from datetime import timedelta
        ts = lambda m: (now - timedelta(minutes=m)).strftime("%Y-%m-%dT%H:%M:%SZ")
        con = sqlite3.connect(path)
        con.executescript(
            """
            CREATE TABLE orchestration_v2_projection_threads(
                thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
                updated_at TEXT, archived_at TEXT, deleted_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_runs(
                run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INT, status TEXT,
                requested_at TEXT, completed_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_turn_items(
                thread_id TEXT, ordinal INT, updated_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_thread_item_counts(
                thread_id TEXT PRIMARY KEY, item_count INT
            );
            CREATE TABLE orchestration_v2_projection_provider_turns(
                provider_turn_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INT,
                status TEXT, started_at TEXT, completed_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_context_handoffs(
                context_handoff_id TEXT PRIMARY KEY, thread_id TEXT,
                strategy TEXT, status TEXT, updated_at TEXT
            );
            CREATE TABLE orchestration_v2_projection_runtime_requests(
                runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, kind TEXT,
                status TEXT, created_at TEXT, resolved_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_subagents(
                subagent_id TEXT PRIMARY KEY, thread_id TEXT, child_thread_id TEXT,
                status TEXT, started_at TEXT, updated_at TEXT
            );
            CREATE TABLE projection_threads(
                thread_id TEXT PRIMARY KEY, pending_approval_count INT, pending_user_input_count INT
            );
            """
        )
        return con, ts

    def test_context_bloat_warnings_compaction_and_settled_split(self):
        from datetime import datetime, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            con, ts = self._build_full_db(db, now)
            threads = [
                # Hard token bloat (>350k uncompacted)
                ("t-tok-hard", "p", "SECRET_TH", ts(2), None, None, "{}"),
                # Boundary: exactly 350k -> warning, not hard
                ("t-tok-edge", "p", "SECRET_TE", ts(2), None, None, "{}"),
                # Hard item bloat (>4000 uncompacted)
                ("t-itm-hard", "p", "SECRET_IH", ts(3), None, None, "{}"),
                # Early warning item bloat (>3200, <=4000)
                ("t-itm-warn", "p", "SECRET_IW", ts(3), None, None, "{}"),
                # Exact warning edge (280k tokens, 3200 items) -> clean
                ("t-ok-edge", "p", "SECRET_OE", ts(3), None, None, "{}"),
                # High tokens & items, compacted by ready handoff AFTER latest activity -> clean
                ("t-compacted", "p", "SECRET_CP", ts(10), None, None, "{}"),
                # High items with stale handoff BEFORE latest activity -> still hard item bloat
                ("t-stale-ho", "p", "SECRET_SH", ts(2), None, None, "{}"),
                # High items with pending (non-ready) handoff -> still hard item bloat
                ("t-pend-ho", "p", "SECRET_PH", ts(2), None, None, "{}"),
                # Settled historical thread with huge items & interrupted run -> excluded from bloat, counted as settled
                ("t-settled", "p", "SECRET_ST", ts(30), None, None, json.dumps({"settledAt": ts(25), "settledOverride": "settled"})),
                # Unsettled failed run
                ("t-fail-open", "p", "SECRET_FO", ts(15), None, None, "{}"),
            ]
            con.executemany("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)", threads)
            con.executemany(
                "INSERT INTO orchestration_v2_projection_thread_item_counts VALUES (?,?)",
                [
                    ("t-tok-hard", 100),
                    ("t-tok-edge", 100),
                    ("t-itm-hard", 4262),
                    ("t-itm-warn", 4000),
                    ("t-ok-edge", 3200),
                    ("t-compacted", 6000),
                    ("t-stale-ho", 5500),
                    ("t-pend-ho", 4100),
                    ("t-settled", 25000),
                    ("t-fail-open", 10),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?,?,?)",
                [
                    ("pt-1", "t-tok-hard", 1, "completed", ts(5), ts(2), json.dumps({"tokenUsage": {"usedTokens": 350001, "maxTokens": 1000000}})),
                    ("pt-2", "t-tok-edge", 1, "completed", ts(5), ts(2), json.dumps({"tokenUsage": {"usedTokens": 350000, "maxTokens": 1000000}})),
                    ("pt-3", "t-ok-edge", 1, "completed", ts(5), ts(3), json.dumps({"tokenUsage": {"usedTokens": 280000, "maxTokens": 1000000}})),
                    ("pt-4", "t-compacted", 1, "completed", ts(12), ts(10), json.dumps({"tokenUsage": {"usedTokens": 390000, "maxTokens": 1000000}})),
                    ("pt-5", "t-stale-ho", 1, "completed", ts(30), ts(25), json.dumps({"tokenUsage": {"usedTokens": 330000, "maxTokens": 1000000}})),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_context_handoffs VALUES (?,?,?,?,?)",
                [
                    ("ho-1", "t-compacted", "full_thread_summary", "ready", ts(9)),
                    ("ho-2", "t-stale-ho", "full_thread_summary", "ready", ts(20)),
                    ("ho-3", "t-pend-ho", "full_thread_summary", "pending", ts(1)),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                [
                    ("r-th", "t-tok-hard", 1, "completed", ts(5), ts(2)),
                    ("r-te", "t-tok-edge", 1, "completed", ts(5), ts(2)),
                    ("r-ih", "t-itm-hard", 1, "completed", ts(5), ts(3)),
                    ("r-iw", "t-itm-warn", 1, "completed", ts(5), ts(3)),
                    ("r-oe", "t-ok-edge", 1, "completed", ts(5), ts(3)),
                    ("r-cp", "t-compacted", 1, "completed", ts(12), ts(10)),
                    ("r-sh", "t-stale-ho", 1, "completed", ts(5), ts(2)),
                    ("r-ph", "t-pend-ho", 1, "completed", ts(5), ts(2)),
                    ("r-st", "t-settled", 1, "interrupted", ts(30), ts(29)),
                    ("r-fo", "t-fail-open", 1, "failed", ts(15), ts(14)),
                ],
            )
            con.commit()
            con.close()

            full = mod["probe"](home, lambda: "0.1.18-nightly.1", include_turns=True, now=now)
            turns = full["turns"]
            self.assertEqual(turns["status"], "attention")
            c = turns["counts"]
            self.assertEqual(c["uncompacted_context_tokens"], 1)
            self.assertEqual(c["context_tokens_warning"], 1)
            self.assertEqual(c["uncompacted_context_items"], 3)
            self.assertEqual(c["context_items_warning"], 1)
            self.assertEqual(c["failed_unrecovered_24h"], 2)
            self.assertEqual(c["failed_unrecovered_unsettled_24h"], 1)
            self.assertEqual(c["failed_unrecovered_settled_24h"], 1)
            self.assertEqual(
                {(s["kind"], s["thread_id"]) for s in turns["samples"]},
                {
                    ("uncompacted_context_tokens", "t-tok-hard"),
                    ("uncompacted_context_items", "t-itm-hard"),
                    ("uncompacted_context_items", "t-stale-ho"),
                    ("uncompacted_context_items", "t-pend-ho"),
                },
            )
            self.assertEqual(
                {(w["kind"], w["thread_id"]) for w in turns["warnings"]},
                {
                    ("context_tokens_warning", "t-tok-edge"),
                    ("context_items_warning", "t-itm-warn"),
                },
            )
            self.assertNotIn("SECRET_", json.dumps(full))

    def test_child_pending_requests_waiting_frozen_orphaned_and_warning_only_status(self):
        from datetime import datetime, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            con, ts = self._build_full_db(db, now)
            con.executemany(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
                [
                    ("p-live", "p", "SECRET_PARENT", ts(2), None, None, "{}"),
                    ("p-arch", "p", "SECRET_ARCH_PARENT", ts(30), ts(20), None, "{}"),
                    # Top-level thread with pending request -> NOT flagged as child
                    ("t-top", "p", "SECRET_TOP", ts(25), None, None, "{}"),
                    # Child waiting 3 min -> early warning
                    ("c-warn", "p", "SECRET_CW", ts(3), None, None, json.dumps({"lineage": {"parentThreadId": "p-live"}})),
                    # Child waiting 15 min -> frozen
                    ("c-frozen", "p", "SECRET_CF", ts(15), None, None, json.dumps({"lineage": {"parentThreadId": "p-live"}})),
                    # Child with parent archived -> immediately frozen (parent_gone)
                    ("c-orphan", "p", "SECRET_CO", ts(1), None, None, json.dumps({"lineage": {"parentThreadId": "p-arch"}})),
                    # Child with stopped run + old projection_threads pending count -> frozen
                    ("c-pt", "p", "SECRET_CPT", ts(12), None, None, "{}"),
                    # Child with resolved/cancelled requests only -> clean
                    ("c-done", "p", "SECRET_CD", ts(20), None, None, json.dumps({"lineage": {"parentThreadId": "p-live"}})),
                    # Archived child with pending request -> skipped
                    ("c-arch", "p", "SECRET_CA", ts(30), ts(20), None, json.dumps({"lineage": {"parentThreadId": "p-live"}})),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?)",
                [
                    ("sa-pt", "p-live", "c-pt", "waiting", ts(15), ts(12)),
                    ("sa-warn", "p-live", "c-warn", "waiting", ts(5), ts(3)),
                    ("sa-frozen", "p-live", "c-frozen", "running", ts(20), ts(15)),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                [
                    ("r-top", "t-top", 1, "waiting", ts(25), None),
                    ("r-cw", "c-warn", 1, "waiting", ts(4), None),
                    ("r-cf", "c-frozen", 1, "waiting", ts(16), None),
                    ("r-co", "c-orphan", 1, "waiting", ts(2), None),
                    ("r-cpt", "c-pt", 1, "completed", ts(14), ts(12)),
                    ("r-cd", "c-done", 1, "completed", ts(20), ts(19)),
                    ("r-ca", "c-arch", 1, "completed", ts(30), ts(29)),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?,?,?,?)",
                [
                    ("rr-top", "t-top", "user_input", "pending", ts(25), None, '{"prompt":"SECRET_REQ"}'),
                    ("rr-cw", "c-warn", "command", "pending", ts(3), None, '{"prompt":"SECRET_REQ"}'),
                    ("rr-cf1", "c-frozen", "user_input", "pending", ts(15), None, '{"prompt":"SECRET_REQ"}'),
                    ("rr-cf2", "c-frozen", "command", "pending", ts(5), None, '{"prompt":"SECRET_REQ"}'),
                    ("rr-co", "c-orphan", "command", "pending", ts(1), None, '{"prompt":"SECRET_REQ"}'),
                    ("rr-cd1", "c-done", "command", "resolved", ts(20), ts(19), '{"prompt":"SECRET_REQ"}'),
                    ("rr-cd2", "c-done", "command", "cancelled", ts(20), ts(19), '{"prompt":"SECRET_REQ"}'),
                    ("rr-cd3", "c-done", "command", "pending", ts(20), ts(19), '{"prompt":"SECRET_REQ"}'),
                    ("rr-ca", "c-arch", "command", "pending", ts(30), None, '{"prompt":"SECRET_REQ"}'),
                ],
            )
            con.executemany(
                "INSERT INTO projection_threads VALUES (?,?,?)",
                [
                    ("c-frozen", 1, 0),  # must not double-count with rr-cf1/rr-cf2 (max = 2)
                    ("c-pt", 1, 1),      # 2 pending via projection_threads fallback
                ],
            )
            con.commit()
            con.close()

            full = mod["probe"](home, lambda: "0.1.18-nightly.1", include_turns=True, now=now)
            turns = full["turns"]
            self.assertEqual(turns["status"], "attention")
            self.assertEqual(turns["counts"]["child_pending_request_frozen"], 3)
            self.assertEqual(turns["counts"]["child_pending_request_warning"], 1)
            by_tid = {s["thread_id"]: s for s in turns["samples"]}
            self.assertEqual(set(by_tid), {"c-frozen", "c-orphan", "c-pt"})
            self.assertEqual(by_tid["c-frozen"]["pending_request_count"], 2)
            self.assertEqual(by_tid["c-frozen"]["reason"], "pending_request_timeout")
            self.assertEqual(by_tid["c-orphan"]["reason"], "parent_gone")
            self.assertEqual(by_tid["c-pt"]["pending_request_count"], 2)
            self.assertEqual(len(turns["warnings"]), 1)
            self.assertEqual(turns["warnings"][0]["thread_id"], "c-warn")
            self.assertEqual(turns["warnings"][0]["reason"], "pending_request_waiting")
            self.assertNotIn("SECRET_", json.dumps(full))

    def test_warning_only_status_and_fractional_timestamp_comparison(self):
        from datetime import datetime, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
        self.assertTrue(mod["_is_after"]("2026-12-21T09:00:00.123Z", "2026-12-21T09:00:00Z"))
        self.assertFalse(mod["_is_after"]("2026-12-21T09:00:00Z", "2026-12-21T09:00:00.123Z"))
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            con, ts = self._build_full_db(db, now)
            con.execute("INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)", ("t-w", "p", "SECRET", ts(2), None, None, "{}"))
            con.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES (?,?)", ("t-w", 3500))
            con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)", ("r-w", "t-w", 1, "completed", ts(3), ts(2)))
            con.commit()
            con.close()
            turns = mod["turn_health"](home, now=now)
            self.assertEqual(turns["status"], "warning")
            self.assertEqual(turns["counts"]["context_items_warning"], 1)
            self.assertEqual(turns["counts"]["uncompacted_context_items"], 0)

    def _add_wave8_tables(self, con):
        con.executescript(
            """
            CREATE TABLE orchestration_v2_projection_provider_threads(
                provider_thread_id TEXT PRIMARY KEY, thread_id TEXT,
                status TEXT, updated_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_turn_items_full(
                turn_item_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT,
                ordinal INT, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT
            );
            DROP TABLE orchestration_v2_projection_turn_items;
            ALTER TABLE orchestration_v2_projection_turn_items_full RENAME TO orchestration_v2_projection_turn_items;
            """
        )

    def test_child_bg_task_hung_gt_15m_with_negative_controls_and_privacy(self):
        from datetime import datetime, timedelta, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 11, 10, 0, tzinfo=timezone.utc)
        ts_s = lambda secs: (now - timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            con, ts = self._build_full_db(db, now)
            self._add_wave8_tables(con)
            con.executemany(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
                [
                    # Positives
                    ("p-remote", "p", "SECRET_P_REM", ts(20), None, None, "{}"),
                    ("p-stale-child", "p", "SECRET_P_STALE", ts(20), None, None, "{}"),
                    ("c-stale", "p", "SECRET_C_STALE", ts(20), None, None, "{}"),
                    ("p-gone-child", "p", "SECRET_P_GONE", ts(20), None, None, "{}"),
                    ("c-gone", "p", "SECRET_C_GONE", ts(30), ts(20), None, "{}"),
                    ("p-prov", "p", "SECRET_P_PROV", ts(22), None, None, "{}"),
                    ("p-dedupe", "p", "SECRET_P_DED", ts(25), None, None, "{}"),
                    ("p-edge-over", "p", "SECRET_P_OVER", ts(16), None, None, "{}"),
                    # Negative controls
                    ("p-edge-eq", "p", "SECRET_P_EQ", ts(15), None, None, "{}"),
                    ("p-running", "p", "SECRET_P_RUN", ts(1), None, None, "{}"),
                    ("p-settled", "p", "SECRET_P_SET", ts(40), None, None, json.dumps({"settledOverride": "settled", "settledAt": ts(10)})),
                    ("p-arch", "p", "SECRET_P_ARCH", ts(40), ts(10), None, "{}"),
                    ("p-done", "p", "SECRET_P_DONE", ts(2), None, None, "{}"),
                    ("p-active-child", "p", "SECRET_P_ACT", ts(2), None, None, "{}"),
                    ("c-active", "p", "SECRET_C_ACT", ts(2), None, None, "{}"),
                    ("p-monitor", "p", "SECRET_P_MON", ts(60), None, None, "{}"),
                    ("p-badjson", "p", "SECRET_P_BAD", ts(60), None, None, "{}"),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                [
                    ("r-remote", "p-remote", 1, "completed", ts(55), ts(45)),
                    ("r-stale", "p-stale-child", 1, "completed", ts(30), ts(20)),
                    ("r-c-stale", "c-stale", 1, "completed", ts(25), ts(20)),
                    ("r-gone", "p-gone-child", 1, "completed", ts(30), ts(20)),
                    ("r-prov", "p-prov", 1, "waiting", ts(22), None),
                    ("r-ded", "p-dedupe", 1, "completed", ts(30), ts(25)),
                    ("r-over", "p-edge-over", 1, "completed", ts(18), ts(16)),
                    ("r-eq", "p-edge-eq", 1, "completed", ts(18), ts(15)),
                    ("r-run", "p-running", 1, "running", ts(35), None),
                    ("r-set", "p-settled", 1, "completed", ts(45), ts(40)),
                    ("r-arch", "p-arch", 1, "completed", ts(45), ts(40)),
                    ("r-done", "p-done", 1, "completed", ts(60), ts(1)),
                    ("r-act", "p-active-child", 1, "completed", ts(30), ts(20)),
                    ("r-c-act", "c-active", 1, "running", ts(25), None),
                    ("r-mon", "p-monitor", 1, "completed", ts(65), ts(60)),
                    ("r-bad", "p-badjson", 1, "completed", ts(65), ts(60)),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("ti-c-act", "c-active", "r-c-act", 1, "assistant_message", "completed", ts(2), "{}"),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?)",
                [
                    ("sa-remote", "p-remote", None, "running", ts(41), ts(41)),
                    ("sa-stale", "p-stale-child", "c-stale", "running", ts(20), ts(20)),
                    ("sa-gone", "p-gone-child", "c-gone", "waiting", ts(20), ts(20)),
                    ("sa-ded-1", "p-dedupe", None, "running", ts(30), ts(30)),
                    ("sa-ded-2", "p-dedupe", None, "running", ts(20), ts(20)),
                    ("sa-over", "p-edge-over", None, "running", ts_s(15 * 60 + 1), ts_s(15 * 60 + 1)),
                    ("sa-eq", "p-edge-eq", None, "running", ts_s(15 * 60), ts_s(15 * 60)),
                    ("sa-run", "p-running", None, "running", ts(30), ts(30)),
                    ("sa-set", "p-settled", None, "running", ts(40), ts(40)),
                    ("sa-arch", "p-arch", None, "running", ts(40), ts(40)),
                    ("sa-done", "p-done", None, "completed", ts(60), ts(1)),
                    ("sa-act", "p-active-child", "c-active", "running", ts(25), ts(25)),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?,?,?)",
                [
                    (
                        "pt-prov", "p-prov", "idle", ts(22),
                        json.dumps({"pendingBackgroundTasks": [{"taskId": "bg-1", "kind": "subagent", "status": "running", "startedAt": ts(22), "description": "SECRET_DESC"}]}),
                    ),
                    (
                        "pt-ded", "p-dedupe", "idle", ts(30),
                        json.dumps({"pendingBackgroundTasks": [{"taskId": "sa-ded-1", "kind": "subagent", "status": "running", "startedAt": ts(30), "description": "SECRET_DESC_DUP"}]}),
                    ),
                    (
                        "pt-mon", "p-monitor", "idle", ts(60),
                        json.dumps({"pendingBackgroundTasks": [{"taskId": "mon-1", "kind": "monitor", "status": "running", "startedAt": ts(60), "description": "SECRET_MON"}]}),
                    ),
                    ("pt-bad", "p-badjson", "idle", ts(60), "{not-valid-json"),
                ],
            )
            con.commit()
            con.close()

            full = mod["probe"](home, lambda: "0.1.18-nightly.1", include_turns=True, now=now)
            turns = full["turns"]
            self.assertEqual(turns["status"], "attention")
            self.assertEqual(turns["counts"]["child_bg_task_hung_gt_15m"], 6)
            by_tid = {s["thread_id"]: s for s in turns["samples"] if s["kind"] == "child_bg_task_hung_gt_15m"}
            self.assertEqual(
                set(by_tid),
                {"p-remote", "p-stale-child", "p-gone-child", "p-prov", "p-dedupe", "p-edge-over"},
            )
            self.assertEqual(by_tid["p-remote"]["reason"], "remote_bg_task_hung")
            self.assertEqual(by_tid["p-stale-child"]["reason"], "child_terminal_subagent_stale")
            self.assertEqual(by_tid["p-gone-child"]["reason"], "child_gone")
            self.assertEqual(by_tid["p-prov"]["reason"], "provider_bg_task_hung")
            self.assertEqual(by_tid["p-dedupe"]["hung_task_count"], 2)
            self.assertNotIn("SECRET_", json.dumps(full))

    def test_oom_crash_unrecovered_24h_with_negative_controls_and_privacy(self):
        from datetime import datetime, timedelta, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 11, 10, 0, tzinfo=timezone.utc)
        ts_h = lambda hrs: (now - timedelta(hours=hrs)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            con, ts = self._build_full_db(db, now)
            self._add_wave8_tables(con)
            con.executemany(
                "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
                [
                    # Positives
                    ("t-oom-open", "p", "SECRET_OOM_OPEN", ts(60), None, None, "{}"),
                    ("t-oom-multi", "p", "SECRET_OOM_MULTI", ts(50), None, None, "{}"),
                    ("t-oom-long", "p", "SECRET_OOM_LONG", ts(120), None, None, "{}"),
                    ("t-oom-retry-fail", "p", "SECRET_OOM_RFAIL", ts(40), None, None, "{}"),
                    # Negative controls
                    ("t-oom-running", "p", "SECRET_9FB_REC", ts(5), None, None, "{}"),
                    ("t-oom-completed", "p", "SECRET_COMP", ts(30), None, None, "{}"),
                    ("t-oom-rec-then-fail", "p", "SECRET_RECF", ts(10), None, None, "{}"),
                    ("t-oom-settled", "p", "SECRET_77558_SET", ts(150), None, None, json.dumps({"settledOverride": "settled", "settledAt": ts(120)})),
                    ("t-oom-arch", "p", "SECRET_ARCH", ts(60), ts(30), None, "{}"),
                    ("t-oom-old", "p", "SECRET_OLD", ts_h(25), None, None, "{}"),
                    ("t-non-oom", "p", "SECRET_NONOOM", ts(30), None, None, "{}"),
                    ("t-cmd-oom", "p", "SECRET_CMDOOM", ts(30), None, None, "{}"),
                    ("t-bad-json", "p", "SECRET_BAD", ts(30), None, None, "{}"),
                ],
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                [
                    ("r-oom-open", "t-oom-open", 1, "failed", ts(70), ts(60)),
                    ("r-oom-m1", "t-oom-multi", 1, "failed", ts(90), ts(80)),
                    ("r-oom-m2", "t-oom-multi", 2, "failed", ts(60), ts(50)),
                    ("r-oom-long", "t-oom-long", 1, "failed", ts_h(30), ts_h(2)),
                    ("r-oom-rf1", "t-oom-retry-fail", 1, "failed", ts(60), ts(55)),
                    ("r-oom-rf2", "t-oom-retry-fail", 2, "failed", ts(45), ts(40)),
                    ("r-rec-r1", "t-oom-running", 52, "failed", ts(80), ts(70)),
                    ("r-rec-r2", "t-oom-running", 53, "running", ts(5), None),
                    ("r-rec-c1", "t-oom-completed", 1, "failed", ts(60), ts(50)),
                    ("r-rec-c2", "t-oom-completed", 2, "completed", ts(35), ts(30)),
                    ("r-rf-1", "t-oom-rec-then-fail", 1, "failed", ts(60), ts(55)),
                    ("r-rf-2", "t-oom-rec-then-fail", 2, "completed", ts(30), ts(25)),
                    ("r-rf-3", "t-oom-rec-then-fail", 3, "failed", ts(15), ts(10)),
                    ("r-set", "t-oom-settled", 2, "failed", ts(180), ts(160)),
                    ("r-arch", "t-oom-arch", 1, "failed", ts(70), ts(60)),
                    ("r-old", "t-oom-old", 1, "failed", ts_h(26), ts_h(25)),
                    ("r-non", "t-non-oom", 1, "failed", ts(35), ts(30)),
                    ("r-cmd", "t-cmd-oom", 1, "failed", ts(35), ts(30)),
                    ("r-bad", "t-bad-json", 1, "failed", ts(35), ts(30)),
                ],
            )
            oom_payload = lambda cls="provider_error", code="oom_kill": json.dumps(
                {"failure": {"class": cls, "code": code, "message": "SECRET_OOM_MSG"}}
            )
            con.executemany(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?)",
                [
                    ("e-open", "t-oom-open", "r-oom-open", 1, "error", "failed", ts(60), oom_payload()),
                    ("e-m1", "t-oom-multi", "r-oom-m1", 1, "error", "failed", ts(80), oom_payload("transport_error")),
                    ("e-m2", "t-oom-multi", "r-oom-m2", 1, "error", "failed", ts(50), oom_payload("provider_error")),
                    ("e-long", "t-oom-long", "r-oom-long", 1, "error", "failed", ts_h(2), oom_payload("transport_error")),
                    ("e-rf1", "t-oom-retry-fail", "r-oom-rf1", 1, "error", "failed", ts(55), oom_payload()),
                    ("e-rf2", "t-oom-retry-fail", "r-oom-rf2", 1, "error", "failed", ts(40), oom_payload("provider_error", "RESOURCE_EXHAUSTED")),
                    ("e-rec-r", "t-oom-running", "r-rec-r1", 1, "error", "failed", ts(70), oom_payload()),
                    ("e-rec-c", "t-oom-completed", "r-rec-c1", 1, "error", "failed", ts(50), oom_payload()),
                    ("e-rf-ok1", "t-oom-rec-then-fail", "r-rf-1", 1, "error", "failed", ts(55), oom_payload()),
                    ("e-rf-ok3", "t-oom-rec-then-fail", "r-rf-3", 1, "error", "failed", ts(10), oom_payload("usage_limit", "RESOURCE_EXHAUSTED")),
                    ("e-set", "t-oom-settled", "r-set", 1, "error", "failed", ts(160), oom_payload("transport_error")),
                    ("e-arch", "t-oom-arch", "r-arch", 1, "error", "failed", ts(60), oom_payload()),
                    ("e-old", "t-oom-old", "r-old", 1, "error", "failed", ts_h(25), oom_payload()),
                    ("e-non", "t-non-oom", "r-non", 1, "error", "failed", ts(30), json.dumps({"failure": {"class": "usage_limit", "code": "RESOURCE_EXHAUSTED", "message": "out of memory SECRET_MSG"}})),
                    ("e-cmd", "t-cmd-oom", "r-cmd", 1, "command_execution", "failed", ts(30), json.dumps({"output": "oom exit 137 SECRET_CMD"})),
                    ("e-bad", "t-bad-json", "r-bad", 1, "error", "failed", ts(30), "{not-valid-json"),
                ],
            )
            con.commit()
            con.close()

            full = mod["probe"](home, lambda: "0.1.18-nightly.1", include_turns=True, now=now)
            turns = full["turns"]
            self.assertEqual(turns["status"], "attention")
            self.assertEqual(turns["counts"]["oom_crash_unrecovered_24h"], 4)
            by_tid = {s["thread_id"]: s for s in turns["samples"] if s["kind"] == "oom_crash_unrecovered_24h"}
            self.assertEqual(
                set(by_tid),
                {"t-oom-open", "t-oom-multi", "t-oom-long", "t-oom-retry-fail"},
            )
            self.assertEqual(by_tid["t-oom-multi"]["run_id"], "r-oom-m2")
            self.assertEqual(by_tid["t-oom-multi"]["oom_count_24h"], 2)
            self.assertEqual(by_tid["t-oom-open"]["failure_code"], "oom_kill")
            self.assertEqual(by_tid["t-oom-open"]["failure_class"], "provider_error")
            self.assertNotIn("SECRET_", json.dumps(full))

    def test_new_detectors_handle_missing_optional_tables(self):
        from datetime import datetime, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 11, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            db = t3_db(home)
            db.parent.mkdir(parents=True)
            with sqlite3.connect(db) as con:
                con.executescript(
                    """
                    CREATE TABLE orchestration_v2_projection_threads(
                        thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, updated_at TEXT
                    );
                    CREATE TABLE orchestration_v2_projection_runs(
                        run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT, requested_at TEXT
                    );
                    """
                )
            con.close()
            turns = mod["turn_health"](home, now=now)
            self.assertEqual(turns["status"], "ok")
            self.assertEqual(turns["counts"]["child_bg_task_hung_gt_15m"], 0)
            self.assertEqual(turns["counts"]["oom_crash_unrecovered_24h"], 0)

    def test_updater_nightly_attribution_and_privacy(self):
        import os
        import subprocess
        import sys
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        with tempfile.TemporaryDirectory() as temp:
            home = Path(temp)
            state = home / ".local/state/t3-siso-update/state.json"
            state.parent.mkdir(parents=True)
            state.write_text(json.dumps({
                "last": {
                    "outcome": "patch_broke",
                    "offered": "0.1.18-nightly.20261220.6533",
                    "nightly": "v0.1.18-nightly.20261220.6533",
                    "finished": "2026-12-20T18:46:31Z",
                    "message": "SECRET_UPDATER_MSG",
                    "log": "/var/tmp/SECRET_USER/run.log",
                    "key": "SECRET_KEY",
                    "patches": {"updates": "SECRET_PATCH"},
                },
                "built_nightly_commit": "SECRET_COMMIT",
            }))
            stale = mod["probe"](home, lambda: "0.1.17-nightly.20261218.6431")
            self.assertEqual(stale["updater"], "other_nightly_patch_broke")
            self.assertEqual(stale["updater_nightly"], {
                "outcome": "patch_broke",
                "offered": "0.1.18-nightly.20261220.6533",
                "nightly": "v0.1.18-nightly.20261220.6533",
                "active": "0.1.17-nightly.20261218.6431",
                "applies_to_active": False,
                "finished": "2026-12-20T18:46:31Z",
            })
            self.assertNotIn("SECRET_", json.dumps(stale))

            matched = mod["probe"](home, lambda: "0.1.18-nightly.20261220.6533")
            self.assertEqual(matched["updater"], "patch_broke")
            self.assertTrue(matched["updater_nightly"]["applies_to_active"])

            unknown_active = mod["probe"](home, lambda: None)
            self.assertEqual(unknown_active["updater"], "patch_broke")
            self.assertIsNone(unknown_active["updater_nightly"]["active"])
            self.assertIsNone(unknown_active["updater_nightly"]["applies_to_active"])

            # Nightly-only without explicit offered normalizes leading 'v' for comparison.
            state.write_text(json.dumps({
                "last": {
                    "outcome": "build_failed",
                    "nightly": "v0.1.18-nightly.20261220.6533",
                    "finished": "NOT_A_TIMESTAMP_SECRET",
                }
            }))
            nightly_only = mod["probe"](home, lambda: "0.1.18-nightly.20261220.6533")
            self.assertEqual(nightly_only["updater_nightly"]["offered"], "0.1.18-nightly.20261220.6533")
            self.assertTrue(nightly_only["updater_nightly"]["applies_to_active"])
            self.assertIsNone(nightly_only["updater_nightly"]["finished"])
            self.assertNotIn("SECRET", json.dumps(nightly_only))

            # Invalid offered & nightly strings are rejected without leaking and omit updater_nightly.
            state.write_text(json.dumps({
                "last": {"outcome": "patch_broke", "offered": "SECRET_BAD", "nightly": "SECRET_BAD"}
            }))
            legacy = mod["probe"](home, lambda: "0.1.17-nightly.20261218.6431")
            self.assertEqual(set(legacy), {"version", "visibility", "updater"})
            self.assertNotIn("SECRET", json.dumps(legacy))

            # Standalone `python3 -I` invocation succeeds without repo imports.
            state.write_text(json.dumps({
                "last": {
                    "outcome": "patch_broke",
                    "offered": "0.1.18-nightly.20261220.6533",
                    "nightly": "v0.1.18-nightly.20261220.6533",
                    "finished": "2026-12-20T18:46:31Z",
                }
            }))
            script = Path(__file__).resolve().parents[1] / "t3-fleet-audit"
            proc = subprocess.run(
                [sys.executable, "-I", str(script), "--turns"],
                env={"HOME": str(home), "PATH": os.environ.get("PATH", "")},
                capture_output=True, text=True, check=True, timeout=5,
            )
            cli_out = json.loads(proc.stdout)
            expected_applies = (
                None if cli_out["version"] is None
                else cli_out["version"] == "0.1.18-nightly.20261220.6533"
            )
            self.assertEqual(cli_out["updater_nightly"]["applies_to_active"], expected_applies)
            self.assertEqual(
                cli_out["updater"],
                "other_nightly_patch_broke" if expected_applies is False else "patch_broke",
            )
            self.assertEqual(cli_out["turns"]["status"], "missing")
            self.assertEqual(cli_out["updater_nightly"]["offered"], "0.1.18-nightly.20261220.6533")

            # Fallback to t3-siso-mini/status.json works identically.
            state.unlink()
            mini = home / ".local/state/t3-siso-mini/status.json"
            mini.parent.mkdir(parents=True)
            mini.write_text(json.dumps({
                "outcome": "ok",
                "offered": "0.1.17-nightly.20261218.6431",
                "finished": "2026-12-21T01:00:00Z",
            }))
            mini_out = mod["probe"](home, lambda: "0.1.17-nightly.20261218.6431")
            self.assertEqual(mini_out["updater"], "ok")
            self.assertTrue(mini_out["updater_nightly"]["applies_to_active"])

    def test_indexed_fast_paths_match_full_scan_and_use_covering_indexes(self):
        from datetime import datetime, timedelta, timezone
        mod = runpy.run_path(str(Path(__file__).resolve().parents[1] / "t3-fleet-audit"))
        now = datetime(2026, 12, 21, 12, 0, 0, tzinfo=timezone.utc)
        ts_s = lambda secs: (now - timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with tempfile.TemporaryDirectory() as temp:
            home_idx = Path(temp) / "idx"
            home_raw = Path(temp) / "raw"
            for home, add_indexes in ((home_idx, True), (home_raw, False)):
                db = t3_db(home)
                db.parent.mkdir(parents=True)
                con, ts = self._build_full_db(db, now)
                self._add_wave8_tables(con)
                con.execute("ALTER TABLE orchestration_v2_projection_subagents ADD COLUMN completed_at TEXT")
                con.execute("ALTER TABLE orchestration_v2_projection_subagents ADD COLUMN completion_delivery_state TEXT")
                con.execute("ALTER TABLE orchestration_v2_projection_subagents ADD COLUMN run_id TEXT")
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?)",
                    [
                        ("t-fail-open", "p", "SECRET_FO", ts(10), None, None, "{}"),
                        ("t-settled", "p", "SECRET_SET", ts(20), None, None, json.dumps({"settledOverride": "settled", "settledAt": ts(15)})),
                        ("t-arch", "p", "SECRET_ARCH", ts(10), ts(5), None, "{}"),
                        ("t-old", "p", "SECRET_OLD", ts_s(26 * 3600), None, None, "{}"),
                        ("t-oom-frac", "p", "SECRET_OOM_FRAC", ts(30), None, None, "{}"),
                        ("t-oom-rec", "p", "SECRET_OOM_REC", ts(5), None, None, "{}"),
                        ("t-non-oom", "p", "SECRET_NONOOM", ts(15), None, None, "{}"),
                        ("p-remote-hung", "p", "SECRET_REM", ts(25), None, None, "{}"),
                        ("p-done", "p", "SECRET_DONE", ts(2), None, None, "{}"),
                    ],
                )
                frac_inside = (now - timedelta(hours=24) + timedelta(milliseconds=500)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)",
                    [
                        ("r-fo", "t-fail-open", 1, "failed", ts(15), ts(10)),
                        ("r-set", "t-settled", 1, "interrupted", ts(25), ts(20)),
                        ("r-arch", "t-arch", 1, "failed", ts(15), ts(10)),
                        ("r-old", "t-old", 1, "failed", ts_s(26 * 3600), ts_s(26 * 3600 - 60)),
                        ("r-oom-frac", "t-oom-frac", 1, "failed", frac_inside, frac_inside),
                        ("r-oom-rec-1", "t-oom-rec", 1, "failed", ts(40), ts(35)),
                        ("r-oom-rec-2", "t-oom-rec", 2, "completed", ts(10), ts(5)),
                        ("r-non-oom", "t-non-oom", 1, "failed", ts(20), ts(15)),
                        ("r-rem", "p-remote-hung", 1, "completed", ts(30), ts(25)),
                        ("r-done", "p-done", 1, "completed", ts(10), ts(2)),
                    ],
                )
                oom_payload = json.dumps({"failure": {"class": "provider_error", "code": "oom_kill", "message": "SECRET_OOM_MSG"}})
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?)",
                    [
                        ("e-frac", "t-oom-frac", "r-oom-frac", 1, "error", "failed", frac_inside, oom_payload),
                        ("e-rec", "t-oom-rec", "r-oom-rec-1", 1, "error", "failed", ts(35), oom_payload),
                        ("e-non", "t-non-oom", "r-non-oom", 1, "error", "failed", ts(15), json.dumps({"failure": {"class": "usage_limit", "code": "RATE_LIMIT", "message": "SECRET_RL"}})),
                        ("e-old", "t-old", "r-old", 1, "error", "failed", ts_s(26 * 3600 - 60), oom_payload),
                    ],
                )
                con.executemany(
                    "INSERT INTO orchestration_v2_projection_subagents VALUES (?,?,?,?,?,?,?,?,?)",
                    [
                        ("sa-rem", "p-remote-hung", None, "running", ts(30), ts(30), None, None, "r-rem"),
                        ("sa-done", "p-done", None, "completed", ts(10), ts(2), ts(2), None, "r-done"),
                    ],
                )
                if add_indexes:
                    con.executescript(
                        """
                        CREATE INDEX orchestration_v2_projection_threads_active_shell_idx
                          ON orchestration_v2_projection_threads(updated_at, thread_id, project_id)
                          WHERE deleted_at IS NULL AND archived_at IS NULL;
                        CREATE INDEX orchestration_v2_projection_subagents_settled_idx
                          ON orchestration_v2_projection_subagents(thread_id, status, completion_delivery_state, run_id);
                        CREATE INDEX orchestration_v2_projection_turn_items_failed_error_idx
                          ON orchestration_v2_projection_turn_items(thread_id, run_id, updated_at DESC, ordinal DESC, turn_item_id DESC)
                          WHERE type = 'error' AND status = 'failed';
                        """
                    )
                    eqp_t = str(con.execute(
                        "EXPLAIN QUERY PLAN SELECT thread_id FROM orchestration_v2_projection_threads "
                        "WHERE deleted_at IS NULL AND archived_at IS NULL AND updated_at >= ?",
                        (ts_s(25 * 3600),),
                    ).fetchall())
                    self.assertIn("orchestration_v2_projection_threads_active_shell_idx", eqp_t)
                    eqp_s = str(con.execute(
                        "EXPLAIN QUERY PLAN SELECT DISTINCT thread_id, status "
                        "FROM orchestration_v2_projection_subagents "
                        "WHERE lower(coalesce(status, '')) IN ('queued','preparing','starting','running','waiting','pending')"
                    ).fetchall())
                    self.assertIn("orchestration_v2_projection_subagents_settled_idx", eqp_s)
                    eqp_e = str(con.execute(
                        "EXPLAIN QUERY PLAN SELECT DISTINCT thread_id, run_id "
                        "FROM orchestration_v2_projection_turn_items "
                        "WHERE type = 'error' AND status = 'failed' AND updated_at >= ?",
                        (ts_s(24 * 3600),),
                    ).fetchall())
                    self.assertIn("orchestration_v2_projection_turn_items_failed_error_idx", eqp_e)
                con.commit()
                con.close()

            out_idx = mod["probe"](home_idx, lambda: "0.1.17-nightly.20261218.6431", include_turns=True, now=now)
            out_raw = mod["probe"](home_raw, lambda: "0.1.17-nightly.20261218.6431", include_turns=True, now=now)
            self.assertEqual(out_idx, out_raw)
            self.assertEqual(out_idx["turns"]["counts"]["failed_unrecovered_24h"], 4)
            self.assertEqual(out_idx["turns"]["counts"]["failed_unrecovered_unsettled_24h"], 3)
            self.assertEqual(out_idx["turns"]["counts"]["failed_unrecovered_settled_24h"], 1)
            self.assertEqual(out_idx["turns"]["counts"]["oom_crash_unrecovered_24h"], 1)
            self.assertEqual(out_idx["turns"]["counts"]["child_bg_task_hung_gt_15m"], 1)
            self.assertNotIn("SECRET_", json.dumps(out_idx))


if __name__ == "__main__":
    unittest.main()
