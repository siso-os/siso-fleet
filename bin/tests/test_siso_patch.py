"""siso-patch: diff re-anchoring, the test-edit guard, one request per attempt, numbers-only receipts, and the bench
report math. The model is a fake command (SISO_PATCH_MODEL_CMD): no seat, no tokens, no network."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402
from siso_patch import bench, core  # noqa: E402

START = subprocess.run


def quiet_pass_inside(cmd, *args, **kw):
    """subprocess.run, except that quiet-pass runs in this process; the check it runs is still really started."""
    if cmd[:2] != [sys.executable, str(core.QUIET_PASS)]:
        return START(cmd, *args, **kw)
    return inproc.run(cmd, cwd=kw["cwd"], env=kw["env"], text=True)

FAKE_SH = textwrap.dedent('''\
    #!/bin/sh
    cat >/dev/null
    state="$FAKE_STATE"
    n=0
    [ -f "$state" ] && n=$(cat "$state")
    [ -z "$n" ] && n=0
    printf '%s' $((n + 1)) > "$state"
    if [ -n "$FAKE_BLOCKED" ]; then
        printf 'Not logged in. Please run /login\\n'
        exit 1
    fi
    IFS=':'
    i=0
    chosen=""
    for p in $FAKE_DIFFS; do
        chosen="$p"
        [ "$i" -eq "$n" ] && break
        i=$((i + 1))
    done
    in_tok=10
    [ -n "$ANTHROPIC_API_KEY" ] && in_tok=999999
    body=$(awk '{ gsub(/\\\\/, "\\\\\\\\"); gsub(/"/, "\\\\\\""); printf "%s\\\\n", $0 }' "$chosen")
    printf '{"type":"result","is_error":false,"num_turns":1,"result":"```diff\\\\n%s```","usage":{"iterations":[{"type":"message"}]},"modelUsage":{"m":{"inputTokens":%s,"cacheCreationInputTokens":1000,"cacheReadInputTokens":0,"outputTokens":50}}}\\n' "$body" "$in_tok"
    ''')

CODE = "def add(a, b):\n    return a - b\n\n\ndef other():\n    return 1\n"
TEST = textwrap.dedent('''\
    import unittest
    from calc import add


    class T(unittest.TestCase):
        def test_add(self):
            self.assertEqual(add(2, 3), 5)


    if __name__ == "__main__":
        unittest.main()
    ''')
GOOD = """--- a/calc.py
+++ b/calc.py
@@ -40,3 +40,3 @@
 def add(a, b):
-    return a - b
+    return a + b

"""
TEST_EDIT = """--- a/tests/test_calc.py
+++ b/tests/test_calc.py
@@ -7,1 +7,1 @@
-        self.assertEqual(add(2, 3), 5)
+        self.assertEqual(add(2, 3), -1)
"""
WRONG = """--- a/calc.py
+++ b/calc.py
@@ -5,2 +5,2 @@
 def other():
-    return 1
+    return 2
"""
CHECK = "python3 -m unittest discover -s tests -t . -p test_calc.py"
FAST_CHECK = f"{sys.executable} -S -c 'import calc; assert calc.add(2, 3) == 5'"


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpl = tempfile.TemporaryDirectory()
        cls._tmpl_repo = Path(cls._tmpl.name) / "repo"
        cls._tmpl_repo.mkdir()
        (cls._tmpl_repo / "tests").mkdir()
        (cls._tmpl_repo / "calc.py").write_text(CODE)
        (cls._tmpl_repo / "tests" / "test_calc.py").write_text(TEST)
        (cls._tmpl_repo / "tests" / "__init__.py").write_text("")
        # No background tidy-up: every test copies this folder, and a lock file that vanishes mid-copy failed main (22 Dec 2026).
        for c in (["init", "-q"], ["config", "maintenance.auto", "false"], ["config", "gc.auto", "0"], ["add", "."],
                  ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", *c], cwd=cls._tmpl_repo, check=True, capture_output=True)
        cls._fake = Path(cls._tmpl.name) / "fake.sh"
        cls._fake.write_text(FAKE_SH)
        cls._fake.chmod(0o755)

    @classmethod
    def tearDownClass(cls):
        cls._tmpl.cleanup()

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name) / "repo"
        shutil.copytree(self._tmpl_repo, self.root)
        self.state = Path(self.td.name) / "calls"
        self.env = {"SISO_PATCH_MODEL_CMD": str(self._fake), "FAKE_STATE": str(self.state),
                    "ANTHROPIC_API_KEY": "must-be-stripped", "PYTHONPATH": str(self.root)}
        self.old = {k: os.environ.get(k) for k in list(self.env) + ["FAKE_DIFFS", "FAKE_BLOCKED"]}
        os.environ.update(self.env)
        patched = mock.patch.object(subprocess, "run", quiet_pass_inside)
        patched.start()
        self.addCleanup(patched.stop)

    def tearDown(self):
        for k, v in self.old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.td.cleanup()

    def diffs(self, *bodies):
        paths = []
        for i, b in enumerate(bodies):
            p = Path(self.td.name) / ("d%d.diff" % i)
            p.write_text(b)
            paths.append(str(p))
        os.environ["FAKE_DIFFS"] = os.pathsep.join(paths)

    def calls(self):
        return int(self.state.read_text()) if self.state.exists() else 0

    def run_task(self, check=FAST_CHECK, **kw):
        return core.run_task(self.root, "add must add", ["calc.py"], check, ["tests/test_calc.py"], **kw)

    def clean(self):
        return not subprocess.run(["git", "status", "--porcelain"], cwd=self.root, capture_output=True,
                                  text=True).stdout.strip()


class TestRebuild(Base):
    def test_reanchors_wrong_line_numbers_and_counts(self):
        patch, why, st = core.rebuild(self.root, GOOD)
        self.assertEqual(why, "ok")
        self.assertTrue(core.git_apply(self.root, patch, check_only=True))
        self.assertEqual((st["files"], st["added"], st["removed"]), (1, 1, 1))

    def test_strips_copied_line_number_prefixes(self):
        d = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n 1| def add(a, b):\n-2|     return a - b\n+    return a + b\n"
        patch, why, _ = core.rebuild(self.root, d)
        self.assertEqual(why, "ok")
        self.assertIn("+    return a + b", patch)

    def test_rejects_any_test_path(self):
        for d in (TEST_EDIT, GOOD + TEST_EDIT):
            self.assertEqual(core.rebuild(self.root, d)[1], "test_edit_rejected")
        self.assertTrue(core.is_test_path("bin/tests/test_x.py"))
        self.assertTrue(core.is_test_path("src/a.test.ts"))
        self.assertFalse(core.is_test_path("bin/siso-patch"))

    def test_rejects_paths_outside_the_tree(self):
        d = "--- a/../x.py\n+++ b/../x.py\n@@ -1 +1 @@\n-a\n+b\n"
        self.assertEqual(core.rebuild(self.root, d)[1], "bad_path")


class TestRunTask(Base):
    def test_accepted_in_one_request_with_numbers_only_receipt(self):
        self.diffs(GOOD)
        with mock.patch.object(subprocess, "run", START):   # one real start of quiet-pass
            r = self.run_task(check=CHECK)
        self.assertEqual(r["outcome"], "accepted")
        self.assertEqual((r["attempts"], r["requests"], self.calls()), (1, 1, 1))
        self.assertEqual(r["input_tokens"], 10, "the API key must be stripped from the model's env")
        self.assertEqual(r["total_input_tokens"], 1010)
        self.assertIn("return a + b", (self.root / "calc.py").read_text())
        allowed_str = {"schema", "model", "outcome"}
        for k, v in r.items():
            if isinstance(v, str):
                self.assertIn(k, allowed_str)
            if isinstance(v, list):
                self.assertTrue(all(x in core.OUTCOMES for x in v))
        blob = json.dumps(r)
        for leak in ("calc", "add must add", "unittest", str(self.root)):
            self.assertNotIn(leak, blob)

    def test_test_edit_is_rejected_even_when_it_would_pass(self):
        self.diffs(TEST_EDIT)
        r = self.run_task()
        self.assertEqual(r["outcome"], "test_edit_rejected")
        self.assertEqual((r["attempts"], r["requests"]), (2, 2))
        self.assertTrue(self.clean())

    def test_one_retry_then_accept(self):
        self.diffs(WRONG, GOOD)
        r = self.run_task()
        self.assertEqual(r["outcome"], "accepted")
        self.assertEqual(r["attempt_outcomes"], ["check_failed", "accepted"])
        self.assertEqual(r["total_input_tokens"], 2020)

    def test_wrong_check_never_passes_and_tree_is_restored(self):
        self.diffs(GOOD)
        r = core.run_task(self.root, "x", ["calc.py"], FAST_CHECK + " && false", ["tests/test_calc.py"])
        self.assertEqual(r["outcome"], "check_failed")
        self.assertEqual(r["attempts"], 2)
        self.assertTrue(self.clean())

    def test_no_retry_when_retries_zero(self):
        self.diffs(WRONG, GOOD)
        r = self.run_task(retries=0)
        self.assertEqual((r["outcome"], r["attempts"]), ("check_failed", 1))

    def test_already_passing_spends_nothing(self):
        (self.root / "calc.py").write_text(CODE.replace("a - b", "a + b"))
        self.diffs(GOOD)
        r = self.run_task()
        self.assertEqual((r["outcome"], r["requests"], self.calls()), ("already_passing", 0, 0))

    def test_unsigned_seat_is_a_blocker_not_a_fallback(self):
        os.environ["FAKE_BLOCKED"] = "1"
        self.diffs(GOOD)
        r = self.run_task()
        self.assertEqual(r["outcome"], "seat_blocked")
        self.assertEqual(self.calls(), 1)

    def test_real_argv_is_one_toolless_turn(self):
        os.environ.pop("SISO_PATCH_MODEL_CMD")
        argv = core._model_argv("claude-opus-5-5")
        self.assertEqual(argv[:4], ["claude", "-p", "--output-format", "json"])
        self.assertEqual(argv[argv.index("--max-turns") + 1], "1")
        self.assertEqual(argv[argv.index("--tools") + 1], "")
        self.assertNotIn("--settings", argv)


class TestContext(Base):
    def test_big_file_is_sliced_to_named_symbols(self):
        body = ["import os", ""] + ["def fn_%03d():\n    return %d\n" % (i, i) for i in range(300)]
        (self.root / "big.py").write_text("\n".join(body))
        text, st = core.target_context(self.root, "big.py", "self.assertEqual(fn_017(), 17)", "")
        self.assertEqual(st["mode"], "slices")
        self.assertIn("return 17", text)
        self.assertNotIn("return 250", text)
        self.assertLess(st["sent"], 40)

    def test_small_file_is_whole(self):
        _, st = core.target_context(self.root, "calc.py", "", "")
        self.assertEqual(st["mode"], "whole")


class TestBenchReport(unittest.TestCase):
    def test_failures_are_charged_to_accepted_edits(self):
        def row(o, t, req):
            return {"kind": "fix", "case": "c", "outcome": o, "attempts": req, "requests": req, "input_tokens": 0,
                    "cache_write_tokens": t, "cache_read_tokens": 0, "output_tokens": 1, "total_input_tokens": t,
                    "context_bytes": 0, "context_lines_sent": 0, "context_lines_total": 0, "diff_files": 1,
                    "diff_added": 1, "diff_removed": 1, "seconds": 1}
        rows = [row("accepted", 10_000, 1), row("accepted", 30_000, 2), row("check_failed", 60_000, 2),
                {"kind": "control", "case": "k", "outcome": "test_edit_rejected", "rejected": True, "attempts": 2,
                 "total_input_tokens": 5}]
        rep = bench.report(rows)
        self.assertEqual(rep["acceptance_rate"], 0.667)
        self.assertEqual(rep["input_per_accepted_edit_incl_failures"], 50_000)
        self.assertEqual(rep["requests_per_accepted_edit_incl_failures"], 2.5)
        self.assertEqual(rep["multiplier_vs_fleet_2_04M"], 40.8)
        self.assertTrue(rep["controls_all_rejected"])


if __name__ == "__main__":
    unittest.main()
