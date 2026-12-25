"""siso-session-guard: breaker thresholds, allowlisted config audit, privacy canary, symlinked CLI from any CWD."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(BIN), "tools"))
from control_plane import session_guard as G  # noqa: E402

CANARY = "SECRET-CANARY-sk-" + "ant-api03-zzz"
TOKEN = "ghp" + "_CANARYTOKEN0000000000000000000000"


def clean_env(extra=None):
    e = {k: v for k, v in os.environ.items()
         if not k.startswith(("SISO_", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "PYTHONPATH"))}
    e.update(extra or {})
    return e


def guard(*args, env=None, start=inproc.run):
    kw = {"capture_output": True, "timeout": 60} if start is subprocess.run else {}
    return start([sys.executable, os.path.join(BIN, "siso-session-guard"), *args], text=True, env=clean_env(env), **kw)


class Band(unittest.TestCase):
    def test_bands(self):
        cases = [((0, 0), "ok"), ((59, 99_999), "ok"), ((60, 0), "high"), ((0, 100_000), "high"),
                 ((99, 119_999), "high"), ((100, 0), "very-high"), ((0, 120_000), "very-high"),
                 ((250, 300_000), "very-high")]
        for (t, c), want in cases:
            r = G.check(t, c)
            self.assertEqual(r["band"], want, (t, c))
            self.assertEqual(r["exit_code"], 0)
            self.assertTrue(r["advisory"])

    def test_measured_numbers_behind_the_band(self):
        r = G.check(50, 150_000)
        self.assertEqual(r["measured"]["ctx_per_turn_avg"], 3000)
        self.assertEqual(r["measured"]["ctx_vs_high_line"], 1.5)
        self.assertEqual(r["over"], [{"metric": "ctx_tokens", "value": 150_000, "line": 120_000, "band": "very-high"}])
        self.assertIsNone(G.check(0, 5)["measured"]["ctx_per_turn_avg"])
        self.assertIn("hypothesis", r["note"])

    def test_bad_input_is_the_only_nonzero_exit(self):
        for args in (["--turns", "-1", "--ctx", "5"], ["--turns", "1", "--ctx", "-5"], ["--turns", "x", "--ctx", "1"],
                     ["--turns", "1"], []):
            r = guard("check", *args)
            self.assertEqual(r.returncode, 2, args)
        with self.assertRaises(ValueError):
            G.check(-1, 0)


class Audit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.seats = []
        for name, cfg in (("claude-alpha", {"autoCompactWindow": 363000, "apiKeyHelper": f"echo {CANARY}",
                                                  "env": {"ANTHROPIC_API_KEY": CANARY, "GH_TOKEN": TOKEN},
                                                  "primaryApiKey": CANARY, "oauthAccount": {"token": TOKEN}}),
                          ("claude-ok", {"autoCompactWindow": 100000, "subagentPromptCacheTtl": "1h",
                                         "env": {"SECRET": CANARY}}),
                          ("claude-evil", {"autoCompactWindow": CANARY, "subagentPromptCacheTtl": CANARY})):
            d = os.path.join(self.tmp, name)
            os.makedirs(d)
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump(cfg, f)
            self.seats.append(d)
        os.makedirs(os.path.join(self.tmp, "claude-nosettings"))
        self.seats.append(os.path.join(self.tmp, "claude-nosettings"))
        self.codex = os.path.join(self.tmp, "config.toml")
        with open(self.codex, "w") as f:
            f.write(f'model = "gpt-6"\nmodel_context_window = 372000\napi_key = "{CANARY}"\n'
                    f'model_auto_compact_token_limit = "{CANARY}"\n\n[mcp_servers.x]\nenv = {{ TOKEN = "{TOKEN}" }}\n'
                    f'model_auto_compact_token_limit = 50000\n')
        self.sess = os.path.join(self.tmp, "sessions")
        os.makedirs(self.sess)
        with open(os.path.join(self.sess, "rollout-hot-0123456789ab.jsonl"), "w") as f:
            for _ in range(90):
                f.write(json.dumps({"type": "event_msg", "text": CANARY, "payload": {"info": {"last_token_usage": {
                    "input_tokens": 130000, "cached_input_tokens": 120000, "output_tokens": 10}}}}) + "\n")
        with open(os.path.join(self.sess, "small.jsonl"), "w") as f:
            f.write(json.dumps({"message": {"content": CANARY, "usage": {"input_tokens": 5, "output_tokens": 2}}}) + "\n")
        old = os.path.join(self.sess, "old-marathon.jsonl")
        with open(old, "w") as f:
            for _ in range(300):
                f.write(json.dumps({"payload": {"last_token_usage": {"input_tokens": 200000}}}) + "\n")
        t = time.time() - 7 * 3600
        os.utime(old, (t, t))
        self.env = {"SISO_GUARD_CLAUDE_DIRS": os.pathsep.join(self.seats), "SISO_GUARD_CODEX_CONFIG": self.codex}

    def audit(self):
        old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        try:
            return G.audit([self.sess])
        finally:
            for k, v in old.items():
                os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)

    def test_flags_and_allowlist(self):
        rep = self.audit()
        by = {r["config"]: r for r in rep["configs"]}
        self.assertEqual(set(by), {"claude:alpha", "claude:ok", "claude:evil", "codex"})
        for r in rep["configs"]:
            self.assertLessEqual(set(r["keys"]), set(G.CLAUDE_KEYS) | set(G.CODEX_KEYS))
        self.assertEqual({f["flag"] for f in by["claude:alpha"]["flags"]},
                         {"auto_compact_window_high", "subagent_prompt_cache_ttl_missing"})
        self.assertEqual(by["claude:ok"]["flags"], [])
        self.assertEqual(by["claude:evil"]["keys"], {"autoCompactWindow": None, "subagentPromptCacheTtl": None})
        # section-scoped limit must not count; quoted non-numeric value is ignored
        self.assertEqual(by["codex"]["keys"], {"model_context_window": 372000, "model_auto_compact_token_limit": None})
        self.assertEqual([f["flag"] for f in by["codex"]["flags"]], ["codex_window_uncapped"])
        m = rep["marathons"]
        self.assertEqual(m["active_marathon_count"], 1)  # the 7h-old 300-turn file is outside the 6h window
        self.assertEqual(m["sessions"][0]["session"], "0123456789ab")
        self.assertEqual(m["sessions"][0]["advisory_band"], "very-high")
        self.assertEqual(rep["status"], "attention")

    def test_codex_limit_satisfies(self):
        with open(self.codex, "w") as f:
            f.write("model_context_window = 372000\nmodel_auto_compact_token_limit = 110000\n")
        by = {r["config"]: r for r in self.audit()["configs"]}
        self.assertEqual(by["codex"]["flags"], [])

    def assert_clean(self, out):
        for bad in (CANARY, TOKEN, "sk-ant", "ghp_", "apiKeyHelper", "ANTHROPIC_API_KEY", "primaryApiKey",
                    "oauthAccount", "api_key", "mcp_servers", self.tmp, "settings.json", "config.toml"):
            self.assertNotIn(bad, out)

    def test_privacy_canary_json_and_text(self):
        self.assert_clean(json.dumps(self.audit()))
        self.assert_clean(G.render_audit(self.audit()))
        for extra in (["--json"], []):
            r = guard("audit", "--sessions-dir", self.sess, *extra, env=self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assert_clean(r.stdout + r.stderr.replace(self.tmp, ""))

    def test_symlinked_cli_from_unrelated_cwd_without_pythonpath(self):
        link_dir = os.path.join(self.tmp, "linkbin")
        cwd = os.path.join(self.tmp, "elsewhere")
        os.makedirs(link_dir)
        os.makedirs(cwd)
        link = os.path.join(link_dir, "siso-session-guard")
        os.symlink(os.path.join(BIN, "siso-session-guard"), link)
        r = subprocess.run([link, "check", "--turns", "100", "--ctx", "1", "--json"], cwd=cwd,
                           capture_output=True, text=True, env=clean_env(), timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["band"], "very-high")
        r = subprocess.run([link, "audit", "--sessions-dir", self.sess], cwd=cwd, capture_output=True, text=True,
                           env=clean_env(self.env), timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("codex_window_uncapped", r.stdout)
        self.assert_clean(r.stdout)


# The owner's decision (13 Dec): thresholds are advisory only. No automatic reset, compaction, relay or handoff, no
# blocking exit code, no "handoff_required". This class is the known-bad control for the original hard breaker.
BANNED = re.compile(r"handoff|relay|fresh[ _-]?runner|/compact|\breset\b|restart|start (?:a )?(?:new|fresh)", re.I)
HIGH = [(t, c) for t in (0, 59, 60, 99, 100, 250, 10_000) for c in (0, 99_999, 100_000, 120_000, 400_000, 10**9)]


class AdvisoryOnly(unittest.TestCase):
    def assert_advisory(self, text):
        self.assertIsNone(BANNED.search(text), text)

    def test_check_never_blocks_or_instructs_a_handoff(self):
        for t, c in HIGH:
            r = G.check(t, c)
            self.assertEqual(r.get("exit_code", 0), 0, (t, c))
            self.assert_advisory(json.dumps(r))
            self.assert_advisory(G.render_check(r))

    def test_cli_check_exits_zero_for_every_valid_input(self):
        for t, c in HIGH[::5] + [(100, 120_000), (10_000, 10**9)]:
            for extra in (["--json"], []):
                r = guard("check", "--turns", str(t), "--ctx", str(c), "--session", "rollout-abc", *extra)
                self.assertEqual(r.returncode, 0, (t, c, r.stderr))
                self.assert_advisory(r.stdout + r.stderr)

    def test_audit_of_a_marathon_session_gives_no_handoff_instruction(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        with open(os.path.join(tmp, "rollout-hot-0123456789ab.jsonl"), "w") as f:
            for _ in range(300):
                f.write(json.dumps({"payload": {"info": {"last_token_usage": {"input_tokens": 300000}}}}) + "\n")
        env = {"SISO_GUARD_CLAUDE_DIRS": os.path.join(tmp, "none"), "SISO_GUARD_CODEX_CONFIG": os.path.join(tmp, "x")}
        for extra in (["--json"], []):
            r = guard("audit", "--sessions-dir", tmp, *extra, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("0123456789ab", r.stdout)
            self.assert_advisory(r.stdout + r.stderr)


class SeamAwareDecide(unittest.TestCase):
    """IDEA-095: pure numeric seam-aware relay decision beside `check`."""

    def test_defer_window_exact_floor_formula(self):
        # floor(r * c0 / (ctx - c0))
        self.assertEqual(G.defer_window(120_000, start_ctx=16_600, resume_reqs=7), (7 * 16_600) // (120_000 - 16_600))
        self.assertEqual(G.defer_window(120_000, start_ctx=16_600, resume_reqs=7), 1)
        self.assertEqual(G.defer_window(140_000, start_ctx=16_600, resume_reqs=7), 0)
        self.assertEqual(G.defer_window(125_000, start_ctx=30_000, resume_reqs=7), 2)
        self.assertEqual(G.defer_window(125_000, start_ctx=30_000, resume_reqs=4), 1)
        self.assertIsNone(G.defer_window(16_600, start_ctx=16_600, resume_reqs=7))
        self.assertIsNone(G.defer_window(10_000, start_ctx=16_600, resume_reqs=7))

    def test_warn_band_defers_to_seam_instead_of_compact(self):
        for ctx, turns in ((100_000, 30), (110_000, 45), (119_999, 59), (50_000, 60), (80_000, 99)):
            with self.subTest(ctx=ctx, turns=turns):
                r = G.decide(ctx, turns, seam=False, remaining=10)
                self.assertEqual(r["action"], "defer_to_seam")
                self.assertEqual(r["exit_code"], 1)
                self.assertEqual(r["band"], "high")
                self.assertEqual(r["command"], "siso-chain relay-pack")
                self.assertFalse(r["use_compact"])

    def test_past_120k_relays_now_unless_seam_within_defer_window(self):
        # ctx=125k, c0=30k, r=7 -> window = floor(210k / 95k) = 2
        for rem, want_action, want_rc in (
            (1, "defer_to_seam", 1),
            (2, "defer_to_seam", 1),
            (3, "relay_now", 2),
            (0, "relay_now", 2),
            (None, "relay_now", 2),
        ):
            with self.subTest(remaining=rem):
                r = G.decide(125_000, 50, seam=False, remaining=rem, start_ctx=30_000)
                self.assertEqual(r["math"]["defer_window"], 2)
                self.assertEqual((r["action"], r["exit_code"]), (want_action, want_rc))
                self.assertEqual(r["command"], "siso-chain relay-pack")

        # Far past 120k (ctx=160k, default c0=16.6k, r=7 -> window = 0): even remaining=1 relays now
        r = G.decide(160_000, 50, seam=False, remaining=1)
        self.assertEqual(r["math"]["defer_window"], 0)
        self.assertEqual((r["action"], r["exit_code"]), ("relay_now", 2))

    def test_at_seam_relays_on_threshold_or_accretion_and_reuses_only_when_small_warm_same_artifact(self):
        # At a seam in warn or very-high band -> relay_now (exit 2)
        for ctx, turns in ((100_000, 20), (130_000, 40), (30_000, 60), (30_000, 100)):
            r = G.decide(ctx, turns, seam=True, same_artifact=True, idle_s=10)
            self.assertEqual((r["action"], r["exit_code"]), ("relay_now", 2), (ctx, turns))

        # Fresh 0/0 at seam -> continue (exit 0)
        self.assertEqual(G.decide(0, 0, seam=True)["exit_code"], 0)

        # Under accretion floor: same_artifact AND ctx < 40k AND idle < 3600 -> continue (exit 0)
        r_ok = G.decide(39_999, 15, seam=True, idle_s=3599, same_artifact=True)
        self.assertEqual((r_ok["action"], r_ok["exit_code"], r_ok["command"]), ("continue", 0, None))

        # Violating any accretion rule at seam -> relay_now (exit 2)
        for kw in (
            dict(ctx=40_000, turns=15, seam=True, idle_s=60, same_artifact=True),
            dict(ctx=25_000, turns=15, seam=True, idle_s=3600, same_artifact=True),
            dict(ctx=25_000, turns=15, seam=True, idle_s=60, same_artifact=False),
        ):
            with self.subTest(**kw):
                r = G.decide(**kw)
                self.assertEqual((r["action"], r["exit_code"]), ("relay_now", 2))
                self.assertEqual(r["command"], "siso-chain relay-pack")

    def test_ok_band_mid_task_continues_exit_0(self):
        r = G.decide(80_000, 40, seam=False, remaining=5)
        self.assertEqual((r["action"], r["exit_code"], r["command"]), ("continue", 0, None))

    def test_decide_cli_exit_codes_json_text_and_bad_input(self):
        # exit 0: continue
        r0 = guard("decide", "--ctx", "50000", "--turns", "20", "--json", start=subprocess.run)
        self.assertEqual(r0.returncode, 0, r0.stderr)
        self.assertEqual(json.loads(r0.stdout)["action"], "continue")

        # exit 1: warn band defer to seam (names siso-chain relay-pack, no /compact)
        r1 = guard("decide", "--ctx", "110000", "--turns", "40")
        self.assertEqual(r1.returncode, 1, r1.stderr)
        self.assertIn("defer_to_seam", r1.stdout)
        self.assertIn("siso-chain relay-pack", r1.stdout)

        # exit 1: past 120k with seam within floor(r*c0/(ctx-c0))
        r1b = guard("decide", "--ctx", "125000", "--turns", "40", "--remaining", "2", "--start-ctx", "30000", "--json")
        self.assertEqual(r1b.returncode, 1, r1b.stderr)
        self.assertEqual(json.loads(r1b.stdout)["reason"], "seam_within_defer_window")

        # exit 2: past 120k with seam outside window
        r2 = guard("decide", "--ctx", "140000", "--turns", "40", "--remaining", "2", "--json")
        self.assertEqual(r2.returncode, 2, r2.stderr)
        self.assertEqual(json.loads(r2.stdout)["action"], "relay_now")

        # invalid negative input -> exit 2 with error on stderr
        rbad = guard("decide", "--ctx", "-1", "--turns", "5")
        self.assertEqual(rbad.returncode, 2)
        self.assertIn("must be >= 0", rbad.stderr)


class HonestMeter(unittest.TestCase):
    """FF-3 token meter (trim audit work-value FF-3): each request once, only events inside the window, and a loud
    failure instead of a silent 2,000-file cap. Synthetic fixtures only; no real transcript is read."""
    NOW = 1_800_000_000  # fixed epoch so the window is deterministic

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.claude = os.path.join(self.tmp, "claude")
        self.codex = os.path.join(self.tmp, "codex")
        os.makedirs(self.claude)
        os.makedirs(self.codex)
        old = os.environ.pop("SISO_FRICTION_MAX_SESSION_FILES", None)
        if old is not None:
            self.addCleanup(os.environ.__setitem__, "SISO_FRICTION_MAX_SESSION_FILES", old)

    def iso(self, ago_s):
        return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(self.NOW - ago_s))

    def write(self, d, name, objs):
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.writelines(json.dumps(o, separators=(",", ":")) + "\n" for o in objs)
        os.utime(p, (self.NOW - 60, self.NOW - 60))
        return p

    def claude_msg(self, ago_s, mid, usage, block="text"):
        return {"type": "assistant", "timestamp": self.iso(ago_s), "requestId": f"req_{mid}",
                "cwd": "/home/user/Projects/siso-omarchy",
                "message": {"id": f"msg_{mid}", "model": "claude-opus-5-5", "role": "assistant",
                            "content": [{"type": block, "text": CANARY}], "usage": usage}}

    def ff3(self, days=1.0, **kw):
        rep = G.adoption([self.claude, self.codex], days=days, now=self.NOW, **kw)
        return rep, rep["denominators"]["FF3_meta_vs_product"]

    def test_usage_and_its_iterations_count_once(self):
        one = {"input_tokens": 100, "output_tokens": 10, "cache_creation_input_tokens": 50,
               "cache_read_input_tokens": 1000, "cache_creation": {"ephemeral_5m_input_tokens": 50}}
        usage = {**one, "iterations": [dict(one)]}  # equal to the top level, as on 5,402 of 5,402 real lines
        # Claude repeats one request's usage on every content-block line: two lines, one request
        self.write(self.claude, "s-dup.jsonl", [self.claude_msg(600, "a", usage),
                                                self.claude_msg(599, "a", usage, block="thinking")])
        rep, ff = self.ff3()
        self.assertEqual(ff["tokens"]["META"], 1160)  # not 2320 (iterations) nor 4640 (+ per-line repeat)
        self.assertNotIn(CANARY, json.dumps(rep))

    @mock.patch.object(G, "PRODUCT_SEGMENTS", frozenset({"acme-web"}))   # the real list is private
    def test_only_events_inside_the_window_count(self):
        u = lambda n: {"input_tokens": n, "output_tokens": 0}  # noqa: E731
        # the file's mtime is inside the 1-day window, but most of its tokens were spent 3 days earlier
        self.write(self.claude, "s-old.jsonl", [self.claude_msg(3 * 86400, "old", u(5000)),
                                                self.claude_msg(3600, "new", u(7))])
        tc = lambda ago, total, kind="event_msg": {  # noqa: E731
            "timestamp": self.iso(ago), "type": kind,
            "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": total}}}}
        self.write(self.codex, "rollout-p.jsonl", [
            {"timestamp": self.iso(4 * 86400), "type": "turn_context",
             "payload": {"model": "gpt-6.3-astra", "cwd": "/home/user/ACME_Workspace/acme-web"}},
            tc(4 * 86400, 1000), tc(2 * 86400, 1500),   # before the window: baseline only
            tc(7200, 1590),                             # +90 inside the window
            tc(7100, 1590, kind="token_usage_record"),  # duplicate record: never counted
            tc(3600, 1600)])                            # +10 inside the window
        rep, ff = self.ff3()
        self.assertEqual(ff["tokens"], {"META": 7, "PRODUCT": 100, "UNMEASURED": "UNMEASURED"})
        self.assertEqual(ff["meta_token_share"]["share"], round(7 / 107, 4))
        self.assertEqual(rep["unknown"]["usage_outside_window"], 3)
        # widening the window brings the old spend back, so the exclusion is by event time, not by file
        _, wide = self.ff3(days=5)
        self.assertEqual(wide["tokens"]["META"], 5007)
        self.assertEqual(wide["tokens"]["PRODUCT"], 1600)

    def test_more_than_2000_files_fails_loudly(self):
        self.assertEqual(G.F.max_session_files(), 2000)
        line = self.claude_msg(600, "x", {"input_tokens": 1, "output_tokens": 0})
        for i in range(2001):
            self.write(self.claude, f"s-{i:04d}.jsonl", [line])
        with self.assertRaises(G.SessionCapExceeded) as cm:
            self.ff3()
        self.assertEqual((cm.exception.found, cm.exception.cap), (2001, 2000))
        with self.assertRaises(G.SessionCapExceeded):
            G.measure([self.claude], days=1, now=self.NOW)
        # an explicit sample is allowed, but it says so and refuses a token share
        rep, ff = self.ff3(max_files=2000)
        self.assertEqual(rep["coverage"], {"files_found": 2001, "files_scanned": 2000, "over_cap": 1})
        self.assertEqual(ff["meta_token_share"]["share"], "UNMEASURED")
        # the CLI exits 3 with the reason on stderr instead of printing a partial number
        for p in os.listdir(self.claude):
            os.utime(os.path.join(self.claude, p))  # the CLI's window ends at the real now
        r = subprocess.run([sys.executable, os.path.join(BIN, "siso-session-guard"), "adoption", "--json",
                            "--sessions-dir", self.claude], capture_output=True, text=True, env=clean_env(), timeout=120)
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual(r.stdout, "")
        self.assertIn("2001 session files in the window exceed the cap of 2000", r.stderr)


if __name__ == "__main__":
    unittest.main()
