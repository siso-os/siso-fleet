"""siso-spill: cap read-only output behind a content-addressed handle. Every test uses a temp SISO_SPILL_DIR."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import time
import unittest

import inproc

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(BIN, "siso-spill")


def clean_env(**extra):
    e = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SISO_SPILL_CAP", "SISO_SPILL_SHELL")}
    e.update(extra)
    return e


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = os.path.join(self.tmp.name, "spill")
        self.env = clean_env(SISO_SPILL_DIR=self.store, SISO_SPILL_SHELL="/bin/sh")
        self.cwd = tempfile.mkdtemp(dir=self.tmp.name)  # an unrelated cwd, never the checkout

    def tearDown(self):
        for root, dirs, _ in os.walk(self.tmp.name):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o700)
        os.chmod(self.tmp.name, 0o700)
        self.tmp.cleanup()

    def run_tool(self, *args, env=None, binary=False, exe=TOOL, real=False):
        cmd, kw = [exe, *args], dict(env=env or self.env, cwd=self.cwd)
        p = subprocess.run(cmd, capture_output=True, **kw) if real else inproc.run(cmd, **kw)
        if binary:
            return p.returncode, p.stdout, p.stderr
        return p.returncode, p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")

    def big(self, n=2000):
        return f"i=1; while [ $i -le {n} ]; do echo line-$i; i=$((i+1)); done"

    def handle(self, out):
        return out.split("[siso-spill ", 1)[1].split(" ", 1)[0]

    def blobs(self):
        return [f for f in os.listdir(self.store) if not f.startswith(".")] if os.path.isdir(self.store) else []


class Run(Base):
    def test_small_output_passes_through_and_stores_nothing(self):
        rc, out, _ = self.run_tool("run", "--sh", "echo hi; exit 3")
        self.assertEqual((rc, out), (3, "hi\n"))
        self.assertEqual(self.blobs(), [])

    def test_large_success_is_capped_with_handle(self):
        rc, out, _ = self.run_tool("run", "--cap", "1000", "--label", "cat", "--sh", self.big())
        self.assertEqual(rc, 0)
        self.assertLessEqual(len(out), 1000 + 260)
        self.assertTrue(out.startswith("line-1\n"))
        self.assertTrue(out.endswith("line-2000\n"))
        self.assertRegex(out, r"\[siso-spill [0-9a-f]{16} cat [\d,]+ B 2,000 lines; elided lines \d+-\d+; "
                              r"More: siso-spill show [0-9a-f]{16} --lines \d+:\d+ \| --grep PAT; "
                              r"exact bytes: siso-spill cat [0-9a-f]{16}\]")

    def test_argv_form_and_signal_exit_code(self):
        rc, out, _ = self.run_tool("run", "--", "/bin/sh", "-c", "echo ok; kill -TERM $$", real=True)
        self.assertEqual((rc, out), (128 + 15, "ok\n"))

    # Control: a failing command's error must stay fully visible.
    def test_failure_is_never_capped_and_stderr_is_verbatim(self):
        script = self.big(3000) + "; echo 'fatal: the real error' >&2; exit 7"
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", script)
        self.assertEqual(rc, 7)
        self.assertEqual(out.count("\n"), 3000)
        self.assertNotIn("[siso-spill", out)
        self.assertEqual(err, "fatal: the real error\n")
        self.assertEqual(self.blobs(), [])

    def test_stderr_on_success_is_verbatim_too(self):
        big_err = "w=1; while [ $w -le 500 ]; do echo warn-$w >&2; w=$((w+1)); done; "
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", big_err + self.big())
        self.assertEqual(rc, 0)
        self.assertIn("[siso-spill", out)
        self.assertEqual(err.count("\n"), 500)

    def test_bad_usage_exits_2(self):
        for args in (["run"], ["run", "--sh"], ["run", "--sh", "x", "--", "y"], ["run", "--bogus"], ["nope"]):
            self.assertEqual(self.run_tool(*args)[0], 2, args)

    def test_fail_open_prints_everything_when_store_unwritable(self):
        os.chmod(self.tmp.name, 0o500)  # the store directory cannot be created
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", self.big(300) + "; exit 1", real=True)
        self.assertEqual(rc, 1)
        self.assertEqual(out.count("\n"), 300)
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", self.big(300), real=True)
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("\n"), 300)
        self.assertIn("store unavailable", err)

    def test_over_store_budget_fails_open(self):
        env = dict(self.env, SISO_SPILL_MAX_MB="0")
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", self.big(), env=env)
        self.assertEqual((rc, out.count("\n")), (0, 2000))
        self.assertIn("store unavailable", err)

    def test_single_giant_line_shows_bytes_and_cat_hint(self):
        rc, out, _ = self.run_tool("run", "--cap", "1000", "--sh", "head -c 20000 /dev/zero | tr '\\0' x")
        self.assertEqual(rc, 0)
        self.assertLess(len(out), 1300)
        self.assertRegex(out, r"showing bytes 0-600; More: siso-spill cat [0-9a-f]{16} --bytes 600:4600")


class Handle(Base):
    # Control: a spill handle must return the exact bytes.
    def test_cat_returns_exact_bytes_including_binary_crlf_and_no_trailing_newline(self):
        script = ("printf 'a\\r\\nb\\000c\\377\\376'; " + self.big(1500) + "; printf 'tail-without-newline'")
        rc, raw, _ = self.run_tool("run", "--cap", "10000000", "--sh", script, binary=True)  # the uncapped truth
        self.assertEqual(rc, 0)
        rc, capped, _ = self.run_tool("run", "--cap", "1000", "--sh", script, binary=True)
        self.assertEqual(rc, 0)
        self.assertLess(len(capped), len(raw))
        h = self.handle(capped.decode("utf-8", "replace"))
        rc, got, _ = self.run_tool("cat", h, binary=True)
        self.assertEqual(rc, 0)
        self.assertEqual(got, raw)
        rc, part, _ = self.run_tool("cat", h[:8], "--bytes", "0:5", binary=True)
        self.assertEqual(part, raw[:5])

    def test_blob_is_content_addressed_private_and_atomic(self):
        _, a, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        _, b, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        self.assertEqual(self.handle(a), self.handle(b))
        self.assertEqual(len(self.blobs()), 1)
        self.assertEqual([f for f in os.listdir(self.store) if f.startswith(".tmp-")], [])
        path = os.path.join(self.store, self.blobs()[0])
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.store).st_mode), 0o700)

    def test_tampered_blob_is_refused(self):
        _, out, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        h = self.handle(out)
        with open(os.path.join(self.store, h), "ab") as f:
            f.write(b"tampered")
        rc, got, err = self.run_tool("cat", h)
        self.assertEqual((rc, got), (2, ""))
        self.assertIn("no longer matches", err)

    def test_show_lines_and_grep_are_bounded(self):
        _, out, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        h = self.handle(out)
        rc, s, _ = self.run_tool("show", h[:8], "--lines", "500:502")
        self.assertEqual((rc, s), (0, "500:line-500\n501:line-501\n502:line-502\n"))
        rc, g, _ = self.run_tool("show", h, "--grep", "line-1[0-9]{3}$", "--cap", "600")
        self.assertLessEqual(len(g), 600 + 200)
        self.assertIn("cap 600 reached", g)

    def test_handle_line_numbers_match_show(self):
        _, out, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        h = self.handle(out)
        first_elided = int(out.split("elided lines ", 1)[1].split("-", 1)[0])
        visible_head = out.split("[siso-spill", 1)[0].splitlines()
        self.assertEqual(visible_head[-1], f"line-{first_elided - 1}")
        _, s, _ = self.run_tool("show", h, "--lines", f"{first_elided}:{first_elided}")
        self.assertEqual(s, f"{first_elided}:line-{first_elided}\n")

    def test_unknown_bad_or_ambiguous_handle_fails_loudly(self):
        rc, _, err = self.run_tool("show", "deadbeef")
        self.assertEqual(rc, 2)
        self.assertIn("not found", err)
        rc, _, err = self.run_tool("cat", "../etc/passwd")
        self.assertEqual(rc, 2)
        self.assertIn("bad handle", err)

    def test_gc_removes_only_expired(self):
        _, out, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big())
        path = os.path.join(self.store, self.handle(out))
        _, out2, _ = self.run_tool("run", "--cap", "1000", "--sh", self.big(1500))
        old = time.time() - 100 * 3600
        os.utime(path, (old, old))
        rc, s, _ = self.run_tool("gc", "--max-age-h", "72")
        self.assertEqual((rc, s.strip()), (0, "siso-spill gc: removed 1"))
        self.assertEqual(self.blobs(), [self.handle(out2)])


class Meter(Base):
    def test_stats_count_refetch_and_hold_numbers_only(self):
        canary = "CANARY-SECRET-TEXT-42"
        self.run_tool("run", "--cap", "1000", "--label", "cat", "--sh", f"echo {canary}; " + self.big())
        _, out, _ = self.run_tool("run", "--cap", "1000", "--label", "rg", "--sh", self.big(1700))
        self.run_tool("run", "--label", "ls", "--sh", "echo small")
        self.run_tool("run", "--label", "Bad Label!", "--sh", "echo fail; exit 1")
        self.run_tool("show", self.handle(out), "--lines", "1:2")
        rc, js, _ = self.run_tool("stats", "--json")
        s = json.loads(js)
        self.assertEqual((s["runs"], s["spills"], s["failures_passed_through"]), (4, 2, 1))
        self.assertEqual((s["handles_spilled"], s["handles_refetched"], s["refetch_rate"]), (2, 1, 0.5))
        self.assertLess(s["bytes_after"], s["bytes_before"])
        with open(os.path.join(self.store, ".meter.jsonl")) as f:
            meter = f.read()
        self.assertNotIn(canary, meter)
        self.assertNotIn("line-", meter)
        self.assertNotIn("Bad Label", meter)
        self.assertIn('"label":"other"', meter)
        rc, human, _ = self.run_tool("stats")
        self.assertIn("re-fetch 1/2 handles = 0.5", human)
        self.assertIn("ESTIMATE", human)


class Measure(Base):
    CANARY = "CANARY-OUTPUT-TEXT-99"

    def write_claude(self, d):
        big = ("x" * 99 + "\n") * 100 + self.CANARY
        rows = [
            {"type": "assistant", "message": {"id": "m1", "content": [
                {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "cat notes.txt"}},
                {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "rm -rf build"}},
                {"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "rg -n foo src"}}]}},
            {"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": big},
                {"type": "tool_result", "tool_use_id": "t2", "content": big},
                {"type": "tool_result", "tool_use_id": "t3", "content": big, "is_error": True}]}},
            {"type": "assistant", "message": {"id": "m2", "content": []}},
            {"type": "assistant", "message": {"id": "m3", "content": []}},
        ]
        with open(os.path.join(d, "s.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")

    def write_codex(self, d):
        big = ("y" * 99 + "\n") * 100 + self.CANARY

        def item(cmd, rc):
            return {"type": "event_msg", "payload": {"type": "item_completed", "item": {
                "type": "CommandExecution", "command": ["/bin/zsh", "-lc", cmd], "exit_code": rc,
                "aggregated_output": big}}}
        tok = {"type": "event_msg", "payload": {"type": "token_count", "info": {"last_token_usage": {
            "input_tokens": 1000}}}}
        rows = [item("cd /r && git status", 0), item("sed -i 's/a/b/' f", 0), tok, tok, tok]
        with open(os.path.join(d, "r.jsonl"), "w") as f:
            f.write("\n".join(json.dumps(r) for r in rows) + "\n")

    def test_measure_uses_router_and_emits_numbers_only(self):
        cd, xd = os.path.join(self.tmp.name, "claude"), os.path.join(self.tmp.name, "codex")
        os.makedirs(cd)
        os.makedirs(xd)
        self.write_claude(cd)
        self.write_codex(xd)
        rc, js, _ = self.run_tool("measure", "--claude", cd, "--codex", xd, "--json")
        self.assertEqual(rc, 0)
        self.assertNotIn(self.CANARY, js)
        self.assertNotIn("notes.txt", js)
        self.assertNotIn("build", js)
        r = json.loads(js)
        c, x = r["claude"], r["codex"]
        # Claude: cat spilled; rm (mutating) untouched; failing rg kept in full.
        self.assertEqual((c["commands"], c["read_only_eligible"], c["spilled"], c["kept_full_because_failed"]),
                         (3, 2, 1, 1))
        self.assertLess(c["bytes_after"], c["bytes_before"])
        self.assertEqual(c["bytes_before"] - c["bytes_after"], c["by_label"]["cat"]["bytes_before"]
                         - c["by_label"]["cat"]["bytes_after"])
        self.assertEqual(sorted(c["by_label"]), ["cat", "rg"])
        # Codex: cd-prefixed git status spilled; sed -i never.
        self.assertEqual((x["commands"], x["read_only_eligible"], x["spilled"]), (2, 1, 1))
        self.assertEqual(sorted(x["by_label"]), ["git-status"])
        self.assertGreater(x["reread_tok_before"], x["reread_tok_after"])


class Portable(Base):
    def test_runs_from_unrelated_cwd_without_pythonpath_via_symlink(self):
        link = os.path.join(self.cwd, "siso-spill")
        os.symlink(TOOL, link)
        env = clean_env(SISO_SPILL_DIR=self.store, PATH="/usr/bin:/bin")
        rc, out, err = self.run_tool("run", "--cap", "1000", "--sh", self.big(), env=env, exe=link, real=True)
        self.assertEqual(rc, 0, err)
        self.assertIn("[siso-spill", out)
        rc, out, _ = self.run_tool("--help", env=env, exe=link, real=True)
        self.assertEqual(rc, 0)
        self.assertIn("siso-spill run", out)

    def test_runtime_sync_sees_checkout_import_and_lists_tool(self):
        import re
        with open(TOOL) as f:
            self.assertRegex(f.read()[:8192], re.compile(r"sys\.path\.insert\([^\n]*['\"]tools['\"]"))
        # runtime-sync derives its managed set from bin/ (#174): a tools-backed bin/siso-* needs no list entry.
        loader = importlib.machinery.SourceFileLoader("runtime_sync", os.path.join(BIN, "siso-runtime-sync"))
        rs = importlib.util.module_from_spec(importlib.util.spec_from_loader("runtime_sync", loader))
        loader.exec_module(rs)
        self.assertIn("siso-spill", rs.managed_tools(Path(BIN).parent))


if __name__ == "__main__":
    unittest.main()
