"""siso-context-compile (tools/control_plane/context_compiler.py): temp git repos and a temp codegraph index only.
No network; the real index is never opened.

Covers the git-grep fallback and the codegraph path (with stale line numbers re-validated), 1-hop callers/callees,
tests + exact invocation, AGENTS.md / module.json checks, commit scars, the byte budget, determinism and the
privacy walls (secret redaction, .credentials/.env never emitted, a client's frozen tree refused, and nothing compiled or
updated when the private overlay that names those trees is unusable). The client here, acme, is made up."""
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))
from control_plane import context_compiler as CC  # noqa: E402
from control_plane import leases as LEASES  # noqa: E402
from codegraph import db as CGDB, filters  # noqa: E402

CLI = REPO / "bin" / "siso-context-compile"
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
ENV.update({"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"})
FAKE_GH = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_AWS = "AKIA" + "ABCDEFGHIJKLMNOP"

PRICING = '''"""Pricing."""
from shop.tax import add_tax


def apply_discount(price, pct):
    """Take pct off price."""
    base = round_cents(price * (1 - pct / 100))
    return add_tax(base)


def round_cents(x):
    return round(x, 2)
'''
CART = '''from shop.pricing import apply_discount

API_KEY = "%s"


def checkout(items):
    return sum(apply_discount(p, 10) for p in items)
''' % FAKE_GH
TAX = "def add_tax(x):\n    return x * 1.2\n"
TEST = '''import unittest
from shop.pricing import apply_discount


class T(unittest.TestCase):
    def test_discount(self):
        self.assertAlmostEqual(apply_discount(100, 10), 108.0)
'''
TS = '''export function formatPrice(n: number): string {
  return `$${n.toFixed(2)}`;
}
'''
TS_TEST = "import test from 'node:test';\nimport { formatPrice } from './format.ts';\ntest('fmt', () => formatPrice(1));\n"


def git(repo, *args):
    p = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=ENV)
    if p.returncode:
        raise AssertionError(p.stderr)
    return p.stdout.strip()


def write(root, rel, text):
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)


class Fixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ctx-compile-test-")
        walls = dict(filters.NO_CLIENTS, frozen_re="acme-live")
        write(cls.tmp, "overlay/" + filters.OVERLAY, json.dumps(walls))   # for the command line; the module gets the patch
        cls.overlay = os.path.join(cls.tmp, "overlay")
        cls.enterClassContext(mock.patch.object(CC, "FROZEN_RE", re.compile(walls["frozen_re"])))
        r = cls.repo = os.path.realpath(os.path.join(cls.tmp, "shop-repo"))
        os.makedirs(r)
        git(r, "init", "-q", "-b", "main")
        write(r, "shop/__init__.py", "")
        write(r, "shop/tax.py", TAX)
        write(r, "shop/pricing.py", PRICING)
        git(r, "add", "-A")
        git(r, "commit", "-qm", "feat: pricing with tax")
        write(r, "shop/cart.py", CART)
        write(r, "tests/test_pricing.py", TEST)
        write(r, "web/format.ts", TS)
        write(r, "web/format.test.ts", TS_TEST)
        write(r, "AGENTS.md", "# Agents\nRun `python3 -m unittest discover -s tests` before pushing.\n")
        write(r, "web/module.json", json.dumps({"name": "web", "check": "node --test web/"}))
        write(r, ".credentials/token.txt", "apply_discount " + FAKE_GH + "\n")
        write(r, ".env", "SECRET=apply_discount\n")
        write(r, "acme-live/ops.py", "def apply_discount():\n    pass\n")
        git(r, "add", "-A", "-f")
        git(r, "commit", "-qm", "fix(cart): checkout uses discount")
        cls.nodb = ""   # '' = force the unindexed git-grep path

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def compile(self, *targets, **kw):
        kw.setdefault("codegraph_db", self.nodb)
        kw.setdefault("lease_db", "")
        return CC.compile_bundle(self.repo, list(targets), **kw)


class GrepFallbackTest(Fixture):
    def test_symbol_definition_callers_callees_tests(self):
        res = self.compile("apply_discount")
        self.assertEqual(res["index"], "git-grep")
        s = res["symbols"][0]
        self.assertEqual([(d["path"], d["line"]) for d in s["definitions"]], [("shop/pricing.py", 5)])
        self.assertEqual(s["definitions"][0]["end"], 8)
        callers = {(c["path"], c["caller"]) for c in s["callers"]}
        self.assertIn(("shop/cart.py", "checkout"), callers)
        self.assertIn(("tests/test_pricing.py", "test_discount"), callers)
        self.assertIn("round_cents", s["callees"])
        self.assertIn("add_tax", s["callees"])
        self.assertEqual(res["tests"][0], "tests/test_pricing.py")
        self.assertIn("python3 -m unittest tests/test_pricing.py", res["invocations"])

    def test_scars_checks_and_bundle_text(self):
        self.assertEqual(len(self.compile("apply_discount")["scars"]), 1)   # only commits touching resolved files
        res = self.compile("apply_discount", "shop/cart.py")
        self.assertEqual(len(res["scars"]), 2)
        self.assertRegex(res["scars"][0], r"^[0-9a-f]{7,} \d{4}-\d{2}-\d{2} fix\(cart\)")
        self.assertIn({"from": "AGENTS.md", "cmd": "python3 -m unittest discover -s tests"}, res["checks"])
        b = res["bundle"]
        for needle in ("## definitions", "5 | def apply_discount(price, pct):", "## callers of apply_discount",
                       "## scars", "run: python3 -m unittest tests/test_pricing.py"):
            self.assertIn(needle, b)

    def test_file_target_lists_shape_and_nearest_module_json(self):
        res = self.compile("web/format.ts")
        self.assertIn("web/format.ts: function formatPrice :1", res["bundle"])
        self.assertEqual(res["tests"], ["web/format.test.ts"])
        self.assertIn("node --experimental-strip-types --test web/format.test.ts", res["invocations"])
        self.assertEqual(res["checks"][0], {"from": "web/module.json", "cmd": "node --test web/"})

    def test_ts_symbol(self):
        res = self.compile("formatPrice")
        d = res["symbols"][0]["definitions"][0]
        self.assertEqual((d["path"], d["line"], d["end"]), ("web/format.ts", 1, 3))

    def test_unknown_symbol(self):
        res = self.compile("doesNotExistAnywhere")
        self.assertIn("doesNotExistAnywhere: no definition found", res["bundle"])


class WallsTest(Fixture):
    def test_secrets_and_private_paths_never_emitted(self):
        res = self.compile("apply_discount", "shop/cart.py", "checkout", budget_bytes=20000)
        blob = json.dumps(res)
        self.assertNotIn(FAKE_GH, blob)
        self.assertNotIn(".credentials", blob)
        self.assertNotIn(".env", blob)
        self.assertNotIn("acme-live", blob)
        defs = [d["path"] for s in res["symbols"] for d in s["definitions"]]
        self.assertNotIn("acme-live/ops.py", defs)

    def test_private_path_target_is_refused(self):
        res = self.compile(".credentials/token.txt", "acme-live/ops.py")
        self.assertEqual(res["files"], [])
        self.assertEqual(sorted(res["refused"]), [".credentials/token.txt", "acme-live/ops.py"])
        self.assertNotIn(FAKE_GH, res["bundle"])

    def test_redact(self):
        line = f'x = "{FAKE_AWS}"; api_key = "supersecretvalue123"; tok={FAKE_GH}'
        out = CC.redact(line)
        self.assertNotIn(FAKE_AWS, out)
        self.assertNotIn("supersecretvalue123", out)
        self.assertNotIn(FAKE_GH, out)
        self.assertIn("[REDACTED]", out)

    def test_secret_in_code_frame_is_redacted(self):
        res = self.compile("API_KEY", budget_bytes=20000)
        self.assertIn("API_KEY", res["bundle"])
        self.assertNotIn(FAKE_GH, res["bundle"])

    def test_frozen_repo_refused(self):
        live = os.path.join(self.tmp, "acme-live")
        os.makedirs(live, exist_ok=True)
        git(live, "init", "-q")
        with self.assertRaises(ValueError):
            CC.compile_bundle(live, ["x"], codegraph_db="")


class NoWallsNoWorkTest(Fixture):
    """A private checkout that cannot read its client walls stops. One without an overlay has no clients and runs."""
    BROKEN = {"missing": None, "not JSON": "{", "not an object": "[]", "a wall left out": '{"skip_dirs": []}'}

    def compile_in(self, root, **env):
        env = {k: v for k, v in dict(os.environ, HOME=self.tmp, SISO_CODEGRAPH_DB=self.tmp + "/none.sqlite").items()
               if k != "SISO_OVERLAY"} | env
        return subprocess.run([sys.executable, str(Path(root) / "bin" / CLI.name), self.repo, "apply_discount"],
                              capture_output=True, text=True, env=env)

    def test_context_compiler(self):
        for why, text in self.BROKEN.items():
            with self.subTest(why), tempfile.TemporaryDirectory() as root:
                for part in ("codegraph", "control_plane"):
                    shutil.copytree(REPO / "tools" / part, Path(root, "tools", part))
                write(root, "bin/" + CLI.name, CLI.read_text())
                self.assertEqual(self.compile_in(root).returncode, 0)   # no private tree here
                Path(root, "factory").mkdir()
                if text is not None:
                    write(root, filters.OVERLAY, text)
                p = self.compile_in(root)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("refused: ", p.stderr)
                self.assertEqual(p.stdout, "")
                self.assertNotEqual(self.compile_in(REPO, SISO_OVERLAY=root).returncode, 0)
                self.assertEqual(self.compile_in(root, SISO_OVERLAY="0").returncode, 0)

    def test_fleet_update_moves_no_project(self):
        m = runpy.run_path(str(REPO / "bin/siso-fleet-update"))
        for text in (None, "{", "[]", "{}", '{"projects_never": "("}'):
            with self.subTest(text), tempfile.TemporaryDirectory() as root, mock.patch.dict(os.environ, SISO_OVERLAY=root):
                if text is not None:
                    write(root, "factory/overlay/bin-siso-fleet-update.json", text)
                self.assertRaises(m["NoClientList"], m["projects"])
        with mock.patch.dict(os.environ, SISO_OVERLAY="0"):
            self.assertIsNone(m["client_projects"]().search("sisodias/siso-acme"))


class BudgetTest(Fixture):
    def test_budget_is_hard_cap_and_priority_kept(self):
        for budget in (400, 900, 2000, 8000):
            res = self.compile("apply_discount", "checkout", "shop/pricing.py", budget_bytes=budget)
            self.assertLessEqual(res["bundle_bytes"], budget, budget)
        small = self.compile("apply_discount", budget_bytes=600)
        self.assertIn("## target", small["bundle"])
        self.assertGreater(small["dropped"], 0)
        self.assertIn("dropped", small["bundle"])

    def test_deterministic(self):
        a = self.compile("apply_discount", "web/format.ts")
        b = self.compile("apply_discount", "web/format.ts")
        self.assertEqual(a["bundle"], b["bundle"])


class CodegraphIndexTest(Fixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.db = os.path.join(cls.tmp, "index.sqlite")
        con = sqlite3.connect(cls.db)
        con.executescript(CGDB.SCHEMA)
        con.execute("INSERT INTO repos(name, root) VALUES ('shop', ?)", (cls.repo,))
        con.execute("INSERT INTO files(id, repo, relpath, lang, mtime_ns, size, sha256) VALUES "
                    "(1, 'shop', 'shop/pricing.py', 'py', 0, 0, ''), (2, 'shop', 'shop/cart.py', 'py', 0, 0, '')")
        # stale on purpose: the index says line 2, the working tree has it at line 5
        con.execute("INSERT INTO symbols(file_id, repo, relpath, name, qname, kind, start_line, end_line) VALUES "
                    "(1, 'shop', 'shop/pricing.py', 'apply_discount', 'apply_discount', 'function', 2, 4)")
        con.execute("INSERT INTO refs(file_id, repo, relpath, caller, callee, line, kind) VALUES "
                    "(2, 'shop', 'shop/cart.py', 'checkout', 'apply_discount', 7, 'call'),"
                    "(1, 'shop', 'shop/pricing.py', 'apply_discount', 'round_cents', 7, 'call'),"
                    "(1, 'shop', 'shop/pricing.py', 'apply_discount', 'add_tax', 8, 'call')")
        con.commit()
        con.close()

    def test_index_used_and_stale_lines_revalidated(self):
        res = self.compile("apply_discount", codegraph_db=self.db)
        self.assertEqual(res["index"], "shop")
        d = res["symbols"][0]["definitions"][0]
        self.assertEqual((d["path"], d["line"], d["source"]), ("shop/pricing.py", 5, "codegraph"))
        self.assertEqual(res["symbols"][0]["callers"], [{"path": "shop/cart.py", "line": 7, "caller": "checkout"}])
        self.assertEqual(res["symbols"][0]["callees"], ["round_cents", "add_tax"])

    def test_index_is_opened_read_only(self):
        before = os.stat(self.db).st_mtime_ns
        self.compile("apply_discount", codegraph_db=self.db)
        self.assertEqual(os.stat(self.db).st_mtime_ns, before)
        self.assertFalse(os.path.exists(self.db + "-wal") and os.path.getsize(self.db + "-wal"))


    def test_the_shared_index_is_refreshed_and_one_given_by_path_is_not(self):
        with mock.patch.dict(os.environ, SISO_CODEGRAPH_DB=self.db), mock.patch.object(CC._Q, "refresh_behind") as refresh:
            self.compile("apply_discount", codegraph_db=self.db)
            refresh.assert_not_called()
            self.assertTrue(CC.Index(self.repo, "shop"))
            self.assertEqual((refresh.call_args.args[1], refresh.call_args.kwargs), (self.db, {"max_age": 3600}))


class CliTest(Fixture):
    def test_cli_text_and_json(self):
        env = dict(os.environ, SISO_OVERLAY=self.overlay, SISO_CODEGRAPH_DB=os.path.join(self.tmp, "none.sqlite"))
        p = subprocess.run([sys.executable, str(CLI), self.repo, "apply_discount", "--budget-bytes", "3000"],
                           capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("## definitions", p.stdout)
        self.assertLessEqual(len(p.stdout.encode()), 3001)
        p = subprocess.run([sys.executable, str(CLI), self.repo, "apply_discount", "--json"], capture_output=True,
                           text=True, env=env)
        data = json.loads(p.stdout)
        self.assertEqual(data["schema"], "siso.context-bundle/1")
        self.assertLessEqual(data["bundle_bytes"], 8000)
        p = subprocess.run([sys.executable, str(CLI), os.path.join(self.tmp, "nope"), "x"], capture_output=True,
                           text=True, env=env)
        self.assertEqual(p.returncode, 1)

    def test_cli_auto_and_missing_targets(self):
        env = dict(os.environ, SISO_OVERLAY=self.overlay, SISO_CODEGRAPH_DB=os.path.join(self.tmp, "none.sqlite"),
                   SISO_LEASE_DB=os.path.join(self.tmp, "none-leases.sqlite"))
        p_err = subprocess.run([sys.executable, str(CLI), self.repo], capture_output=True, text=True, env=env)
        self.assertEqual(p_err.returncode, 1)
        p_auto = subprocess.run([sys.executable, str(CLI), self.repo, "--auto", "--json"],
                                capture_output=True, text=True, env=env)
        self.assertEqual(p_auto.returncode, 0, p_auto.stderr)
        data = json.loads(p_auto.stdout)
        self.assertIn("shop/cart.py", data["targets"])
        self.assertNotIn(".credentials/token.txt", data["targets"])
        self.assertNotIn("acme-live/ops.py", data["targets"])
        self.assertEqual(data["leases"], [])
        self.assertIn("## recent commits", data["bundle"])


class LeaseAndAutoTest(Fixture):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.lease_db = os.path.join(cls.tmp, "leases.sqlite")
        con = sqlite3.connect(cls.lease_db)
        con.executescript(LEASES.SCHEMA)
        rows = [
            ("ls-active-path", "peer-a", "laptop", "shop-repo", json.dumps(["shop/pricing.py"]),
             "Fix checkout pricing discounts", "feat/pricing", None, "claimed", 100.0, 100.0, 5000.0),
            ("ls-active-goal", "peer-b", "mini", "shop-repo", json.dumps(["web/other.ts"]),
             "Refactor checkout discount rounding ledger", "feat/rounding", None, "claimed", 101.0, 101.0, 5000.0),
            ("ls-expired", "peer-old", "worker", "shop-repo", json.dumps(["shop/pricing.py"]),
             "Old expired claim", "old", None, "claimed", 10.0, 10.0, 500.0),
            ("ls-other-repo", "peer-x", "mini", "other-repo", json.dumps(["*"]),
             "Unrelated repo", "main", None, "claimed", 102.0, 102.0, 5000.0),
            ("ls-secret-goal", "peer-sec", "laptop", "shop-repo", json.dumps(["shop/cart.py"]),
             f"Rotate token {FAKE_GH} in cart", "sec", None, "claimed", 103.0, 103.0, 5000.0),
        ]
        con.executemany("INSERT INTO leases VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
        con.commit()
        con.close()

    def test_overlapping_path_and_goal_leases_read_only(self):
        before = os.stat(self.lease_db).st_mtime_ns
        res = CC.compile_bundle(
            self.repo, ["apply_discount"], codegraph_db=self.nodb,
            lease_db=self.lease_db, goal="checkout discount rounding", now=1000.0,
        )
        self.assertEqual(os.stat(self.lease_db).st_mtime_ns, before)
        ids = [l["id"] for l in res["leases"]]
        self.assertEqual(ids, ["ls-active-path", "ls-active-goal"])
        self.assertIn("path", res["leases"][0]["reasons"])
        self.assertTrue(any(r.startswith("goal:") for r in res["leases"][1]["reasons"]))
        self.assertIn("## leases (active claims)", res["bundle"])
        self.assertIn("peer-a@laptop", res["bundle"])
        self.assertIn("peer-b@mini", res["bundle"])
        self.assertNotIn("peer-old", res["bundle"])
        self.assertNotIn("peer-x", res["bundle"])

    def test_lease_goal_secret_is_redacted(self):
        res = CC.compile_bundle(
            self.repo, ["shop/cart.py"], codegraph_db=self.nodb,
            lease_db=self.lease_db, now=1000.0,
        )
        blob = json.dumps(res)
        self.assertNotIn(FAKE_GH, blob)
        self.assertIn("[REDACTED]", blob)

    def test_auto_mode_surfaces_repo_active_leases_and_recent_commits(self):
        res = CC.compile_bundle(
            self.repo, [], codegraph_db=self.nodb,
            lease_db=self.lease_db, auto=True, recent_hours=48, now=1000.0,
        )
        ids = {l["id"] for l in res["leases"]}
        self.assertEqual(ids, {"ls-active-path", "ls-active-goal", "ls-secret-goal"})
        self.assertIn("## recent commits", res["bundle"])
        self.assertTrue(len(res["files"]) >= 1)
        self.assertNotIn(".credentials/token.txt", res["files"])
        self.assertNotIn("acme-live/ops.py", res["files"])


if __name__ == "__main__":
    unittest.main()
