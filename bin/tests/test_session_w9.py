"""siso-session-guard W9 (asks per 100 assistant turns) and the Gemini T3-ledger meter.

Known-bad controls: a final reply ending in `?` without the pause mark counts as an ask; the same reply with the pause
mark does not; a `?` in the middle of a turn (not its final reply) does not; tool results do not end a turn. The Gemini
parser runs on a synthetic T3 state DB, and a planted canary in message text never reaches the report."""
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest import mock

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(BIN), "tools"))
from control_plane import session_guard as G  # noqa: E402

CANARY = "zzw9canary5521"
PAUSE = "⛔"
NOW = time.mktime(time.strptime("2026-12-13 06:00", "%Y-%m-%d %H:%M")) - time.timezone
TS = "2026-12-13T02:00:00.000Z"


def dump(o):
    return json.dumps(o, separators=(",", ":")) + "\n"


def c_user(text):
    return dump({"type": "user", "timestamp": TS, "message": {"role": "user", "content": text}})


def c_tool_result():
    return dump({"type": "user", "timestamp": TS, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t", "content": f"done? {CANARY}?"}]}})


def c_asst(text):
    return dump({"type": "assistant", "timestamp": TS, "message": {"model": "claude-opus-5-5", "role": "assistant",
                 "content": [{"type": "text", "text": text}]}})


def x_msg(role, text):
    kind = "output_text" if role == "assistant" else "input_text"
    return dump({"timestamp": TS, "type": "response_item",
                 "payload": {"type": "message", "role": role, "content": [{"type": kind, "text": text}]}})


class AskPredicate(unittest.TestCase):
    def test_trailing_question_without_pause_is_ask(self):
        self.assertTrue(G.is_ask("Shall I ship it?"))
        self.assertTrue(G.is_ask("Want me to merge?**\n\n"))
        self.assertTrue(G.is_ask("Ok (merge now?)"))

    def test_pause_mark_is_not_ask(self):
        self.assertFalse(G.is_ask(f"{PAUSE} 1. paste the token. Ready?"))

    def test_statement_and_mid_question_are_not_asks(self):
        self.assertFalse(G.is_ask("Why? Because CI was red. Fixed and merged."))
        self.assertFalse(G.is_ask(""))
        self.assertFalse(G.is_ask(None))


class JsonlTurns(unittest.TestCase):
    def scan(self, lines):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.writelines(lines)
        self.addCleanup(os.unlink, f.name)
        meta = {}
        self.assertIsNotNone(G.scan_adoption(f.name, meta))
        return meta

    def test_claude_final_reply_decides(self):
        meta = self.scan([
            c_user(f"do it {CANARY}"), c_asst(f"Checking {CANARY}?"), c_tool_result(), c_asst("Shipped. Merge it?"),
            c_user("go"), c_asst(f"{PAUSE} 1. sign in. Continue?"),
            c_user("next"), c_asst("Done."),
        ])
        self.assertEqual((meta["source"], meta["turns"], meta["asks"]), ("claude", 3, 1))

    def test_codex_turns(self):
        meta = self.scan([
            dump({"timestamp": TS, "type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}),
            x_msg("user", "go"), x_msg("assistant", "Working?"), x_msg("assistant", "Should I push?"),
            x_msg("user", "yes"), x_msg("assistant", "Pushed."),
        ])
        self.assertEqual((meta["source"], meta["turns"], meta["asks"]), ("codex", 2, 1))


def t3_fixture(path):
    con = sqlite3.connect(path)
    con.executescript("""
    CREATE TABLE orchestration_v2_projection_runs (run_id TEXT, thread_id TEXT, provider TEXT, requested_at TEXT);
    CREATE TABLE orchestration_v2_projection_messages (message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT,
      streaming INTEGER, created_at TEXT, payload_json TEXT);
    CREATE TABLE orchestration_v2_projection_run_attempts (attempt_id TEXT, run_id TEXT);
    CREATE TABLE orchestration_v2_projection_provider_turns (provider_turn_id TEXT, run_attempt_id TEXT,
      payload_json TEXT);
    CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, project_id TEXT, payload_json TEXT);
    CREATE TABLE projection_projects (project_id TEXT, workspace_root TEXT);
    """)
    con.execute("INSERT INTO projection_projects VALUES ('p1', '/w/ACME_Workspace/x'), ('p2', '/w/advisors/y')")
    con.execute("INSERT INTO orchestration_v2_projection_threads VALUES ('th1','p1','{}'), ('th2','p2','{}')")
    runs = [  # run, thread, provider, requested_at, final text (None = no reply), input, output
        ("r1", "th1", "antigravityUltra20x", "2026-12-13T01:00:00.000Z", f"Ship it {CANARY}?**", 100, 10),
        ("r2", "th1", "antigravity", "2026-12-13T01:10:00.000Z", f"{PAUSE} 1. paste key. ok?", 50, 5),
        ("r3", "th2", "antigravityPartner", "2026-12-13T01:20:00.000Z", "Merged.", 30, 3),
        ("r4", "th2", "antigravity", "2026-12-13T01:30:00.000Z", None, 7, 1),
        ("r5", "th2", "claudeAgent", "2026-12-13T01:40:00.000Z", "Done?", 1000, 100),
        ("r0", "th2", "antigravity", "2026-11-01T00:00:00.000Z", "old?", 9, 9),
    ]
    for run, th, prov, ts, text, i, o in runs:
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?)", (run, th, prov, ts))
        if text is not None:
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                        (run + "m0", th, run, "assistant", 0, ts, json.dumps({"text": "early? " + CANARY})))
            con.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?)",
                        (run + "m1", th, run, "assistant", 0, ts[:-5] + "9.000Z", json.dumps({"text": text})))
        con.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES (?,?)", (run + "a", run))
        con.execute("INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?)", (
            run + "t", run + "a", json.dumps({"turnTokenUsage": {"inputTokens": i, "outputTokens": o}})))
    con.commit()
    con.close()


@mock.patch.object(G, "PRODUCT_SEGMENTS", frozenset({"ACME_Workspace"}))   # the real list is private
class GeminiLedger(unittest.TestCase):
    def setUp(self):
        d = tempfile.mkdtemp()
        self.db = os.path.join(d, "t3.sqlite")
        t3_fixture(self.db)
        self.addCleanup(lambda: (os.unlink(self.db), os.rmdir(d)))

    def test_ledger_counts_gemini_turns_asks_tokens(self):
        led = G.t3_ledger(self.db, days=7, now=NOW)
        gem = led["gemini"]
        self.assertEqual((gem["runs"], gem["turns"], gem["asks"]), (4, 3, 1))
        self.assertEqual(gem["tokens"], 100 + 10 + 50 + 5 + 30 + 3 + 7 + 1)
        self.assertEqual(gem["sessions"], 2)
        self.assertEqual(gem["ff3"]["PRODUCT"], {"sessions": 1, "tokens": 165})
        self.assertEqual(gem["ff3"]["META"], {"sessions": 1, "tokens": 41})
        self.assertEqual((led["claude"]["turns"], led["claude"]["asks"]), (1, 1))

    def test_sql_matches_python_predicate(self):
        for text in ("a?", "a? ", "a?**", "a?)", f"{PAUSE} a?", "a.", "a? b", "?`\n"):
            con = sqlite3.connect(":memory:")
            got = con.execute("SELECT instr(:t, :p) = 0 AND substr(rtrim(:t, :s), -1, 1) = '?'",
                              {"t": text, "p": PAUSE, "s": G.ASK_TAIL_STRIP}).fetchone()[0]
            con.close()
            self.assertEqual(bool(got), G.is_ask(text), repr(text))

    def test_adoption_reports_gemini_measured_and_w9(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "s.jsonl")
        with open(p, "w") as f:
            f.writelines([c_user("go"), c_asst("Merge?"), c_user("x"), c_asst("Done.")])
        self.addCleanup(lambda: (os.unlink(p), os.rmdir(d)))
        rep = G.adoption(days=7, now=NOW, files=[(NOW, p)], t3_db=self.db)
        dn = rep["denominators"]
        ff = dn["FF3_meta_vs_product"]
        self.assertEqual(ff["gemini_source"], "MEASURED")
        self.assertEqual(ff["sources"]["gemini"], "MEASURED")
        w9 = dn["W9_asks_per_100_turns"]
        self.assertEqual(w9["by_source"]["claude"], {"turns": 2, "asks": 1, "asks_per_100_turns": 50.0})
        self.assertEqual(w9["by_source"]["gemini"]["asks"], 1)
        self.assertEqual(w9["all"], {"turns": 5, "asks": 2, "asks_per_100_turns": 40.0})
        out = json.dumps(rep) + G.render_adoption(rep)
        self.assertNotIn(CANARY, out)
        self.assertNotIn("ACME_Workspace", out)
        self.assertIn("W9_asks_per_100_turns: all 2/5 = 40.0", out)
        self.assertIn("gemini MEASURED", out)

    def test_missing_db_stays_unmeasured_never_zero(self):
        rep = G.adoption(days=7, now=NOW, files=[], t3_db=os.path.join(tempfile.gettempdir(), "nope-w9.sqlite"))
        dn = rep["denominators"]
        self.assertEqual(dn["FF3_meta_vs_product"]["gemini_source"], "UNMEASURED")
        self.assertEqual(dn["W9_asks_per_100_turns"]["by_source"]["gemini"]["asks_per_100_turns"], "UNMEASURED")
        self.assertEqual(dn["W9_asks_per_100_turns"]["t3_ledger"], "UNMEASURED")


if __name__ == "__main__":
    unittest.main()
