"""siso-session-guard adoption: nested-call-aware efficiency-tool meter.

Known-bad controls: a Codex session whose MCP calls happen inside `exec` (code mode) is counted; a session that only
mentions tool names in text, tool outputs, tool declarations or as a grep argument counts 0. Output is fixed enums
and counts only: a planted canary in commands, arguments and messages never leaves the meter."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(BIN), "tools"))
from control_plane import session_guard as G  # noqa: E402

CANARY = "zzadoptcanary4417"
DAY1, DAY2 = "2026-12-12T23:%02d:00.000Z", "2026-12-13T02:%02d:00.000Z"
NOW = time.mktime(time.strptime("2026-12-13 06:00", "%Y-%m-%d %H:%M")) - time.timezone


def dump(o):
    return json.dumps(o, separators=(",", ":")) + "\n"


def codex_ctx(model="gpt-6.3-astra"):
    return dump({"timestamp": DAY2 % 0, "type": "turn_context", "payload": {"model": model, "cwd": f"/{CANARY}"}})


def codex_call(ts, name, inp, kind="custom_tool_call"):
    key = "input" if kind == "custom_tool_call" else "arguments"
    return dump({"timestamp": ts, "type": "response_item",
                 "payload": {"type": kind, "name": name, "call_id": "c", key: inp}})


def codex_output(ts, text):
    return dump({"timestamp": ts, "type": "response_item",
                 "payload": {"type": "custom_tool_call_output", "call_id": "c", "output": text}})


def claude_line(ts, blocks, model="claude-opus-5-5"):
    return dump({"type": "assistant", "timestamp": ts, "requestId": "req_x",
                 "message": {"model": model, "role": "assistant", "content": blocks,
                             "usage": {"input_tokens": 10, "output_tokens": 1}}})


def tool_use(name, inp):
    return {"type": "tool_use", "id": "toolu_1", "name": name, "input": inp}


NESTED_JS = (f"const r = await tools.mcp__siso_codegraph__codegraph_find({{query: '{CANARY}'}});\n"
             f"const s = await tools.mcp__siso_codegraph__codegraph_slice({{target: '{CANARY}'}});\n"
             f"await tools.mcp__siso_control__lease_check({{repo: 'siso-os', paths: ['{CANARY}']}});\n"
             f"await tools.mcp__token_factory__tf_work({{task: '{CANARY}'}});\n"
             f"await tools.exec_command({{cmd: `quiet-pass -- python3 -m unittest {CANARY}`}});\n"
             f"await tools.exec_command({{cmd: \"cd /x && siso-chain orient {CANARY}\"}});")

MENTION_ONLY_JS = (f"// remember tools.mcp__siso_codegraph__codegraph_find exists\n"
                   f"const note = 'mcp__siso_control__lease_check( is the call';\n"
                   f"await tools.exec_command({{cmd: `grep -rn \"quiet-pass\" docs && echo siso-chain codegraph find`}});\n"
                   f"await tools.exec_command({{cmd: `cat bin/siso-chain | head; rg tf_work {CANARY}`}});")


class Fixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.codex = os.path.join(self.tmp, "codex")
        self.claude = os.path.join(self.tmp, "claude")
        os.makedirs(self.codex)
        os.makedirs(self.claude)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, d, name, lines):
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.writelines(lines)
        os.utime(p, (NOW - 60, NOW - 60))
        return p

    def adoption(self, dirs=None):
        return G.adoption(dirs or [self.codex, self.claude], days=2, now=NOW)

    def assert_clean(self, text):
        if text.lstrip().startswith("{"):  # the fixed `definitions` text names the syntax it counts; data must not
            obj = json.loads(text)
            for o in (obj, obj.get("adoption") or {}):
                o.pop("definitions", None)
            text = json.dumps(obj)
        self.assertNotIn(CANARY, text)
        for raw in ("mcp__siso_codegraph__", "tools.mcp", "exec_command", "unittest", "orient"):
            self.assertNotIn(raw, text)


class NestedAware(Fixture):
    def test_codex_nested_exec_calls_are_counted(self):
        self.write(self.codex, "rollout-a.jsonl", [
            codex_ctx(),
            # the tool declarations a model sees are text, not calls
            codex_output(DAY2 % 1, "declare function mcp__siso_codegraph__codegraph_find(args: {query: string})"),
            codex_call(DAY2 % 2, "exec", NESTED_JS),
        ])
        rep = self.adoption()
        t = rep["totals"]
        self.assertEqual(t["by_channel"], {"direct_mcp": 0, "nested_exec": 4, "cli": 2})
        self.assertEqual({k: v for k, v in t["by_tool"].items() if v},
                         {"codegraph.find": 1, "codegraph.slice": 1, "siso-control.lease_check": 1,
                          "token-factory.tf_work": 1, "quiet-pass": 1, "siso-chain": 1})
        self.assertEqual(t["efficiency_calls"], 6)
        row, = rep["by_day_model"]
        self.assertEqual((row["day"], row["source"], row["model"], row["tool_calls"], row["sessions_using"]),
                         ("2026-12-13", "codex", "gpt-6.3-astra", 1, 1))
        self.assert_clean(json.dumps(rep))

    def test_tool_name_only_meter_would_have_said_zero(self):
        """The old blind spot: the only top-level tool name here is `exec`."""
        self.write(self.codex, "rollout-a.jsonl", [codex_ctx(), codex_call(DAY2 % 2, "exec", NESTED_JS)])
        rep = self.adoption()
        self.assertEqual(rep["totals"]["by_channel"]["direct_mcp"], 0)
        self.assertGreater(rep["totals"]["by_family"]["codegraph"], 0)

    def test_session_that_only_mentions_tools_counts_zero(self):
        self.write(self.codex, "rollout-m.jsonl", [
            codex_ctx(),
            dump({"timestamp": DAY2 % 1, "type": "response_item", "payload": {
                "type": "message", "role": "user",
                "content": [{"type": "input_text", "text": "use tools.mcp__siso_codegraph__codegraph_find( and "
                                                            "siso-lease check and quiet-pass"}]}}),
            codex_output(DAY2 % 2, "await tools.mcp__siso_control__lease_check({}) // in an output"),
            codex_call(DAY2 % 3, "exec", MENTION_ONLY_JS),
            codex_call(DAY2 % 4, "apply_patch", "*** quiet-pass\n+siso-chain orient\n", kind="function_call"),
        ])
        self.write(self.claude, "s-m.jsonl", [
            claude_line(DAY2 % 5, [{"type": "text", "text": "I will call mcp__siso-codegraph__codegraph_find"}]),
            claude_line(DAY2 % 6, [tool_use("Bash", {"command": "grep -n 'siso-chain' AGENTS.md; echo quiet-pass"})]),
            claude_line(DAY2 % 7, [tool_use("Write", {"file_path": "/x", "content": "siso-chain orient\nquiet-pass x"})]),
            claude_line(DAY2 % 8, [tool_use("Read", {"file_path": "/repo/bin/quiet-pass"})]),
        ])
        rep = self.adoption()
        self.assertEqual(rep["totals"]["efficiency_calls"], 0, rep["totals"])
        self.assertEqual(sum(rep["totals"]["by_tool"].values()), 0)
        self.assertEqual(sum(rep["totals"]["by_channel"].values()), 0)
        self.assertEqual(rep["totals"]["tool_calls"], 5)  # the calls themselves are still counted as calls
        self.assertTrue(all(r["sessions_using"] == 0 for r in rep["by_day_model"]))

    def test_claude_direct_mcp_and_cli_per_day_and_model(self):
        self.write(self.claude, "s-1.jsonl", [
            claude_line(DAY1 % 1, [tool_use("mcp__siso-codegraph__codegraph_find", {"query": CANARY})]),
            claude_line(DAY2 % 1, [tool_use("mcp__siso-codegraph__codegraph_slice_batch", {"targets": [CANARY]}),
                                   tool_use("mcp__siso-control__lease_claim", {"repo": CANARY})]),
            claude_line(DAY2 % 2, [tool_use("Bash", {"command": f"FOO=1 siso-codegraph --no-refresh slice {CANARY}"}),
                                   tool_use("Bash", {"command": f"cd /r && quiet-pass -- make {CANARY} | tail"}),
                                   tool_use("Bash", {"command": f"siso-lease-plane --json check --repo {CANARY}"}),
                                   tool_use("Bash", {"command": f"timeout 30 tf work {CANARY}"})], model="claude-haiku-5-5"),
            claude_line(DAY2 % 3, [tool_use("mcp__token-factory__tf_ask", {"q": CANARY})]),
        ])
        rep = self.adoption()
        rows = {(r["day"], r["model"]): r for r in rep["by_day_model"]}
        d1 = rows[("2026-12-12", "claude-opus-5-5")]
        self.assertEqual((d1["by_tool"]["codegraph.find"], d1["by_channel"]["direct_mcp"], d1["tool_calls"]), (1, 1, 1))
        d2 = rows[("2026-12-13", "claude-opus-5-5")]
        self.assertEqual({k: v for k, v in d2["by_tool"].items() if v},
                         {"codegraph.slice_batch": 1, "siso-control.other": 1, "token-factory.other": 1})
        self.assertEqual(d2["efficiency_calls"], 2)  # lease_claim is not in the headline set
        h = rows[("2026-12-13", "claude-haiku-5-5")]
        self.assertEqual({k: v for k, v in h["by_tool"].items() if v},
                         {"codegraph.slice": 1, "quiet-pass": 1, "siso-control.lease_check": 1,
                          "token-factory.tf_work": 1})
        self.assertEqual(h["by_channel"]["cli"], 4)
        self.assertEqual(h["efficiency_per_100_calls"], 100.0)
        self.assert_clean(json.dumps(rep))
        self.assert_clean(G.render_adoption(rep))

    def test_codex_exec_command_function_call_and_window(self):
        self.write(self.codex, "rollout-b.jsonl", [
            codex_ctx("gpt-6.2-sol"),
            codex_call("2026-12-01T00:00:00.000Z", "exec_command", json.dumps({"cmd": "quiet-pass -- true"}),
                       kind="function_call"),
            codex_call(DAY2 % 1, "exec_command", json.dumps({"cmd": f"siso-codegraph find {CANARY}"}),
                       kind="function_call"),
            codex_call(DAY2 % 2, "mcp__siso_codegraph__codegraph_find", json.dumps({"query": CANARY}),
                       kind="function_call"),
        ])
        rep = self.adoption()
        self.assertEqual(rep["unknown"]["calls_before_window"], 1)
        row, = rep["by_day_model"]
        self.assertEqual((row["model"], row["by_tool"]["codegraph.find"], row["by_channel"]["cli"],
                          row["by_channel"]["direct_mcp"]), ("gpt-6.2-sol", 2, 1, 1))


class Denominators(Fixture):
    def setUp(self):
        super().setUp()
        # Which folders are products is this fleet's private data, so the tests bring their own list.
        products = mock.patch.multiple(G, PRODUCT_SEGMENTS=frozenset({"ACME_Workspace", "acme-web", "acmecrm", "globex-shop"}),
                                       PRODUCT_PREFIXES=("acme-", "globex-"))
        products.start()
        self.addCleanup(products.stop)

    def test_explicit_denominators_and_unmeasured_is_never_zero(self):
        cwd = {"cwd": f"/home/user/Projects/siso-omarchy/{CANARY}"}
        bash = lambda c: tool_use("Bash", {"command": c})  # noqa: E731
        self.write(self.claude, "s-1.jsonl", [
            dump({"type": "user", "timestamp": DAY2 % 0, **cwd, "message": {"content": CANARY}}),
            claude_line(DAY2 % 1, [bash(f"cd /x && quiet-pass -- npm test {CANARY}"), bash("pytest -q"),
                                   bash(f"rg {CANARY} src"), tool_use("Grep", {"pattern": CANARY}),
                                   tool_use("mcp__siso-codegraph__codegraph_find", {"query": CANARY}),
                                   bash(f"factory pr o/r#{CANARY}"), bash("gh pr checks 7")]),
        ])
        self.write(self.codex, "rollout-p.jsonl", [
            dump({"timestamp": DAY2 % 0, "type": "turn_context",
                  "payload": {"model": "gpt-6.3-astra", "cwd": f"/home/user/ACME_Workspace/acme-web/{CANARY}"}}),
            codex_call(DAY2 % 1, "exec_command", json.dumps({"cmd": "grep -rn x ."}), kind="function_call"),
            dump({"timestamp": DAY2 % 2, "type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 80, "output_tokens": 10, "total_tokens": 90}}}}),
        ])
        dn = self.adoption()["denominators"]
        self.assertEqual(dn["W1_wrapped_test_share"], {"numerator": 1, "denominator": 2, "share": 0.5})
        self.assertEqual(dn["W2_factory_pr_share"], {"numerator": 1, "denominator": 2, "share": 0.5})
        self.assertEqual(dn["W3_codegraph_search_share"], {"numerator": 1, "denominator": 4, "share": 0.25})
        ff = dn["FF3_meta_vs_product"]
        self.assertEqual(ff["sessions"], {"META": 1, "PRODUCT": 1, "UNMEASURED": 0})
        self.assertEqual(ff["tokens"], {"META": 11, "PRODUCT": 90, "UNMEASURED": "UNMEASURED"})
        self.assertEqual(ff["meta_token_share"]["share"], round(11 / 101, 4))
        self.assert_clean(json.dumps(dn))
        self.assertNotIn("acme-web", json.dumps(dn))

    def test_ff3_product_allowlist(self):
        meta = ("/home/user/SISO_Workspace/_data/advisors/world-graph", "/home/user/Projects/siso-agent-stack",
                "/home/user/Projects/siso-world-graph", "/home/user/Projects/siso-ui-bank",
                "/home/user/SISO_Workspace/_data/worktrees/siso-people-graph-data/main", "/home/user/Projects/siso-omarchy",
                "/home/user/Projects/siso-ecosystem", "/home/user/.t3/worktrees/t3code/x", "/home/user/SISO_Workspace",
                "/home/user/Projects/siso-token-factory", f"/{CANARY}")
        product = ("/home/user/ACME_Workspace/worktrees/acme-web/x", "/home/user/SISO_Workspace/_data/clients/any-client",
                   "/home/user/clones/acme-web-metal-proof", "/home/user/Projects/globex-os/app",
                   "/home/user/Projects/globex-shop", "C:\\Users\\user\\Projects\\acmecrm")
        for cwd in meta:
            self.assertEqual(G.cwd_class(cwd), "META", cwd)
        for cwd in product:
            self.assertEqual(G.cwd_class(cwd), "PRODUCT", cwd)
        self.assertIsNone(G.cwd_class(""))
        self.assertIsNone(G.cwd_class(None))

    def test_ff3_live_worktree_resolves_to_its_main_checkout(self):
        wt = os.path.join(self.tmp, ".t3", "worktrees", "speed-mutation", "fix-crm")
        os.makedirs(wt)
        with open(os.path.join(wt, ".git"), "w") as f:
            f.write("gitdir: /home/user/clones/acme-web-x/.git/worktrees/fix-crm\n")
        self.assertEqual(G.cwd_class(wt), "PRODUCT")
        self.assertEqual(G.cwd_class(os.path.join(self.tmp, ".t3", "worktrees", "speed-mutation", "gone")), "META")

    def test_ff3_gemini_never_reported_as_zero(self):
        ff = self.adoption()["denominators"]["FF3_meta_vs_product"]
        self.assertEqual(ff["gemini_source"], "UNMEASURED")
        self.assertEqual(ff["sources"]["gemini"], "UNMEASURED")
        self.assertIn("gemini UNMEASURED", G.render_adoption(self.adoption()))

    def test_empty_window_reports_unmeasured(self):
        dn = self.adoption()["denominators"]
        for k in ("W1_wrapped_test_share", "W2_factory_pr_share", "W3_codegraph_search_share"):
            self.assertEqual(dn[k]["share"], "UNMEASURED", k)
        self.assertEqual(dn["FF3_meta_vs_product"]["meta_token_share"]["share"], "UNMEASURED")
        self.assertIn("UNMEASURED", G.render_adoption(self.adoption()))

    def test_seat_hook_coverage_counts_only(self):
        seats = []
        for name, body in (("a", '{"hooks": {"PreToolUse": [{"command": "siso-diet-hook"}]}}'), ("b", "{}"), ("c", None)):
            d = os.path.join(self.tmp, name)
            os.makedirs(d)
            if body is not None:
                with open(os.path.join(d, "settings.json"), "w") as f:
                    f.write(body)
            seats.append(("claude:" + name, d))
        w4 = G.seat_hook_coverage(seats)
        self.assertEqual((w4["seats"], w4["with_settings_json"]["numerator"], w4["with_siso_hook"]["numerator"]),
                         (3, 2, 1))
        self.assertEqual(G.seat_hook_coverage([])["with_siso_hook"]["share"], "UNMEASURED")


class MeasureIntegration(Fixture):
    def test_measure_adds_adoption_and_keeps_existing_keys(self):
        self.write(self.codex, "rollout-a.jsonl", [codex_ctx(), codex_call(DAY2 % 2, "exec", NESTED_JS)])
        rep = G.measure([self.codex, self.claude], days=2, now=NOW, machine="testbox")
        for k in ("schema", "machine", "window_days", "privacy", "definitions", "coverage", "totals", "groups"):
            self.assertIn(k, rep)
        self.assertEqual(rep["schema"], "siso.session-measure/1")
        self.assertEqual(rep["adoption"]["schema"], "siso.adoption/1")
        self.assertEqual(rep["adoption"]["totals"]["by_channel"]["nested_exec"], 4)
        self.assertIn("adoption:", G.render_measure(rep))
        self.assert_clean(json.dumps(rep))

    def test_cli_from_unrelated_cwd_without_pythonpath(self):
        self.write(self.codex, "rollout-a.jsonl", [codex_ctx(), codex_call(DAY2 % 2, "exec", NESTED_JS)])
        link_dir = os.path.join(self.tmp, "linkbin")
        cwd = os.path.join(self.tmp, "elsewhere")
        os.makedirs(link_dir)
        os.makedirs(cwd)
        link = os.path.join(link_dir, "siso-session-guard")
        os.symlink(os.path.join(BIN, "siso-session-guard"), link)
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SISO_", "PYTHONPATH"))}
        r = subprocess.run([link, "adoption", "--days", "36500", "--sessions-dir", self.codex, "--json"], cwd=cwd,
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        rep = json.loads(r.stdout)
        self.assertEqual(rep["totals"]["by_channel"]["nested_exec"], 4)
        self.assert_clean(r.stdout)
        r = subprocess.run([link, "adoption", "--days", "36500", "--sessions-dir", self.codex], cwd=cwd,
                           capture_output=True, text=True, env=env, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nested_exec=4", r.stdout)
        r = subprocess.run([link, "adoption", "--days", "0"], cwd=cwd, capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
