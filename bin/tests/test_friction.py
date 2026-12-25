"""siso-friction: T3, session, marathon, relay-line, privacy wall, and CLI tests."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(BIN), "tools"))
from control_plane import friction as F  # noqa: E402

CANARY = "SECRET-CANARY-PROMPT-sk-live-12345"


def run(script, *args, env=None, stdin=None):
    e = {k: v for k, v in os.environ.items() if not k.startswith("SISO_")}
    e.update(env or {})
    return subprocess.run([sys.executable, os.path.join(BIN, script), *args], capture_output=True, text=True,
                          env=e, input=stdin, timeout=60)


def json_blob():
    return json.dumps({"worktreePath": "/x", "text": CANARY})


def make_t3(path):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, title TEXT, updated_at TEXT,
      archived_at TEXT, deleted_at TEXT, payload_json TEXT);
    CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT,
      requested_at TEXT, payload_json TEXT);
    CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT PRIMARY KEY, item_count INTEGER);
    CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT, text TEXT);
    """)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    for i in range(3):
        c.execute("INSERT INTO orchestration_v2_projection_threads VALUES(?,?,?,NULL,NULL,?)",
                  (f"thread-{i}", f"title {CANARY}", now, json_blob()))
    c.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES('thread-0', 900)")
    for i, st in enumerate(["completed", "completed", "failed", "interrupted", "running"]):
        c.execute("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?)",
                  (f"run-{i}", "thread-0" if i < 4 else "thread-1", st, now, json_blob()))
    c.execute("INSERT INTO orchestration_v2_projection_runs VALUES('old','thread-2','running','2020-01-01T00:00:00.000Z',?)",
              (json_blob(),))
    c.execute("INSERT INTO orchestration_v2_projection_messages VALUES('m','thread-0',?)", (CANARY,))
    c.commit()
    c.close()


class Friction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def fixture(self):
        t3 = os.path.join(self.tmp, "t3.sqlite")
        make_t3(t3)
        sess = os.path.join(self.tmp, "sessions")
        os.makedirs(sess)
        with open(os.path.join(sess, "heavy.jsonl"), "w", encoding="utf-8") as f:
            for _ in range(210):
                f.write(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "text": CANARY, "info": {
                    "last_token_usage": {"input_tokens": 150000, "output_tokens": 10}}}}) + "\n")
        with open(os.path.join(sess, "claude.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"message": {"content": CANARY, "usage": {"input_tokens": 5, "cache_read_input_tokens": 1000,
                                                                         "output_tokens": 20}}}) + "\n")
        corr = os.path.join(self.tmp, "corrections.jsonl")
        with open(corr, "w", encoding="utf-8") as f:
            now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for cause in ["stalled", "stalled", "false-done", None]:
                f.write(json.dumps({"at": now, "label": "CORRECTION", "cause": cause, "text": CANARY, "title": CANARY}) + "\n")
            f.write(json.dumps({"at": now, "label": "ASK", "cause": "stalled", "text": CANARY}) + "\n")
        return t3, sess, corr

    def test_report_aggregates_and_never_leaks_text(self):
        t3, sess, corr = self.fixture()
        launchctl = "-\t0\tcom.siso.fine\n-\t1\tcom.siso.broken\n-\t-9\tactions.runner.x\n123\t0\tcom.apple.x\n-\t5\tcom.other\n"
        rep = F.report(7, 5, t3, [sess], [corr], disk_path=self.tmp, launchctl_text=launchctl)
        blob = json.dumps(rep)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn("sk-live", blob)
        t = rep["t3"]
        self.assertEqual((t["runs_in_window"], t["failed_or_interrupted"], t["running"]), (5, 2, 1))
        self.assertEqual(t["stale_running_gt_6h"], 1)
        self.assertEqual(t["bloated_thread_count"], 1)
        self.assertEqual(rep["sessions"]["flagged_count"], 1)
        self.assertEqual(rep["sessions"]["flagged"][0]["requests"], 210)
        self.assertEqual(rep["corrections"]["by_cause"], {"stalled": 2, "false-done": 1, "other": 1})
        self.assertEqual({a["label"] for a in rep["machine"]["failed_launch_agents"]}, {"com.siso.broken", "actions.runner.x"})
        self.assertIn("disk_free_gib", rep["machine"])
        sev = [r["severity"] for r in rep["action_queue"]]
        self.assertEqual(sev, sorted(sev, reverse=True))
        self.assertTrue(all(r["fix"] for r in rep["action_queue"]))
        self.assertEqual([r["rank"] for r in rep["action_queue"]], list(range(1, len(sev) + 1)))
        self.assertNotIn(CANARY, F.render(rep))

    def test_marathon_metrics_numeric_and_truncation_reported(self):
        _, sess, _ = self.fixture()
        with open(os.path.join(sess, "codex-mcp.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "response_item", "payload": {"type": "function_call", "namespace": "mcp__x",
                                                                     "arguments": CANARY}}) + "\n")
            f.write(json.dumps({"payload": {"info": {"last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 0,
                                                                          "cache_write_input_tokens": 0}}}}) + "\n")
        with open(os.path.join(sess, "codex-defs-only.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"type": "session_meta", "tools": [{"type": "namespace", "namespace": "mcp__x"}]}) + "\n")
            f.write(json.dumps({"payload": {"info": {"last_token_usage": {"input_tokens": 10}}}}) + "\n")
        with open(os.path.join(sess, "claude-write.jsonl"), "w", encoding="utf-8") as f:
            f.write(json.dumps({"message": {"usage": {"input_tokens": 0, "cache_creation_input_tokens": 5_000_000,
                                                      "output_tokens": 1}}}) + "\n")
        now = datetime.now(timezone.utc)
        s = F.session_stats([sess], 7, now)
        m = s["marathon"]
        self.assertEqual((s["files_discovered"], s["files_scanned"], s["files_truncated"]), (5, 5, 0))
        self.assertEqual(m["marathon_200t_sessions"], 1)
        total = 210 * 150000 + 1005 + 1000 + 10 + 5_000_000
        self.assertEqual(m["marathon_200t_token_share_pct"], round(100 * 210 * 150000 / total, 1))
        self.assertEqual(m["gt_100k_ctx_token_share_pct"], round(100 * (210 * 150000 + 5_000_000) / total, 1))
        self.assertEqual((m["codex_sessions"], m["zero_mcp_codex_sessions"]), (3, 2))
        self.assertGreater(m["cache_write_cost_share_est_pct"], 0)
        for v in m.values():
            self.assertIsInstance(v, (int, float))
        self.assertNotIn(CANARY, json.dumps(s))
        os.environ["SISO_FRICTION_MAX_SESSION_FILES"] = "2"
        try:
            t = F.session_stats([sess], 7, now)
        finally:
            del os.environ["SISO_FRICTION_MAX_SESSION_FILES"]
        self.assertEqual((t["files_discovered"], t["files_scanned"], t["files_truncated"]), (5, 2, 3))
        q = F.action_queue({}, t, {}, {}, 10)
        self.assertTrue(any(r["sink"] == "session scan truncated" for r in q))
        self.assertEqual(F.MAX_SESSION_FILES, 2000)

    def test_t3_opened_read_only_and_unchanged(self):
        t3, _, _ = self.fixture()
        with open(t3, "rb") as f:
            before = f.read()
        F.t3_stats(t3, 7, datetime.now(timezone.utc))
        with open(t3, "rb") as f:
            self.assertEqual(f.read(), before)
        self.assertFalse(os.path.exists(t3 + "-wal"))

    def test_relay_line_counts_threads_past_it_and_relays_run(self):
        t3, sess, corr = self.fixture()
        c = sqlite3.connect(t3)
        now = datetime.now(timezone.utc)
        stamp = now.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        c.execute("INSERT INTO orchestration_v2_projection_threads VALUES('settled-1','t',?,NULL,NULL,?)",
                  (stamp, json.dumps({"settledAt": stamp})))
        c.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES('settled-1', 700)")
        c.commit()
        c.close()
        log = os.path.join(self.tmp, "relays.jsonl")
        with open(log, "w", encoding="utf-8") as f:
            for ts, hop in ((now.strftime("%Y-%m-%dT%H:%M:%SZ"), 1), (now.strftime("%Y-%m-%dT%H:%M:%SZ"), 2),
                            ("2020-01-01T00:00:00Z", 1)):
                f.write(json.dumps({"ts": ts, "hop": hop, "parent": None, "lineage_root": None, "bytes": 900}) + "\n")
            f.write("not json\n")
        rep = F.report(7, 20, t3, [sess], [corr], disk_path=self.tmp, relays_path=log)
        r = rep["relay"]
        self.assertEqual((r["over_line"], r["over_line_unsettled"], r["relays_in_window"]), (2, 1, 2))
        self.assertEqual((r["line"], r["relays_by_hop"]), ({"items": 500, "runs": 15}, {"1": 1, "2": 1}))
        self.assertIn("Relay     line >500 items or >15 runs: 2 threads past it, 1 still unsettled; "
                      "2 relay-packs in the window", F.render(rep))
        [bloat] = [q for q in rep["action_queue"] if q["sink"].startswith("bloated")]
        self.assertIn("(1 still unsettled)", bloat["evidence"])
        self.assertIn("2 relay-packs in the window", bloat["evidence"])
        self.assertTrue(bloat["fix"].startswith("siso-chain relay-pack"))
        self.assertNotIn(CANARY, json.dumps(rep))
        none = F.report(7, 5, t3, [sess], [corr], disk_path=self.tmp, relays_path=os.path.join(self.tmp, "nope"))
        self.assertEqual((none["relay"]["relays_in_window"], none["relay"]["relay_log_found"]), (0, False))

    def test_relay_unsettled_is_unknown_without_thread_payloads(self):
        t3 = os.path.join(self.tmp, "old.sqlite")
        c = sqlite3.connect(t3)
        c.executescript("""
        CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, updated_at TEXT, archived_at TEXT, deleted_at TEXT);
        CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT);
        CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT, item_count INTEGER);""")
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        c.execute("INSERT INTO orchestration_v2_projection_threads VALUES('a',?,NULL,NULL)", (stamp,))
        c.execute("INSERT INTO orchestration_v2_projection_thread_item_counts VALUES('a', 900)")
        c.commit()
        c.close()
        t = F.t3_stats(t3, 7, datetime.now(timezone.utc))
        self.assertEqual((t["bloated_thread_count"], t["bloated_unsettled_count"]), (1, None))
        rep = F.report(7, 5, t3, [], [], disk_path=self.tmp, relays_path=os.path.join(self.tmp, "nope"))
        self.assertIn("1 threads past it; 0 relay-packs", F.render(rep))

    def test_cli_json_and_graceful_missing_sources(self):
        t3, sess, corr = self.fixture()
        r = run("siso-friction", "report", "--json", "--t3-db", t3, "--sessions-dir", sess, "--corrections", corr, "--top", "3")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn(CANARY, r.stdout)
        self.assertLessEqual(len(json.loads(r.stdout)["action_queue"]), 3)
        empty = os.path.join(self.tmp, "empty")
        os.makedirs(empty)
        r = run("siso-friction", "report", "--json", "--t3-db", os.path.join(self.tmp, "nope.sqlite"),
                "--sessions-dir", os.path.join(empty, "x"), "--corrections", os.path.join(empty, "c.jsonl"), env={"HOME": empty})
        self.assertEqual(r.returncode, 0, r.stderr)
        d = json.loads(r.stdout)
        self.assertFalse(d["t3"]["available"] or d["sessions"]["available"] or d["corrections"]["available"])
        text = run("siso-friction", "report", "--t3-db", t3, "--sessions-dir", sess, "--corrections", corr)
        self.assertIn("Ranked action queue", text.stdout)

    def test_wrong_schema_is_refused_not_read(self):
        bad = os.path.join(self.tmp, "bad.sqlite")
        c = sqlite3.connect(bad)
        c.execute("CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT)")
        c.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT)")
        c.execute("CREATE TABLE orchestration_v2_projection_thread_item_counts (thread_id TEXT)")
        c.commit()
        c.close()
        self.assertFalse(F.t3_stats(bad, 7, datetime.now(timezone.utc))["available"])


if __name__ == "__main__":
    unittest.main()
