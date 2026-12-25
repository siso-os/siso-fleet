#!/usr/bin/env python3
"""Differential parity + integration tests for the native zero-dep Rust & C11 hooks:
  - native/siso_diet_hook.rs  vs tools/context_diet/router.py & kit/hooks/hooks/diet-router.mjs
  - native/siso_spill.rs      vs tools/context_diet/spill.py
  - native/laptop_cap_guard.c vs bin/laptop-cap-guard (Linux)
"""
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
BIN = os.path.join(ROOT, "bin")
NATIVE_SRC = os.path.join(ROOT, "native")
DIET_HOOK = os.path.join(BIN, "siso-diet-hook")
SPILL_BIN = os.path.join(BIN, "siso-spill")
GUARD_BIN = os.path.join(BIN, "laptop-cap-guard")
NODE_ROUTER = os.path.join(ROOT, "kit", "hooks", "hooks", "diet-router.mjs")
MB = 2 ** 20


def _compile_all(out_dir):
    bins = {}
    rustc = shutil.which("rustc")
    if not rustc:
        raise unittest.SkipTest("rustc not installed")
    for src_name, bin_name in (("siso_diet_hook.rs", "siso-diet-hook"), ("siso_spill.rs", "siso-spill")):
        src = os.path.join(NATIVE_SRC, src_name)
        dst = os.path.join(out_dir, bin_name)
        r = subprocess.run(
            [rustc, "--edition=2021", "-O", "-C", "strip=symbols", "-C", "panic=abort", "-D", "warnings", src, "-o", dst],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            raise AssertionError(f"rustc failed for {src_name}:\n{r.stderr}")
        bins[bin_name] = dst

    if sys.platform.startswith("linux"):
        cc = shutil.which("gcc") or shutil.which("cc")
        if not cc:
            raise unittest.SkipTest("gcc/cc not installed")
        src = os.path.join(NATIVE_SRC, "laptop_cap_guard.c")
        dst = os.path.join(out_dir, "laptop-cap-guard")
        r = subprocess.run(
            [cc, "-std=c11", "-O2", "-Wall", "-Wextra", "-Werror", src, "-o", dst],
            capture_output=True,
            text=True,
        )
        if r.returncode != 0:
            raise AssertionError(f"cc failed for laptop_cap_guard.c:\n{r.stderr}")
        bins["laptop-cap-guard"] = dst
    return bins


class NativeFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._build_tmp = tempfile.TemporaryDirectory(prefix="siso-native-parity-")
        cls.native_dir = cls._build_tmp.name
        cls.bins = _compile_all(cls.native_dir)

    @classmethod
    def tearDownClass(cls):
        cls._build_tmp.cleanup()

    def base_env(self, native=True, **extra):
        e = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "SISO_DIET_RAW", "SISO_DIET_SPILL", "SISO_NATIVE_DISABLE", "SISO_NATIVE_BIN_DIR",
                         "SISO_SPILL_CAP", "SISO_SPILL_SHELL", "SISO_DIET_HERE", "SISO_DIET_SELF", "SISO_DIET_HOOK")
        }
        if native:
            e["SISO_NATIVE_BIN_DIR"] = self.native_dir
            e["SISO_NATIVE_DISABLE"] = "0"
        else:
            e["SISO_NATIVE_DISABLE"] = "1"
        e.update(extra)
        return e


class DietHookParityTests(NativeFixture):
    def run_pair(self, payload, extra_env=None, raw_input=None):
        data = raw_input if raw_input is not None else json.dumps(payload)
        env_extra = {"PATH": "/usr/bin:/bin", **(extra_env or {})}
        r_nat = subprocess.run(
            [DIET_HOOK], input=data, capture_output=True, text=True, env=self.base_env(native=True, **env_extra)
        )
        r_py = subprocess.run(
            [DIET_HOOK], input=data, capture_output=True, text=True, env=self.base_env(native=False, **env_extra)
        )
        self.assertEqual(r_nat.returncode, 0, f"native rc != 0: {r_nat.stderr}")
        self.assertEqual(r_py.returncode, 0, f"python rc != 0: {r_py.stderr}")
        self.assertEqual(
            json.loads(r_nat.stdout or "null"),
            json.loads(r_py.stdout or "null"),
            f"parity mismatch for payload={payload!r} env={extra_env!r}\n"
            f"  native: {r_nat.stdout}\n  python: {r_py.stdout}",
        )
        return json.loads(r_nat.stdout)

    def test_version_and_snippet_and_bench(self):
        for native in (True, False):
            r = subprocess.run([DIET_HOOK, "--version"], capture_output=True, text=True, env=self.base_env(native=native))
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "siso-diet-hook 1.0"))
        sn_nat = subprocess.run([DIET_HOOK, "--snippet"], capture_output=True, text=True, env=self.base_env(native=True))
        sn_py = subprocess.run([DIET_HOOK, "--snippet"], capture_output=True, text=True, env=self.base_env(native=False))
        self.assertEqual(sn_nat.returncode, 0)
        self.assertEqual(
            json.loads(sn_nat.stdout[sn_nat.stdout.index("{"):]),
            json.loads(sn_py.stdout[sn_py.stdout.index("{"):]),
        )
        bn = subprocess.run([DIET_HOOK, "--bench", "5"], capture_output=True, text=True, env=self.base_env(native=True))
        self.assertEqual(bn.returncode, 0, bn.stderr)
        self.assertIn("hook wall (spawn+decide)", bn.stdout)

    def test_bash_differential_parity_50_plus_cases(self):
        cases = [
            # Rule A: quiet-pass rewrites
            ("pytest", {}),
            ("pytest -q tests/test_x.py -k foo", {}),
            ("python3 -m unittest discover -s bin/tests", {}),
            ("python -m mypy src", {}),
            ("node --test tests/", {}),
            ("tsx --test tests/a.ts", {}),
            ("npm test", {}),
            ("npm run verify", {}),
            ("npm run test:unit", {}),
            ("pnpm --filter web lint", {}),
            ("yarn typecheck", {}),
            ("bun test", {}),
            ("uv run pytest -q", {}),
            ("npx tsc -p .", {}),
            ("npx playwright test", {}),
            ("turbo run lint", {}),
            ("biome check src", {}),
            ("cargo test --workspace", {}),
            ("cargo clippy", {}),
            ("go test ./...", {}),
            ("oxlint src", {}),
            ("vitest run", {}),
            ("playwright test", {}),
            ("cd /tmp && npm test", {}),
            ("(cd /tmp && npm test)", {}),
            ("TZ=UTC NODE_ENV=test npm test 2>&1", {}),
            ("cd /x && CI=true PYTHONDONTWRITEBYTECODE=1 pytest -q", {}),
            # No-ops / unsafe / interactive / bypasses
            ("pytest | tail -20", {}),
            ("pytest > out.txt", {}),
            ("pytest --pdb", {}),
            ("vitest", {}),
            ("tsc --watch", {}),
            ("npm run dev", {}),
            ("rm -rf build", {}),
            ("git commit -m 'npm test'", {}),
            ("git push origin main", {}),
            ("LD_PRELOAD=/x.so npm test", {}),
            ("PATH=/evil npm test", {}),
            ("cd $(rm -rf x) && npm test", {}),
            ("(cd x) && (npm test)", {}),
            ("quiet-pass -- pytest", {}),
            ("pytest -k 'unterminated", {}),
            ("SISO_DIET_RAW=1 pytest", {}),
            ("pytest", {"SISO_DIET_RAW": "1"}),
            # Rule C: siso-spill read-only rewrites
            ("cat a.py", {}),
            ("sed -n '1,200p' x.py", {}),
            ("sed 100q f", {}),
            ("rg -n 'foo(bar)|baz' src", {}),
            ("grep -rn TODO .", {}),
            ("grep -rn TODO .", {"SISO_DIET_SPILL": "0"}),
            ("git status --short", {}),
            ("git -C /r log --oneline -20", {}),
            ("git diff HEAD~1 2>&1", {}),
            ("git --no-pager blame f", {}),
            ("ls -la", {}),
            ("find . -name '*.py'", {}),
            ("tail -n 50 log", {}),
            ("jq . x.json", {}),
            ("nl -ba f | sed -n '10,20p'", {}),
            ("echo '--- a'; cat a; echo '--- b'; cat b", {}),
            ("rg -n x 2>/dev/null | head -50", {}),
            ("cat a\n# comment\n\nrg -n x src\n", {}),
            ("date +%F; git log -3", {}),
            ("command -v rg && rg --version", {}),
            ("cd ~/p && rg -n x | head", {}),
            ("cd $HOME/p && git status", {}),
            ("cd '/a b/c' && cat x", {}),
            ("cd /x; sed -n '1,5p' a", {}),
            ("cd /x\ncat a\ncat b", {}),
            # Rule C: mutating guards (must be untouched)
            ("sed -i 's/a/b/' f", {}),
            ("sed -n '1p;w out' f", {}),
            ("find . -delete", {}),
            ("find . -name x -exec rm {} ;", {}),
            ("tail -f log", {}),
            ("tail -nf 5 log", {}),
            ("git -c core.pager=sh log", {}),
            ("git diff --output=x", {}),
            ("git grep -Oless x", {}),
            ("cat a > b", {}),
            ("cat a | sh", {}),
            ("tree -o out .", {}),
            ("rg --pre ./x foo", {}),
            ("date -s now", {}),
            ("command rm x", {}),
            ('cd "$(pwd)" && cat x', {}),
            ("cat a \\\nrm b", {}),
            ("cat a;;", {}),
            # Rule D: advisory hints
            ("gh pr view 123", {}),
            ("cd /tmp && gh pr view 123 --json state", {}),
            ("curl http://127.0.0.1:8787/health", {}),
            ("curl -s https://dev.example.com/health | jq .", {}),
            ("wget -qO- http://[::1]:8080/", {}),
            ("curl http://127.0.0.1:8787/openapi.json", {}),
            ("curl -s http://localhost:3000/swagger.json | jq .", {}),
            ("curl -X POST -d '{}' http://127.0.0.1:8787/api", {}),
            ("sleep 30", {}),
            ("sleep 2m", {}),
            ("while true; do sleep 5; done", {}),
            ("sleep 10", {}),
            ("node -e \"import('playwright').then(p => p.chromium.launch())\"", {}),
            ("python3 -c 'from playwright.sync_api import sync_playwright'", {}),
            # Rule E: repo_guard
            ("gh repo create sisodias/new-thing", {}),
            ("gh repo create", {}),
            ("gh repo create sisodias/new-thing", {"SISO_DIET_RAW": "1"}),
            ("gh api /user/repos -X POST", {}),
            ("gh api --method POST orgs/example/repos -f name=new", {}),
            ("gh api -XPOST /orgs/example/repos", {}),
            ("gh repo create -d sisodias/siso unknown", {}),
            ("gh api /orgs/sisodias/repos --input - -f name=siso", {}),
            ("gh repo create sisodias/siso --private", {}),
            ("gh repo create Sisodias/siso", {}),
            ("gh api /orgs/sisodias/repos -X POST -f name=siso", {}),
            ("SISO_ALLOW_REPO_CREATE=1 SISO_REPO_CREATE_REASON='R2 public export' gh repo create sisodias/new-thing", {}),
            ("SISO_ALLOW_REPO_CREATE=1 SISO_REPO_CREATE_REASON='R2 public export' true && gh repo create sisodias/new-thing", {}),
            ("gh api /user/repos", {}),
        ]
        for cmd, env in cases:
            with self.subTest(cmd=cmd, env=env):
                self.run_pair({"tool_name": "Bash", "tool_input": {"command": cmd, "description": "test", "timeout": 5000}}, extra_env=env)

        # run_in_background suppresses spill
        self.assertEqual(
            self.run_pair({"tool_name": "Bash", "tool_input": {"command": "cat a.py", "run_in_background": True}}),
            {},
        )

    def test_grep_read_and_malformed_parity(self):
        for pat, extra in (
            ("loadUser", {}),
            ("foo", {}),
            ("foo.*", {}),
            ("TODO", {}),
            ("loadUser", {"path": "config/.env.local"}),
        ):
            self.run_pair({"tool_name": "Grep", "tool_input": {"pattern": pat, **extra}})

        with tempfile.TemporaryDirectory() as td:
            big_py = os.path.join(td, "big.py")
            with open(big_py, "w") as f:
                f.write("def first_fn():\n    pass\nclass Thing:\n    pass\n")
                f.write("export async function loadAll() {}\n")
                f.write("x = 1\n" * 495)
            wide_js = os.path.join(td, "wide.js")
            with open(wide_js, "w") as f:
                f.write(("a" * 400 + "\n") * 80)
            small_py = os.path.join(td, "small.py")
            with open(small_py, "w") as f:
                f.write("def tiny(): pass\n")
            secret_py = os.path.join(td, ".env.local.py")
            with open(secret_py, "w") as f:
                f.write("x = 1\n" * 500)
            notes_md = os.path.join(td, "notes.md")
            with open(notes_md, "w") as f:
                f.write("hi\n" * 500)

            for ti in (
                {"file_path": big_py},
                {"file_path": big_py, "offset": 10},
                {"file_path": big_py, "limit": 50},
                {"file_path": wide_js},
                {"file_path": small_py},
                {"file_path": secret_py},
                {"file_path": notes_md},
                {"file_path": os.path.join(td, "missing.py")},
            ):
                self.run_pair({"tool_name": "Read", "tool_input": ti})

        for bad in ("{not json", "", "null", "[]", '{"tool_name": 123}'):
            self.assertEqual(self.run_pair(None, raw_input=bad), {})

    def test_unified_router_and_agy_parity_vs_node_diet_router(self):
        native_hook = self.bins["siso-diet-hook"]
        env_router = self.base_env(native=True, PATH=f"{BIN}:{os.environ.get('PATH', '')}", SISO_DIET_HERE=BIN)
        env_node = self.base_env(
            native=False,
            PATH=f"{BIN}:{os.environ.get('PATH', '')}",
            SISO_DIET_HOOK=DIET_HOOK,
            SISO_DIET_ROUTER_TIMEOUT_MS="10000",
        )

        def call_both(payload, flags=()):
            raw = json.dumps(payload)
            rn = subprocess.run([native_hook, "--router", *flags], input=raw, capture_output=True, text=True, env=env_router)
            rj = subprocess.run(["node", NODE_ROUTER, *flags], input=raw, capture_output=True, text=True, env=env_node)
            self.assertEqual(rn.returncode, 0, rn.stderr)
            self.assertEqual(rj.returncode, 0, rj.stderr)
            pn = json.loads(rn.stdout) if rn.stdout.strip() else None
            pj = json.loads(rj.stdout) if rj.stdout.strip() else None
            self.assertEqual(pn, pj, f"flags={flags} payload={payload}\n  native={pn}\n  node={pj}")
            return pn

        # Claude / Codex --router mode
        self.assertIn("quiet-pass", call_both({"tool_name": "Bash", "tool_input": {"command": "pytest -q"}})["hookSpecificOutput"]["updatedInput"]["command"])
        self.assertIn("siso-spill", call_both({"tool_name": "Bash", "tool_input": {"command": "cat a.py"}})["hookSpecificOutput"]["updatedInput"]["command"])
        self.assertIsNone(call_both({"tool_name": "Bash", "tool_input": {"command": "cat a.py"}}, flags=("--no-spill",)))
        self.assertIn("quiet-pass", call_both({"tool_name": "exec_command", "tool_input": {"command": "cargo test"}})["hookSpecificOutput"]["updatedInput"]["command"])
        self.assertIsNone(call_both({"tool_name": "Bash", "tool_input": {"command": "gh repo create sisodias/unregistered-xyz"}}))
        self.assertIsNone(call_both({"tool_name": "Bash", "tool_input": {"command": "git commit -m fix"}}))
        self.assertIn("siso-codegraph", call_both({"tool_name": "Grep", "tool_input": {"pattern": "loadUser"}})["hookSpecificOutput"]["additionalContext"])

        # Antigravity --agy & --agy-drain mode
        agy_bash = {"conversationId": "conv-parity-test-1", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q"}}}
        out_bash = call_both(agy_bash, flags=("--agy",))
        self.assertEqual(out_bash["decision"], "allow")
        self.assertIn("quiet-pass", out_bash["overwrite"]["CommandLine"])

        agy_daemon = {"conversationId": "conv-parity-test-1", "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest -q", "IsDaemon": True}}}
        self.assertEqual(call_both(agy_daemon, flags=("--agy",)), {})

        with tempfile.TemporaryDirectory() as td:
            big_file = os.path.join(td, "big.py")
            with open(big_file, "w") as f:
                f.write("def alpha():\n    pass\n" + "x = 1\n" * 400)
            cid = f"conv-parity-read-{os.getpid()}"
            agy_read = {"conversationId": cid, "toolCall": {"name": "read_file", "args": {"Path": big_file}}}
            rn = subprocess.run([native_hook, "--agy"], input=json.dumps(agy_read), capture_output=True, text=True, env=env_router)
            self.assertEqual(rn.returncode, 0)
            res = json.loads(rn.stdout)
            self.assertEqual(res["decision"], "allow")
            self.assertIn("402 lines", res["reason"])

            # Drain returns injected step and clears stash
            dr1 = subprocess.run([native_hook, "--agy-drain"], input=json.dumps({"conversationId": cid}), capture_output=True, text=True, env=env_router)
            self.assertEqual(dr1.returncode, 0)
            d1 = json.loads(dr1.stdout)
            self.assertIn("402 lines", d1["injectSteps"][0]["systemMessage"]["systemMessage"])
            dr2 = subprocess.run([native_hook, "--agy-drain"], input=json.dumps({"conversationId": cid}), capture_output=True, text=True, env=env_router)
            self.assertEqual(json.loads(dr2.stdout), {})

            # Sliced read_file is untouched
            agy_sliced = {"conversationId": cid, "toolCall": {"name": "read_file", "args": {"Path": big_file, "StartLine": 1, "EndLine": 50}}}
            self.assertEqual(call_both(agy_sliced, flags=("--agy",)), {})


class SpillParityTests(NativeFixture):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="siso-spill-parity-")
        self.store_nat = os.path.join(self.tmp.name, "nat")
        self.store_py = os.path.join(self.tmp.name, "py")

    def tearDown(self):
        self.tmp.cleanup()

    def run_spill(self, args, native=True, store=None, binary=False, **extra):
        env = self.base_env(native=native, SISO_SPILL_DIR=store or (self.store_nat if native else self.store_py),
                            SISO_SPILL_SHELL="/bin/sh", **extra)
        r = subprocess.run([SPILL_BIN, *args], capture_output=True, env=env, cwd=self.tmp.name)
        if binary:
            return r.returncode, r.stdout, r.stderr
        return r.returncode, r.stdout.decode("utf-8", "replace"), r.stderr.decode("utf-8", "replace")

    def run_both(self, args, binary=False, **extra):
        nat = self.run_spill(args, native=True, binary=binary, **extra)
        py = self.run_spill(args, native=False, binary=binary, **extra)
        self.assertEqual(nat, py, f"siso-spill mismatch for {args}:\n  native={nat!r}\n  python={py!r}")
        return nat

    def test_version_run_show_cat_path_gc_stats_parity(self):
        self.run_both(["--version"])
        self.run_both(["run", "--sh", "echo hi; exit 3"])
        big = "i=1; while [ $i -le 2000 ]; do echo line-$i; i=$((i+1)); done"

        # Large spill: exact byte-for-byte identical output + handle!
        rc, out, err = self.run_both(["run", "--cap", "1000", "--label", "cat", "--sh", big])
        self.assertEqual(rc, 0)
        h = out.split("[siso-spill ", 1)[1].split(" ", 1)[0]

        # Single giant line
        self.run_both(["run", "--cap", "1000", "--sh", "head -c 20000 /dev/zero | tr '\\0' x"])

        # Failure is uncapped + stderr verbatim
        self.run_both(["run", "--cap", "1000", "--sh", big + "; echo 'err-line' >&2; exit 7"])

        # Signal exit code via -- ARGV
        self.run_both(["run", "--", "/bin/sh", "-c", "echo ok; kill -TERM $$"])

        # Binary exact bytes + --bytes
        bscript = "printf 'a\\r\\nb\\000c\\377\\376'; " + big + "; printf 'tail-no-nl'"
        rc, capped, _ = self.run_both(["run", "--cap", "1000", "--sh", bscript], binary=True)
        bh = capped.decode("utf-8", "replace").split("[siso-spill ", 1)[1].split(" ", 1)[0]
        self.run_both(["cat", bh], binary=True)
        self.run_both(["cat", bh[:8], "--bytes", "0:12"], binary=True)

        # show --lines, --grep (regex), -C context, --cap
        self.run_both(["show", h[:8], "--lines", "500:503"])
        self.run_both(["show", h, "--grep", "line-1[0-9]{3}$", "--cap", "600"])
        self.run_both(["show", h, "--grep", "^line-500$", "-C", "2"])

        # stats --json and human parity
        rn_s = self.run_spill(["stats", "--json"], native=True)
        rp_s = self.run_spill(["stats", "--json"], native=False)
        self.assertEqual(json.loads(rn_s[1]), json.loads(rp_s[1]))
        self.run_both(["stats"])

        # Cross-store interop: Python reads blob written by native, native reads blob written by Python
        rc1, py_read, _ = self.run_spill(["cat", bh], native=False, store=self.store_nat, binary=True)
        rc2, nat_read, _ = self.run_spill(["cat", bh], native=True, store=self.store_py, binary=True)
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(py_read, nat_read)

        # Tampered blob rejected with exit 2
        with open(os.path.join(self.store_nat, h), "ab") as f:
            f.write(b"X")
        rc_t, out_t, err_t = self.run_spill(["cat", h], native=True)
        self.assertEqual((rc_t, out_t), (2, ""))
        self.assertIn("no longer matches", err_t)

        # Over store budget fails open
        rc_b, out_b, err_b = self.run_spill(["run", "--cap", "1000", "--sh", big], native=True, SISO_SPILL_MAX_MB="0")
        self.assertEqual((rc_b, out_b.count("\n")), (0, 2000))
        self.assertIn("store unavailable", err_b)

        # gc removes only expired
        blob_path = os.path.join(self.store_nat, bh)
        old = time.time() - 100 * 3600
        os.utime(blob_path, (old, old))
        rc_g, out_g, _ = self.run_spill(["gc", "--max-age-h", "72"], native=True)
        self.assertEqual((rc_g, out_g.strip()), (0, "siso-spill gc: removed 1"))


@unittest.skipUnless(sys.platform.startswith("linux"), "laptop-cap-guard is Linux-only")
class LaptopCapGuardParityTests(NativeFixture):
    def make_world(self, procs, cur=1000 * MB, cap=6000 * MB, pressure_us=0):
        root = tempfile.mkdtemp(prefix="siso-guard-parity-")
        self.addCleanup(shutil.rmtree, root, True)
        proc = os.path.join(root, "proc")
        watch = os.path.join(root, "app.slice")
        agents = os.path.join(watch, "app-t3code.slice", "app-t3code-agents.slice")
        os.makedirs(watch, exist_ok=True)
        with open(os.path.join(watch, "memory.pressure"), "w") as f:
            f.write(f"some avg10=0.00 avg60=0.00 avg300=0.00 total=0\nfull avg10=0.00 avg60=0.00 avg300=0.00 total={pressure_us}\n")
        for i, scope in enumerate(("a/t3code-claude-1.scope", "a/t3code-claude-2.scope")):
            sdir = os.path.join(agents, scope)
            os.makedirs(sdir, exist_ok=True)
            pids = [str(p) for n, p in enumerate(procs) if n % 2 == i]
            with open(os.path.join(sdir, "cgroup.procs"), "w") as f:
                f.write("\n".join(pids) + "\n")
        with open(os.path.join(agents, "memory.current"), "w") as f:
            f.write(f"{cur}\n")
        with open(os.path.join(agents, "memory.max"), "w") as f:
            f.write(f"{cap}\n")
        for pid, (comm, rss_mb, swap_mb) in procs.items():
            d = os.path.join(proc, str(pid))
            os.makedirs(d, exist_ok=True)
            with open(os.path.join(d, "comm"), "w") as f:
                f.write(comm + "\n")
            with open(os.path.join(d, "cmdline"), "wb") as f:
                f.write(comm.encode() + b"\0--flag\0")
            with open(os.path.join(d, "status"), "w") as f:
                f.write(f"Name:\t{comm}\nRssAnon:\t{rss_mb * 1024} kB\nVmSwap:\t{swap_mb * 1024} kB\n")
        return root, proc, watch

    def compare_pick(self, root, proc, **extra):
        env_extra = {"LAPTOP_CAP_CGROUP": root, "LAPTOP_CAP_GUARD_PROC": proc, "HOME": root, **extra}
        rn = subprocess.run([GUARD_BIN, "pick"], capture_output=True, text=True, env=self.base_env(native=True, **env_extra))
        rp = subprocess.run([GUARD_BIN, "pick"], capture_output=True, text=True, env=self.base_env(native=False, **env_extra))
        self.assertEqual((rn.returncode, rn.stdout), (0, rp.stdout), f"nat={rn.stdout!r} py={rp.stdout!r}")
        return rn.stdout.strip()

    def test_version_and_pick_parity(self):
        for native in (True, False):
            r = subprocess.run([GUARD_BIN, "--version"], capture_output=True, text=True, env=self.base_env(native=native))
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "laptop-cap-guard 1.0"))

        # Protects claude & codex even when largest; sums RssAnon + VmSwap
        root, proc, _ = self.make_world({
            10: ("claude", 3000, 500),
            11: ("node", 400, 400),
            12: ("codex", 2500, 0),
            13: ("chrome", 600, 300),
        })
        self.assertEqual(self.compare_pick(root, proc), "chrome pid 13 900 MB; worth ending: True")

        # Small process left alone unless near cap
        root2, proc2, _ = self.make_world({10: ("claude", 300, 0), 11: ("node", 120, 0)}, cur=1000 * MB)
        self.assertEqual(self.compare_pick(root2, proc2), "node pid 11 120 MB; worth ending: False")
        root3, proc3, _ = self.make_world({10: ("claude", 300, 0), 11: ("node", 120, 0)}, cur=5400 * MB)
        self.assertEqual(self.compare_pick(root3, proc3), "node pid 11 120 MB; worth ending: True")

        # Only protected agents -> nothing to end
        root4, proc4, _ = self.make_world({10: ("claude", 3000, 0), 12: ("codex", 2500, 0)}, cur=5900 * MB)
        self.assertEqual(self.compare_pick(root4, proc4), "nothing to end")

        # Uncapped memory.max == "max"
        root5, proc5, _ = self.make_world({10: ("claude", 300, 0), 11: ("node", 120, 0)}, cur=5400 * MB, cap="max")
        self.assertEqual(self.compare_pick(root5, proc5), "node pid 11 120 MB; worth ending: False")

    def test_daemon_dry_run_triggers_after_ticks_and_logs(self):
        root, proc, watch = self.make_world(
            {10: ("claude", 3000, 0), 11: ("chrome", 900, 0)}, cur=1000 * MB, pressure_us=0
        )
        pressure_file = os.path.join(watch, "memory.pressure")
        env = self.base_env(
            native=True,
            LAPTOP_CAP_CGROUP=root,
            LAPTOP_CAP_GUARD_PROC=proc,
            LAPTOP_CAP_GUARD_INTERVAL="0.05",
            LAPTOP_CAP_GUARD_TICKS="3",
            LAPTOP_CAP_GUARD_PRESSURE="25",
            LAPTOP_CAP_GUARD_COOLDOWN="0.05",
            LAPTOP_CAP_GUARD_DRY="1",
            HOME=root,
        )
        p = subprocess.Popen([GUARD_BIN, "run"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
        stop = threading.Event()

        def bump_pressure():
            total = 0
            while not stop.is_set():
                time.sleep(0.03)
                total += 40000  # >50% stall per 50ms tick
                tmp = pressure_file + ".tmp"
                with open(tmp, "w") as f:
                    f.write(f"some avg10=50.00 avg60=0.00 avg300=0.00 total={total}\n"
                            f"full avg10=50.00 avg60=0.00 avg300=0.00 total={total}\n")
                os.replace(tmp, pressure_file)

        t = threading.Thread(target=bump_pressure, daemon=True)
        t.start()
        try:
            line = p.stdout.readline()
            self.assertIn("DRY RUN, would have app.slice fully stalled on memory", line)
            self.assertIn("chrome (pid 11, 900 MB) 'chrome --flag'", line)
            log_path = os.path.join(root, ".local", "state", "machines", "laptop-feel.log")
            self.assertTrue(os.path.isfile(log_path))
            with open(log_path) as lf:
                self.assertIn("GUARD DRY RUN, would have", lf.read())
        finally:
            stop.set()
            p.send_signal(signal.SIGTERM)
            p.wait(timeout=5)
            p.stdout.close()
            p.stderr.close()
            t.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
