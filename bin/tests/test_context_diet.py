"""siso-diet-hook: conservative Bash rewrites through quiet-pass, fail-open pass-through, non-blocking Read hints."""
import json, os, subprocess, sys, tempfile, unittest
from unittest import mock

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(BIN, "siso-diet-hook")
sys.path.insert(0, os.path.join(BIN, "..", "tools"))
from context_diet import router  # noqa: E402

FAKE_KEY = "sk-" + "live-should-not-appear"   # in two parts, so a secret scanner has nothing to find here
ENV = {"PATH": "/nonexistent"}  # forces the sibling bin/quiet-pass, so tests do not depend on the machine's PATH


def bash(cmd, env=ENV, **extra):
    return router.decide({"tool_name": "Bash", "tool_input": {"command": cmd, **extra}}, env=env, here=BIN)


def read(path, **extra):
    return router.decide({"tool_name": "Read", "tool_input": {"file_path": path, **extra}}, env=ENV, here=BIN)


def run_hook(payload, cwd=None, exe=HOOK, env=None):
    e = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SISO_DIET_RAW")}
    e.update(env or {})
    r = subprocess.run([exe], input=json.dumps(payload), capture_output=True, text=True, cwd=cwd, env=e)
    return r.returncode, json.loads(r.stdout or "null")


class RepositoryCreation(unittest.TestCase):
    def assertDenied(self, cmd, env=ENV):
        out = bash(cmd, env)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PreToolUse")
        self.assertEqual(out["permissionDecision"], "deny")
        for needle in ("steps/repo-map/repo-homes.tsv", "R1", "R2", "R3", "R4", "R5"):
            self.assertIn(needle, out["permissionDecisionReason"])

    def test_creation(self):
        for cmd in ("gh repo create sisodias/new-thing", "gh repo create", "gh repo create other/siso",
                    "cd project && /usr/bin/gh repo create new-thing --private",
                    "gh repo create sisodias/siso; gh repo create sisodias/new-thing",
                    "echo ok\ngh repo create new-thing", "gh api /user/repos -X POST",
                    "gh api --method POST orgs/example/repos -f name=new",
                    "gh api -XPOST /orgs/example/repos", "gh api /user/repos --input -",
                    "gh repo create -d sisodias/siso unknown", "gh api /orgs/sisodias/repos --input - -f name=siso",
                    "gh api /orgs/example/repos -F name=siso", "gh api --method=POST /user/repos"):
            with self.subTest(cmd=cmd):
                self.assertDenied(cmd)

    def test_unrelated_and_registered(self):
        if not os.path.isdir(os.path.join(BIN, "..", "factory")):   # a public copy has no repo list, so the test brings one
            homes = tempfile.NamedTemporaryFile("w", suffix=".tsv")
            self.addCleanup(homes.close)
            homes.write("org\trepo\nsisodias\tsiso\n")
            homes.flush()
            patch = mock.patch.object(router, "REPO_HOMES", homes.name)
            patch.start()
            self.addCleanup(patch.stop)
        for cmd in ("gh repo list", "gh repo view sisodias/new-thing", "printf 'gh repo create new'",
                    "gh api /user/repos", "gh api -X GET /orgs/example/repos -f type=all",
                    "gh api /repos/example/demo/issues -X POST", "gh repo create Sisodias/siso --private",
                    "gh repo create --private sisodias/siso", "gh api /orgs/sisodias/repos -X POST -f name=siso"):
            self.assertEqual(bash(cmd), {}, cmd)

    def test_reason_is_required_and_scoped(self):
        cmd = "gh repo create sisodias/new-thing"
        for env in ({"SISO_DIET_RAW": "1"}, {"SISO_ALLOW_REPO_CREATE": "1"},
                    {"SISO_REPO_CREATE_REASON": "R1"},
                    {"SISO_ALLOW_REPO_CREATE": "1", "SISO_REPO_CREATE_REASON": "R6"}):
            self.assertDenied(cmd, env)
        prefix = "SISO_ALLOW_REPO_CREATE=1 SISO_REPO_CREATE_REASON='R2 public export' "
        self.assertEqual(bash(prefix + cmd), {})
        self.assertDenied(prefix + "true && " + cmd)
        for code in range(1, 6):
            self.assertEqual(bash(cmd, {"SISO_ALLOW_REPO_CREATE": "1", "SISO_REPO_CREATE_REASON": f"R{code}"}), {})

    def test_bad_payload_and_real_hook(self):
        for cmd in (None, [], "gh repo create 'unterminated"):
            self.assertEqual(bash(cmd), {})
        code, result = run_hook({"tool_name": "Bash", "tool_input": {"command": "gh repo create unknown"}})
        self.assertEqual(code, 0)
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")


class AdoptionHints(unittest.TestCase):
    def assertHint(self, out, message):
        self.assertEqual(out, {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": message}})

    def test_grep_symbol(self):
        def grep(pattern, env=ENV, **extra):
            return router.decide({"tool_name": "Grep", "tool_input": {"pattern": pattern, **extra}}, env=env)

        self.assertHint(grep("loadUser"), "siso-diet: symbol lookup for 'loadUser' — prefer siso-codegraph find "
                        "loadUser (or codegraph_find / codegraph_slice) to get exact definitions/callers with far fewer tokens.")
        for pattern in ("foo", "foo.*", "^loadUser", "loadUser()", "two words", "TODO", "Error", "https", "a"*62):
            self.assertEqual(grep(pattern), {}, pattern)
        self.assertEqual(grep("loadUser", path="config/.env.local"), {})
        self.assertEqual(grep("loadUser", env={"SISO_DIET_RAW": "1"}), {})

    def test_pr_view(self):
        for cmd in ("gh pr view 123", "cd /tmp && gh pr view 123 --json state"):
            self.assertHint(bash(cmd), "siso-diet: prefer `factory pr <owner/repo#N>` over `gh pr view` "
                            "for compact PR status + CI summary.")
        for verb in ("merge", "create", "comment", "edit"):
            self.assertEqual(bash("gh pr " + verb), {})
        self.assertEqual(bash("gh pr view 123", env={"SISO_DIET_RAW": "1"}), {})
        self.assertEqual(bash("SISO_DIET_RAW=1 gh pr view 123"), {})

    def test_local_dev_curl_hint(self):
        msg = ("siso-diet: probing a local/DEV surface — prefer `siso-ui api-get <path> --url <origin>` or "
               "`siso-ui smoke --url <url>` (compact output, LIVE-fenced) over raw curl.")
        for cmd in ("curl http://127.0.0.1:8787/health", "curl -s http://localhost:3000/v2/board",
                    "curl -s https://dev.example.com/health | jq .", "wget -qO- http://[::1]:8080/"):
            self.assertHint(bash(cmd), msg)
        for silent in ("curl https://api.github.com/zen", "curl https://app.example.com/health",
                       "curl -X POST -d '{}' http://127.0.0.1:8787/api", "curl -o /tmp/a http://127.0.0.1:8787/",
                       "SISO_DIET_RAW=1 curl http://127.0.0.1:8787/health"):
            self.assertEqual(bash(silent), {}, silent)
        self.assertEqual(bash("curl http://127.0.0.1:8787/health", env={"SISO_DIET_RAW": "1"}), {})

    def test_local_dev_openapi_curl_hint(self):
        msg = ("siso-diet: probing a local/DEV OpenAPI spec — prefer "
               "`siso-api-fuzz fuzz-single <spec> <origin> --stateful` (or `siso-ui api-get`) "
               "for $0 contract & 5xx fuzzing over raw curl.")
        for cmd in ("curl http://127.0.0.1:8787/openapi.json",
                    "curl -s http://localhost:3000/swagger.json | jq .",
                    "wget -qO- https://dev.example.com/api-docs/"):
            self.assertHint(bash(cmd), msg)
        self.assertEqual(bash("curl https://api.example.com/openapi.json"), {})
        self.assertEqual(bash("curl -o /tmp/spec.json http://127.0.0.1:8787/openapi.json"), {})
        self.assertEqual(bash("SISO_DIET_RAW=1 curl http://127.0.0.1:8787/openapi.json"), {})

    def test_sleep_polling_hint(self):
        msg = ("siso-diet: shell sleep polling burns wall time and risks 5m prompt-cache TTL expiry (siso how 67) — "
               "prefer reactive wakeup (t3_background_wait / schedule) or event-driven wait commands.")
        for cmd in ("sleep 30", "sleep 2m", "while true; do sleep 5; done", "for i in 1 2 3; do sleep 10; done"):
            self.assertHint(bash(cmd), msg)
        for silent in ("sleep 1", "sleep 14", "SISO_DIET_RAW=1 sleep 30"):
            self.assertEqual(bash(silent), {}, silent)
        self.assertEqual(bash("sleep 30", env={"SISO_DIET_RAW": "1"}), {})

    def test_recursive_grep_hint(self):
        msg = ("siso-diet: recursive grep scans ignored/large trees slowly — prefer `rg` (respects .gitignore, ~10x faster) "
               "or `siso-codegraph find <symbol>`.")
        out = bash("grep -rn TODO src", env={**ENV, "SISO_DIET_SPILL": "0"})
        self.assertHint(out, msg)
        out_spilled = bash("grep -rn TODO src")
        self.assertEqual(out_spilled["hookSpecificOutput"]["additionalContext"], msg)
        self.assertIn("siso-spill", out_spilled["hookSpecificOutput"]["updatedInput"]["command"])
        self.assertNotIn("additionalContext", bash("grep -n TODO file.txt")["hookSpecificOutput"])
        self.assertEqual(bash("SISO_DIET_RAW=1 grep -rn TODO src"), {})

    def test_adhoc_browser_script_hint(self):
        msg = ("siso-diet: ad-hoc browser script — prefer `siso-ui snapshot --driver agent-browser --url <url>` "
               "(compact @e refs), `siso-ui smoke --url <url>` ($0 DOM/overflow/a11y check), or "
               "`siso-ui-fuzz bombadil <url>`.")
        for cmd in ("node -e \"import('playwright').then(p => p.chromium.launch())\"",
                    "python3 -c 'from playwright.sync_api import sync_playwright'",
                    "tsx -e \"import puppeteer from 'puppeteer'\""):
            self.assertHint(bash(cmd), msg)
        self.assertIn("quiet-pass", json.dumps(bash("playwright test")))
        self.assertIn("quiet-pass", json.dumps(bash("npx playwright test")))
        self.assertEqual(bash("node -e 'console.log(1)'"), {})
        self.assertEqual(bash("node -e \"import('playwright')\"", env={"SISO_DIET_RAW": "1"}), {})


class BashRewrite(unittest.TestCase):
    def assertRewritten(self, cmd):
        out = bash(cmd)
        hs = out.get("hookSpecificOutput", {})
        self.assertEqual(hs.get("hookEventName"), "PreToolUse", cmd)
        self.assertEqual(hs.get("permissionDecision"), "allow")
        new = hs["updatedInput"]["command"]
        self.assertTrue(new.endswith(" -- " + cmd), new)
        self.assertIn("quiet-pass", new.split(" -- ")[0])
        return hs

    def assertUntouched(self, cmd, env=ENV):
        self.assertEqual(bash(cmd, env=env), {}, cmd)

    def test_rewrites_clean_verbose_checks(self):
        for cmd in ("pytest", "pytest -q tests/test_x.py -k foo", "python3 -m unittest discover -s bin/tests",
                    "python -m pytest -x", "node --test tests/", "npm test", "npm run verify", "npm run check",
                    "npm run test:unit", "pnpm run lint", "cargo test", "cargo test --workspace", "go test ./...",
                    "tsc --noEmit", "npx tsc -p .", "oxlint src"):
            self.assertRewritten(cmd)

    def test_rewrite_keeps_other_tool_input_fields(self):
        hs = bash("cargo test", description="run tests", timeout=60000)["hookSpecificOutput"]
        self.assertEqual(hs["updatedInput"]["description"], "run tests")
        self.assertEqual(hs["updatedInput"]["timeout"], 60000)

    def test_already_wrapped_is_untouched(self):
        for cmd in ("quiet-pass -- pytest", "siso-run pytest", "/usr/local/bin/quiet-pass -- npm test",
                    "time pytest", "env FOO=1 pytest", "FOO=1 pytest"):
            self.assertUntouched(cmd)

    def test_raw_bypass_env_and_inline(self):
        self.assertUntouched("pytest", env={**ENV, "SISO_DIET_RAW": "1"})
        self.assertUntouched("SISO_DIET_RAW=1 pytest")
        self.assertUntouched("pytest -q  # SISO_DIET_RAW=1")

    def test_pipes_and_redirects_are_untouched(self):
        for cmd in ("pytest | tail -20", "pytest > out.txt", "pytest 2>&1 | cat", "pytest < input", "npm test |& cat"):
            self.assertUntouched(cmd)

    def test_heredocs_and_subshells_are_untouched(self):
        for cmd in ("python3 -m unittest <<EOF\nx\nEOF", "pytest $(git diff --name-only)", "pytest `ls tests`",
                    "(pytest)", "pytest ${TESTS}", "pytest \\\n -q"):
            self.assertUntouched(cmd)

    def test_chains_and_background_are_untouched(self):
        for cmd in ("cd x && pytest; rm -rf y", "pytest || true", "pytest; echo done", "pytest &", "npm ci && npm test",
                    "cd $(rm -rf x) && npm test", "cd x && npm test | sh", "cd x && npm test > /etc/y",
                    "cd x && `rm y`", "LD_PRELOAD=/x.so npm test", "PATH=/evil npm test", "NODE_OPTIONS=-r npm test",
                    "TZ=$(rm x) npm test", "(cd x && npm test) && rm y", "(cd x) && (npm test)"):
            self.assertUntouched(cmd)

    def test_cd_env_and_stderr_merge_are_peeled_not_dropped(self):
        for cmd, want in (("cd /tmp && npm test", "cd /tmp && {} -- npm test"),
                          ("(cd /tmp && npm test)", "(cd /tmp && {} -- npm test)"),
                          ("TZ=UTC NODE_ENV=test npm test 2>&1", "TZ=UTC NODE_ENV=test {} -- npm test"),
                          ("cd /x && CI=true PYTHONDONTWRITEBYTECODE=1 pytest -q", "cd /x && CI=true "
                           "PYTHONDONTWRITEBYTECODE=1 {} -- pytest -q")):
            new = bash(cmd)["hookSpecificOutput"]["updatedInput"]["command"]
            self.assertEqual(new, want.format(os.path.join(BIN, "quiet-pass")), cmd)
        new = bash("cd /tmp && rg foo")["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertTrue(new.startswith("cd /tmp && ") and new.endswith(" run --label rg --sh 'rg foo'"), new)

    def test_mutating_and_unknown_commands_are_untouched(self):
        for cmd in ("rm -rf build", "git commit -m 'npm test'", "git push origin main", "npm install",
                    "npm run deploy", "cargo publish", "go run .", "make test", "python3 script.py", "node app.js",
                    "  ", ""):
            self.assertUntouched(cmd)
        # Read-only commands such as `ls -la` or `echo pytest` are Rule C's (siso-spill), never quiet-pass's.
        for cmd in ("ls -la", "echo pytest"):
            self.assertNotIn("quiet-pass", json.dumps(bash(cmd)))

    def test_interactive_and_watch_runs_are_untouched(self):
        for cmd in ("pytest --pdb", "tsc --watch", "tsc -w", "vitest", "jest --watchAll", "npm run dev"):
            self.assertUntouched(cmd)

    def test_unbalanced_quotes_fail_open(self):
        self.assertUntouched("pytest -k 'oops")

    def test_no_quiet_pass_anywhere_means_no_rewrite(self):
        out = router.decide({"tool_name": "Bash", "tool_input": {"command": "pytest"}}, env=ENV,
                            here=tempfile.mkdtemp())
        self.assertEqual(out, {})

    def test_garbage_payloads_fail_open(self):
        for p in (None, [], {}, {"tool_name": "Bash"}, {"tool_name": "Bash", "tool_input": {"command": 3}},
                  {"tool_name": "Write", "tool_input": {"file_path": "/x"}}):
            self.assertEqual(router.decide(p, env=ENV, here=BIN), {})


SPILL_ENV = {"PATH": "/nonexistent"}  # forces the sibling bin/siso-spill


def spill_cmd(cmd, env=SPILL_ENV, **extra):
    out = bash(cmd, env=env, **extra)
    return out.get("hookSpecificOutput", {}).get("updatedInput", {}).get("command")


class SpillRewrite(unittest.TestCase):
    READ_ONLY = {
        "cat a.py": "cat", "sed -n '1,200p' x.py": "sed", "sed -n 10,20p x": "sed", "sed 100q f": "sed",
        "rg -n 'foo(bar)|baz' src": "rg", "rg -n \"a > b\" f": "rg", "grep -rn TODO .": "grep",
        "git status --short": "git-status", "git -C /r log --oneline -20": "git-log", "git show HEAD~1": "git-show",
        "git diff HEAD~1 2>&1": "git-diff", "git --no-pager blame f": "git-blame", "ls -la": "ls",
        "find . -name '*.py'": "find", "tail -n 50 log": "tail", "jq . x.json": "jq", "nl -ba f | sed -n '10,20p'": "nl",
        "echo '--- a'; cat a; echo '--- b'; cat b": "cat", "cat a || true": "cat", "wc -l a b": "wc",
        "tree -L 2": "tree", "rg -n x 2>/dev/null | head -50": "rg", "head -c 100 f": "head", "diff a b": "diff",
        "cat a\n# a comment\n\nrg -n x src\n": "cat", "echo 'two\nlines'; cat x": "cat", "cat a # ; rm b": "cat",
        "date +%F; git log -3": "git-log", "command -v rg && rg --version": "rg", "cat 'a#b'": "cat",
    }
    # Known-bad control: a command that writes or mutates must never be spilled or rewritten.
    MUTATING = (
        "sed -i 's/a/b/' f", "sed -i.bak -n 1p f", "sed -n 's/a/b/w out' f", "sed -n -f script.sed f", "sed -ni 1p f",
        "sed 's/a/b/' f", "sed -n '1p;w out' f", "find . -delete", "find . -name x -exec rm {} ;",
        "find . -execdir rm {} +", "find . -fprint out", "find . -ok rm {} ;", "tail -f log", "tail -F log",
        "tail -nf 5 log", "tail --follow=name log", "git -c core.pager=sh log", "git diff --output=x",
        "git log --output=x", "git grep -Oless x", "git grep --open-files-in-pager=vi x", "git commit -m x",
        "git push", "git stash", "git checkout x", "git branch -D x", "git reset --hard", "git apply p",
        "git --git-dir=/x status", "cat a > b", "cat a >> b", "cat a 1>&2", "cat a 2>b", "cat a &> b",
        "cat a |& head", "cat a &", "cat <<EOF\nx\nEOF", "cat < a", "echo $(rm x)", "cat `ls`", "cat ${HOME}/a",
        "(cat a)", "cat a | sh", "cat a | bash", "cat a | tee b", "cat a | xargs rm", "rm -rf x", "cd x && rm y",
        "cd x && cd y && cat z", "tree -o out .", "tree -oout .", "rg --pre ./x foo",
        "rg --pre=./x foo", "sort -o f f", "uniq a b", "awk '{print > \"f\"}' a", "cp a b", "mv a b",
        "touch a", "mkdir d", "ln -s a b", "chmod +x a", "curl -o x u", "python3 -c 'print(1)'",
        "/bin/cat a", "FOO=1 cat a", "env cat a", "sudo cat a", "xargs cat", "quiet-pass -- cat a",
        "siso-spill run --sh 'cat a'", "cat a\nrm b", "cat a; rm b", "cat a && git push", "ls || rm x",
        "cat a | git apply", "git status; git add .", "jq . a > b",
        "cat a\nrm b", "cat a \\\nrm b", "cat a\ngit push", "date 0101", "date -s now", "date --set=x",
        "command rm x", "echo x#y; rm z", "cat a;;", "cd x\nrm y", "cat 'unterminated",
    )

    def test_rewrites_read_only_commands_and_keeps_them_verbatim(self):
        import shlex
        for cmd, label in self.READ_ONLY.items():
            new = spill_cmd(cmd)
            self.assertIsNotNone(new, cmd)
            argv = shlex.split(new)
            self.assertEqual(argv[0], os.path.join(BIN, "siso-spill"), cmd)
            self.assertEqual(argv[1:5], ["run", "--label", label, "--sh"], cmd)
            self.assertEqual(argv[5:], [cmd.strip()], cmd)  # the command itself is passed through verbatim

    def test_never_rewrites_a_mutating_or_unknown_command(self):
        for cmd in self.MUTATING:
            self.assertEqual(bash(cmd, env=SPILL_ENV), {}, cmd)

    def test_leading_cd_stays_outside_the_wrapper(self):
        import shlex
        new = spill_cmd("cd ~/p && rg -n x | head")
        self.assertTrue(new.startswith("cd ~/p && "), new)
        self.assertEqual(shlex.split(new[len("cd ~/p && "):])[5:], ["rg -n x | head"])
        self.assertTrue(spill_cmd("cd $HOME/p && git status").startswith("cd $HOME/p && "))
        self.assertTrue(spill_cmd("cd '/a b/c' && cat x").startswith("cd '/a b/c' && "))
        self.assertTrue(spill_cmd("cd /x; sed -n '1,5p' a").startswith("cd /x; "))
        self.assertTrue(spill_cmd("cd /x\ncat a\ncat b").startswith("cd /x\n"))
        self.assertIsNone(spill_cmd("cd \"$(pwd)\" && cat x"))

    def test_rule_a_wins_and_bypasses_hold(self):
        self.assertIn("quiet-pass", spill_cmd("pytest -q"))
        self.assertIsNone(spill_cmd("cat a", env={**SPILL_ENV, "SISO_DIET_RAW": "1"}))
        self.assertIsNone(spill_cmd("cat a", env={**SPILL_ENV, "SISO_DIET_SPILL": "0"}))
        self.assertIsNone(spill_cmd("SISO_DIET_RAW=1 cat a"))
        self.assertIsNone(spill_cmd("cat a", run_in_background=True))
        with tempfile.TemporaryDirectory() as empty:  # no siso-spill anywhere: untouched
            self.assertEqual(router.decide({"tool_name": "Bash", "tool_input": {"command": "cat a"}}, env=SPILL_ENV,
                                           here=empty), {})

    def test_rewrite_keeps_other_fields_and_allows(self):
        hs = bash("cat a", env=SPILL_ENV, description="read", timeout=5000)["hookSpecificOutput"]
        self.assertEqual(hs["permissionDecision"], "allow")
        self.assertEqual((hs["updatedInput"]["description"], hs["updatedInput"]["timeout"]), ("read", 5000))


class SpillEndToEnd(unittest.TestCase):
    """Run the original and the rewritten command in the same shell and compare what the agent gets."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.store = os.path.join(self.d, ".spill")
        with open(os.path.join(self.d, "big.txt"), "w") as f:
            f.write("".join(f"row {i} " + "x" * 40 + "\n" for i in range(3000)))
        with open(os.path.join(self.d, "small.txt"), "w") as f:
            f.write("tiny\n")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.d, ignore_errors=True)

    def sh(self, cmd):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env.update(SISO_SPILL_DIR=self.store, SISO_SPILL_SHELL="/bin/sh")
        r = subprocess.run(["/bin/sh", "-c", cmd], cwd=self.d, capture_output=True, env=env)
        return r.returncode, r.stdout, r.stderr

    def both(self, cmd):
        return self.sh(cmd), self.sh(spill_cmd(cmd))

    def test_small_and_failing_outputs_are_identical_to_raw(self):
        for cmd in ("cat small.txt", "cat missing.txt", "cat big.txt missing.txt", "grep -c nomatch small.txt",
                    "ls missing-dir", "sed -n '1,5p' big.txt", "git status --short"):
            raw, wrapped = self.both(cmd)
            self.assertEqual(raw, wrapped, cmd)  # exit code, stdout and stderr byte-for-byte

    def test_big_success_is_capped_and_the_handle_returns_the_exact_bytes(self):
        raw, wrapped = self.both("cat big.txt")
        self.assertEqual((raw[0], wrapped[0]), (0, 0))
        self.assertLess(len(wrapped[1]), 4400)
        self.assertGreater(len(raw[1]), 100000)
        text = wrapped[1].decode()
        h = text.split("[siso-spill ", 1)[1].split(" ", 1)[0]
        rc, exact, _ = self.sh(f"{os.path.join(BIN, 'siso-spill')} cat {h}")
        self.assertEqual((rc, exact), (0, raw[1]))


class ReadAdvisor(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def make(self, name, n, body="x = 1\n"):
        p = os.path.join(self.tmp, name)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("def first_fn():\n    pass\nclass Thing:\n    pass\n")
            f.write("export async function loadAll() {}\n")
            f.write(body * (n - 5))
        return p

    def test_fires_on_big_ts_and_py_without_slice(self):
        for name in ("big.ts", "big.py"):
            out = read(self.make(name, 500))
            hs = out["hookSpecificOutput"]
            self.assertEqual(hs["hookEventName"], "PreToolUse")
            self.assertNotIn("permissionDecision", hs)  # never blocks the Read
            ctx = hs["additionalContext"]
            self.assertIn("500 lines", ctx)
            self.assertIn("offset+limit", ctx)
            self.assertIn("codegraph_slice", ctx)
            self.assertIn("L1: def first_fn", ctx)
            self.assertIn("L3: class Thing", ctx)
            self.assertIn("export async function loadAll", ctx)

    def test_hint_never_quotes_file_body(self):
        ctx = read(self.make("leak.py", 500, body=f"API_KEY = '{FAKE_KEY}'\n"))
        self.assertNotIn("sk-live", json.dumps(ctx))

    def test_fires_on_big_diff_patch_txt_and_log_without_slice(self):
        for name in ("big.diff", "big.patch", "out.txt", "run.log"):
            out = read(self.make(name, 600, body="+ some changed line of reasonable width here\n"))
            hs = out["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", hs)  # never blocks the Read
            self.assertIn("offset+limit", hs["additionalContext"])
            self.assertIn(name, hs["additionalContext"])
        self.assertIn("diffstat", read(self.make("x.diff", 600, body="+ line of some width, long enough here\n"))
                      ["hookSpecificOutput"]["additionalContext"])

    def test_text_hint_never_quotes_body_and_stays_silent_when_bounded_or_small(self):
        big = self.make("leak.txt", 900, body=f"API_KEY = '{FAKE_KEY}' padding padding\n")
        self.assertNotIn("sk-live", json.dumps(read(big)))
        for kw in ({"offset": 1}, {"limit": 100}, {"offset": 10, "limit": 50}):
            self.assertEqual(read(big, **kw), {})
        self.assertEqual(read(self.make("small.diff", 40)), {})  # a few hundred bytes
        self.assertEqual(read(self.make("mid.txt", 300, body="short line\n")), {})  # ~3 KB, under the gate
        for name in ("secrets/big.txt", "token-dump.log", ".env.txt"):
            self.assertEqual(read(self.make(name, 900, body="x" * 60 + "\n")), {}, name)

    def test_silent_when_sliced(self):
        p = self.make("big.ts", 500)
        self.assertEqual(read(p, offset=1), {})
        self.assertEqual(read(p, limit=100), {})
        self.assertEqual(read(p, offset=10, limit=50), {})

    def test_silent_when_small(self):
        self.assertEqual(read(self.make("small.py", 120)), {})

    def test_fires_on_wide_file_under_300_lines(self):
        out = read(self.make("wide.js", 100, body="x" * 400 + "\n"))
        self.assertIn("additionalContext", out["hookSpecificOutput"])

    def test_silent_on_secrets_and_env_files(self):
        for name in (".env", ".env.local", "config/.env.production.ts", ".credentials/seat.py", "secrets/api.py",
                     "src/credentials.ts", "keys/server.pem"):
            self.assertEqual(read(self.make(name, 600)), {}, name)

    def test_silent_on_non_code_missing_and_dirs(self):
        self.assertEqual(read(self.make("notes.md", 600)), {})
        self.assertEqual(read(self.make("data.json", 600)), {})
        self.assertEqual(read(os.path.join(self.tmp, "nope.py")), {})
        os.makedirs(os.path.join(self.tmp, "pkg.py"))
        self.assertEqual(read(os.path.join(self.tmp, "pkg.py")), {})


class HookProcess(unittest.TestCase):
    def test_stdin_stdout_protocol_and_exit_zero(self):
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})
        self.assertEqual(rc, 0)
        self.assertIn("quiet-pass", out["hookSpecificOutput"]["updatedInput"]["command"])
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "pytest | head"}})
        self.assertEqual((rc, out), (0, {}))

    def test_env_bypass_through_process(self):
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "pytest"}}, env={"SISO_DIET_RAW": "1"})
        self.assertEqual((rc, out), (0, {}))

    def test_bad_json_fails_open(self):
        r = subprocess.run([HOOK], input="{not json", capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, "{}"))

    def test_symlinked_from_unrelated_cwd_without_pythonpath(self):
        d = tempfile.mkdtemp()
        link = os.path.join(d, "siso-diet-hook")
        os.symlink(HOOK, link)
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "cargo test"}}, cwd=d, exe=link,
                           env={"PATH": "/usr/bin:/bin"})  # no quiet-pass on PATH: the checkout's sibling is used
        self.assertEqual(rc, 0)
        cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertEqual(cmd, os.path.join(os.path.realpath(BIN), "quiet-pass") + " -- cargo test")

    def test_runtime_sync_sees_checkout_import(self):
        import re
        pat = re.compile(r"sys\.path\.insert\([^\n]*['\"]tools['\"]")  # bin/siso-runtime-sync CHECKOUT_IMPORT
        with open(HOOK) as f:
            self.assertTrue(pat.search(f.read()[:8192]))

    def test_loads_few_modules(self):
        """It runs before every tool call. Counted, not timed: a slow machine measured 11 times a bare start for the same work."""
        payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": "npm run verify"}})
        p = subprocess.run([sys.executable, "-S", "-X", "importtime", HOOK], input=payload, capture_output=True, text=True, check=True)
        self.assertIn("updatedInput", p.stdout)
        self.assertLessEqual(p.stderr.count("import time:"), 55)  # 48 to 51 on Python 3.9 to 3.14; subprocess alone adds 16

    def test_spill_rewrite_from_unrelated_cwd_without_pythonpath(self):
        import shutil
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        link = os.path.join(d, "siso-diet-hook")
        os.symlink(HOOK, link)
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "git log --oneline"}}, cwd=d, exe=link,
                           env={"PATH": "/usr/bin:/bin"})
        self.assertEqual(rc, 0)
        cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
        self.assertEqual(cmd, os.path.join(os.path.realpath(BIN), "siso-spill") + " run --label git-log --sh "
                         "'git log --oneline'")
        rc, out = run_hook({"tool_name": "Bash", "tool_input": {"command": "git push"}}, cwd=d, exe=link)
        self.assertEqual((rc, out), (0, {}))

    def test_snippet_and_help(self):
        r = subprocess.run([HOOK, "--snippet"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertIn("PreToolUse", r.stdout)
        self.assertIn("BEFORE siso-diet-hook", r.stdout)
        body = json.loads(r.stdout[r.stdout.index("{"):])
        self.assertEqual({m["matcher"] for m in body["hooks"]["PreToolUse"]}, {"Bash", "Read", "Grep"})


class EndToEnd(unittest.TestCase):
    def test_rewritten_command_keeps_exit_code_and_failure_trace(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "test_boom.py"), "w") as f:
            f.write("import unittest\nclass T(unittest.TestCase):\n    def test_x(self):\n        self.assertEqual(1, 2)\n")
        out = bash("python3 -m unittest test_boom")
        cmd = out["hookSpecificOutput"]["updatedInput"]["command"]
        r = subprocess.run(cmd, shell=True, cwd=d, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stdout.startswith("FAIL "), r.stdout)
        self.assertIn("test_boom.py", r.stdout)  # the traceback location survives
        log = r.stdout.strip().splitlines()[-1]
        self.assertTrue(log.startswith("log: "))
        os.unlink(log[5:])


if __name__ == "__main__":
    unittest.main()
