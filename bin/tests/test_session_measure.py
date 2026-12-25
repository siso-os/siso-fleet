"""siso-session-guard measure + friction request de-duplication: exact numbers on a synthetic estate, null-not-imputed
unknowns, and a planted-canary test proving no transcript text, prompt, command, path or tool name leaves the meter."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(BIN), "tools"))
from control_plane import friction as F  # noqa: E402
from control_plane import session_guard as G  # noqa: E402

CANARY = "zzcanaryleak7731"  # lowercase on purpose: survives a lowercase-only filter, so only a real wall stops it
EVIL_TOOL = "zzcanarytool7731"
T0 = "2026-12-13T01:%02d:00.000Z"


def dump(o):
    return json.dumps(o, separators=(",", ":")) + "\n"


def claude_req(f, rid, minute, inp, cc, cr, out, tools=(), model="claude-opus-5-5"):
    usage = {"input_tokens": inp, "cache_creation_input_tokens": cc, "cache_read_input_tokens": cr,
             "output_tokens": out}
    blocks = [{"type": "text", "text": f"{CANARY} thinking about {CANARY}"}]
    blocks += [{"type": "tool_use", "id": f"toolu_{rid}{i}", "name": n, "input": {"command": f"rm {CANARY}"}}
               for i, n in enumerate(tools)]
    for b in blocks:  # Claude writes one line per content block, each repeating the request's usage
        f.write(dump({"parentUuid": "u", "isSidechain": False, "type": "assistant", "cwd": f"/home/{CANARY}",
                      "message": {"model": model, "id": f"msg_{rid}", "role": "assistant", "content": [b],
                                  "usage": usage},
                      "requestId": f"req_{rid}", "timestamp": T0 % minute}))


def codex_req(f, minute, inp, tools=()):
    for n in tools:
        kind = "function_call" if n == "apply_patch" else "custom_tool_call"
        f.write(dump({"timestamp": T0 % minute, "type": "response_item",
                      "payload": {"type": kind, "id": "fc", "status": "completed", "call_id": "c", "name": n,
                                  "input": f"*** Begin Patch {CANARY}"}}))
    usage = {"input_tokens": inp, "cached_input_tokens": 0, "cache_write_input_tokens": 0, "output_tokens": 5}
    f.write(dump({"timestamp": T0 % minute, "type": "token_usage_record",
                  "payload": {"model": "gpt-6.3-astra", "usage": usage}}))  # duplicate record: must not count
    f.write(dump({"timestamp": T0 % minute, "type": "event_msg",
                  "payload": {"type": "token_count", "info": {"last_token_usage": usage}}}))


def codex_compacted(f, minute, pre):
    rec = {"model": "gpt-6.3-astra", "usage": {"input_tokens": pre, "output_tokens": 9}} if pre else None
    f.write(dump({"timestamp": T0 % minute, "type": "compacted", "payload": {
        "message": CANARY, "replacement_history": [{"text": CANARY}] * 3,
        "retained_context": {"user_messages": [{"text": CANARY}] * 2, "assistant_messages": [{"text": CANARY}],
                             "verified_answers": []},
        "latest_token_usage_record": rec}}))


def build(root):
    proj = os.path.join(root, "claude", f"-home-{CANARY}")
    os.makedirs(os.path.join(proj, "sess1", "subagents"))
    with open(os.path.join(proj, f"{CANARY}-main.jsonl"), "w") as f:
        f.write(dump({"type": "user", "timestamp": T0 % 0,
                      "message": {"role": "user", "content": f'{CANARY} "subtype":"compact_boundary" "preTokens":1'}}))
        claude_req(f, "A", 1, 10, 1000, 0, 50, ["Read"])               # ctx 1010
        claude_req(f, "B", 2, 10, 500, 1010, 60, [EVIL_TOOL, "Bash"])  # ctx 1520
        claude_req(f, "C", 3, 10, 600, 1520, 70, ["Edit"])             # ctx 2130 -> fresh useful at request 3
        f.write(dump({"type": "system", "subtype": "compact_boundary", "content": CANARY, "timestamp": T0 % 4,
                      "compactMetadata": {"trigger": "auto", "preTokens": 5000, "postTokens": 800,
                                          "preservedMessages": {"allUuids": ["a", "b", "c"]},
                                          "preCompactDiscoveredTools": ["Read", EVIL_TOOL]}}))
        claude_req(f, "D", 5, 10, 890, 0, 20, ["mcp__" + CANARY])      # ctx 900
        claude_req(f, "E", 6, 10, 490, 900, 30, ["Write"])             # ctx 1400 -> recovered after 2 requests
    with open(os.path.join(proj, "sess1", "subagents", "agent-1.jsonl"), "w") as f:
        claude_req(f, "S", 1, 5, 100, 0, 5, ["Edit"], model="claude-sonnet-5-5")
    with open(os.path.join(proj, "sess1", "subagents", "agent-2.jsonl"), "w") as f:
        claude_req(f, "S2", 2, 5, 100, 105, 5, [], model=f"claude-opus-5-{CANARY}")  # model id carrying a canary
    with open(os.path.join(proj, "empty.jsonl"), "w") as f:
        f.write(dump({"type": "user", "message": {"content": CANARY}}))
    cdir = os.path.join(root, "codex", "2026", "12", "13")
    os.makedirs(cdir)
    with open(os.path.join(cdir, "rollout-main.jsonl"), "w") as f:
        f.write(dump({"timestamp": T0 % 0, "type": "session_meta", "payload": {"cwd": CANARY, "instructions": CANARY}}))
        f.write(dump({"timestamp": T0 % 0, "type": "turn_context",
                      "payload": {"cwd": f"/{CANARY}", "model": "gpt-6.3-astra", "summary": CANARY}}))
        codex_req(f, 1, 1000, ["exec"])
        codex_req(f, 2, 1600, ["apply_patch"])  # fresh useful: 2 requests
        codex_compacted(f, 3, 9000)
        codex_req(f, 4, 2000, ["exec"])
        codex_req(f, 5, 2500, ["apply_patch"])  # recovered: 2 requests, 2000+5+2500+5 tokens
    with open(os.path.join(cdir, "rollout-resumed.jsonl"), "w") as f:
        f.write(dump({"timestamp": T0 % 0, "type": "turn_context", "payload": {"model": "gpt-6.3-astra"}}))
        codex_compacted(f, 0, None)
        codex_req(f, 1, 3000, ["exec"])
        codex_req(f, 2, 3100, ["exec"])


class ModelLabel(unittest.TestCase):
    def test_only_versioned_known_words_pass(self):
        for raw, want in (("claude-opus-5-5", "claude-opus-5-5"), ("gpt-6.3-astra", "gpt-6.3-astra"),
                          ("gpt-5.1-codex-max", "gpt-5.1-codex-max"), ("gpt-6.2-sol", "gpt-6.2-sol"), ("o3", "o3"),
                          (f"claude-opus-5-{CANARY}", "claude-other"), (f"gpt-{CANARY}", "gpt-other"), ("", None)):
            self.assertEqual(F.model_label(raw), want, raw)


class Dedup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        build(self.tmp)

    def test_claude_requests_counted_once_per_request_id(self):
        p = os.path.join(self.tmp, "claude", f"-home-{CANARY}", f"{CANARY}-main.jsonl")
        d = F.scan_session_detail(p)
        self.assertEqual(d["requests"], 5)  # 12 usage lines, 5 requestIds
        self.assertEqual(d["ctx"], 1010 + 1520 + 2130 + 900 + 1400)

    def test_codex_token_usage_record_and_compacted_not_double_counted(self):
        d = F.scan_session_detail(os.path.join(self.tmp, "codex", "2026", "12", "13", "rollout-main.jsonl"))
        self.assertEqual(d["requests"], 4)
        self.assertEqual(d["ctx"], 1000 + 1600 + 2000 + 2500)
        self.assertTrue(d["codex"])


class Measure(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        build(self.tmp)
        self.rep = G.measure([self.tmp], days=3650, machine="testbox")

    def test_coverage_and_skips(self):
        c = self.rep["coverage"]
        self.assertEqual((c["sessions_found"], c["sessions_scanned"], c["sessions_measured"]), (6, 6, 5))
        self.assertEqual(c["skipped"], {"over_cap": 0, "unreadable": 0, "no_requests": 1})
        capped = G.measure([self.tmp], days=3650, max_files=2)["coverage"]
        self.assertEqual(capped["skipped"]["over_cap"], 4)

    def test_compactions_growth_and_recovery(self):
        t = self.rep["totals"]
        self.assertEqual(t["sessions"], 5)
        self.assertEqual(t["subagent_sessions"], 2)
        self.assertEqual(t["requests"], 5 + 2 + 4 + 2)
        cp = t["compactions"]
        self.assertEqual((cp["count"], cp["resume_starts"]), (2, 1))
        self.assertEqual(cp["by_trigger"], {"auto": 2})
        self.assertEqual(sorted([cp["fired_at_tokens"]["p50"], cp["fired_at_tokens"]["max"]]), [5000, 9000])
        self.assertEqual(cp["drop_tokens"]["max"], 9000 - 2000)
        rc = t["recovery_after_compaction"]
        self.assertEqual((rc["measurable"], rc["resumed_useful_work"], rc["unknown"]), (2, 2, 0))
        self.assertEqual(rc["requests_to_first_useful"]["max"], 2)
        fs = t["fresh_start"]
        self.assertEqual((fs["sessions"], fs["measurable"], fs["reached_useful_work"]), (2, 2, 2))
        by = {(g["source"], g["model"]): g for g in self.rep["groups"]}
        self.assertEqual(set(by), {("claude", "claude-opus-5-5"), ("claude", "claude-sonnet-5-5"),
                                   ("claude", "claude-other"),
                                   ("codex", "gpt-6.3-astra")})
        cl = by[("claude", "claude-opus-5-5")]
        self.assertEqual(cl["recovery_after_compaction"]["tokens_to_first_useful"]["p50"], 900 + 20 + 1400 + 30)
        self.assertEqual(cl["fresh_start"]["requests_to_first_useful"]["p50"], 3)
        self.assertEqual(cl["fresh_start"]["tokens_to_first_useful"]["p50"], 1010 + 50 + 1520 + 60 + 2130 + 70)
        self.assertEqual(cl["context_growth"]["tokens_per_turn_mean"], round((2130 - 1010 + 1400 - 900) / 3))
        self.assertEqual(cl["context_growth"]["tokens_per_minute_mean"], round((2130 - 1010 + 1400 - 900) / 3))
        self.assertEqual(cl["compactions"]["drop_tokens"]["p50"], 5000 - 900)
        self.assertEqual(cl["retained_task_evidence"]["preserved_messages"]["p50"], 3)
        self.assertEqual(cl["retained_task_evidence"]["discovered_tools"]["p50"], 2)
        self.assertEqual(cl["tool_calls_by_category"], {"read": 1, "other": 1, "exec": 1, "write": 2, "mcp": 1})
        cx = by[("codex", "gpt-6.3-astra")]
        self.assertEqual(cx["recovery_after_compaction"]["tokens_to_first_useful"]["p50"], 2000 + 5 + 2500 + 5)
        self.assertEqual(cx["fresh_start"]["requests_to_first_useful"]["p50"], 2)
        self.assertEqual(cx["retained_task_evidence"]["retained_user_messages"]["max"], 2)
        self.assertEqual(cx["retained_task_evidence"]["retained_history_items"]["p50"], 3)
        self.assertEqual(self.rep["totals"]["comparison"]["useful_resume_rate_after_compaction"], 1.0)

    def test_unknowns_stay_null(self):
        u = self.rep["totals"]["unknown"]
        self.assertEqual(u["recovery_unknown_codex_exec_only"], 1)  # resumed exec-only rollout: no write signal
        self.assertEqual(u["fresh_unknown_codex_exec_only"], 0)      # it is a resume start, not a fresh start
        self.assertEqual(u["requests_without_timestamp"], 0)
        empty = G.measure([os.path.join(self.tmp, "nothing")], days=1)
        t = empty["totals"]
        self.assertIsNone(t["context_growth"]["tokens_per_turn_mean"])
        self.assertIsNone(t["comparison"]["recovery_over_fresh_tokens_p50"])
        self.assertIsNone(t["recovery_after_compaction"]["tokens_to_first_useful"]["p50"])

    def test_planted_canary_never_leaks(self):
        outs = [json.dumps(self.rep), G.render_measure(self.rep)]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SISO_", "PYTHONPATH"))}
        for extra in (["--json"], [], ["--json", "--totals-only"]):
            r = subprocess.run([sys.executable, os.path.join(BIN, "siso-session-guard"), "measure", "--days", "3650",
                                "--sessions-dir", self.tmp, "--machine", "testbox", *extra],
                               capture_output=True, text=True, env=env, timeout=60)
            self.assertEqual(r.returncode, 0, r.stderr)
            outs.append(r.stdout + r.stderr)
        for out in outs:
            for bad in (CANARY, EVIL_TOOL, "zzcanary", self.tmp, "Begin Patch", "rm ", "subagents", ".jsonl",
                        "req_", "msg_", "toolu_"):
                self.assertNotIn(bad, out, bad)

    def test_bad_measure_input_exits_2(self):
        for args in (["--days", "0"], ["--days", "x"], ["--max-files", "0"]):
            r = subprocess.run([sys.executable, os.path.join(BIN, "siso-session-guard"), "measure", *args],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 2, args)


if __name__ == "__main__":
    unittest.main()
