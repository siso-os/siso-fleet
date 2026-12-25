"""Offline tests for bin/siso-chain and bin/siso-orient (tools/workflow_chain/chain.py).

Every test builds a throwaway Git repo with a bare origin; helpers come from $SISO_CHAIN_HELPERS_DIR (symlinks to this
checkout's real siso-overlap / siso-lease-plane / quiet-pass) and leases from a temp $SISO_LEASE_DB,
so nothing reads or writes the live estate.
"""
import json
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import unittest

BIN = Path(__file__).resolve().parent.parent
CHAIN = BIN / "siso-chain"
ORIENT = BIN / "siso-orient"
CHAIN_PY = BIN.parent / "tools" / "workflow_chain" / "chain.py"
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402
HELPERS = ("siso-overlap", "siso-lease-plane", "quiet-pass", "siso-capabilities")
CANARY = "CANARY-7f3a9c-do-not-leak"

FOO = '''"""Toy module under test."""


def add(a, b):
    return a + b


def sub(a, b):
    return a - b


class Calc:
    def mul(self, a, b):
        return a * b
'''

TEST_FOO = '''import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("foo", os.path.join(HERE, "..", "foo.py"))
foo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(foo)


class T(unittest.TestCase):
    def test_add(self):
        self.assertEqual(foo.add(2, 3), 5)
'''


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("GIT_") and k not in ("PYTHONPATH", "SISO_LEASE_URL", "SISO_LEASE_OWNER")}
    env.update(extra)
    return env


class ChainBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpl = Path(tempfile.mkdtemp(prefix="siso-chain-tmpl-")).resolve()
        cls._tmpl_origin = cls._tmpl / "origin.git"
        cls._tmpl_repo = cls._tmpl / "work"
        cls._g_static(cls._tmpl, cls._tmpl, "init", "-q", "--bare", "-b", "main", str(cls._tmpl_origin))
        with (cls._tmpl_origin / "config").open("a") as f:
            f.write("[receive]\n\tautogc = false\n")  # or its lock file comes and goes while the repo is copied
        cls._g_static(cls._tmpl, cls._tmpl, "init", "-q", "-b", "main", str(cls._tmpl_repo))
        (cls._tmpl_repo / "bin" / "tests").mkdir(parents=True)
        (cls._tmpl_repo / "bin" / "foo.py").write_text(FOO)
        (cls._tmpl_repo / "bin" / "tests" / "test_foo.py").write_text(TEST_FOO)
        cls._g_static(cls._tmpl, cls._tmpl_repo, "add", "-A")
        cls._g_static(cls._tmpl, cls._tmpl_repo, "commit", "-q", "-m", "init")
        cls._g_static(cls._tmpl, cls._tmpl_repo, "remote", "add", "origin", str(cls._tmpl_origin))
        cls._g_static(cls._tmpl, cls._tmpl_repo, "push", "-q", "-u", "origin", "main")
        cls._g_static(cls._tmpl, cls._tmpl_repo, "remote", "set-head", "origin", "main")
        cls._g_static(cls._tmpl, cls._tmpl_repo, "remote", "set-url", "origin", "../origin.git")
        cls._g_static(cls._tmpl, cls._tmpl_repo, "checkout", "-q", "-b", "feat/x")

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._tmpl, ignore_errors=True)

    @staticmethod
    def _g_static(home, cwd, *args):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", "commit.gpgsign=false", "-c", "maintenance.auto=false", *args], cwd=cwd, env=clean_env(HOME=str(home)),
                              capture_output=True, text=True, check=True).stdout

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siso-chain-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.helpers = self.tmp / "helpers"
        self.helpers.mkdir()
        for h in HELPERS:
            os.symlink(BIN / h, self.helpers / h)
        self.env = clean_env(SISO_CHAIN_HELPERS_DIR=str(self.helpers),
                             SISO_LEASE_DB=str(self.tmp / "leases.sqlite"), HOME=str(self.tmp / "home"))
        (self.tmp / "home").mkdir()
        self.origin = self.tmp / "origin.git"
        self.repo = self.tmp / "work"
        shutil.copytree(self._tmpl_origin, self.origin)
        shutil.copytree(self._tmpl_repo, self.repo)

    # -- helpers
    def g(self, cwd, *args):
        return self._g_static(self.tmp, cwd, *args)

    def write(self, rel, text, root=None):
        p = (root or self.repo) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg, root=None, author=None):
        root = root or self.repo
        self.g(root, "add", "-A")
        extra = ["--author", author] if author else []
        self.g(root, "commit", "-q", "-m", msg, *extra)

    def run_cli(self, *args, exe=CHAIN, cwd=None, env=None, subproc=False):
        cmd, kw = [str(exe), *args], dict(cwd=str(cwd or self.repo), env=env or self.env, text=True)
        p = subprocess.run(cmd, capture_output=True, timeout=120, **kw) if subproc else inproc.run(cmd, deep=True, **kw)
        return p.returncode, p.stdout, p.stderr

    def chain_json(self, *args, **kw):
        rc, out, err = self.run_cli(*args, "--json", **kw)
        self.assertTrue(out.strip(), err)
        return rc, json.loads(out)


class Orient(ChainBase):
    def test_orient_is_compact_and_degrades_without_helpers(self):
        env = dict(self.env, SISO_CHAIN_HELPERS_DIR=str(self.tmp / "nothing"))
        rc, out, err = self.run_cli("--topic", "toy calc", "--files", "bin/foo.py", exe=ORIENT, env=env, subproc=True)
        self.assertEqual(rc, 0, out + err)
        self.assertLess(len(out.encode()), 2048)
        # outline[local-ast] is the stdlib ast fallback when codegraph is absent.
        for want in ("ORIENT", "feat/x@", "brief[missing]", "lease[missing]", "graveyard[missing]", "outline[local-ast]",
                     "def add:4"):
            self.assertIn(want, out)

    def test_orient_topic_reads_the_owner_from_the_capability_map(self):
        caps, helper = self.tmp / "caps.json", self.helpers / "siso-capabilities"
        entry = {"owner": "kit", "path": "ui", "entry": "ui/bin/add", "schema": "kit.ui/1"}
        caps.write_text(json.dumps({"schema": "siso.capabilities/1", "repos": {"kit": {"path": "Projects/kit"}},
                                    "capabilities": {"ui-bank": dict(entry, aliases=["screens"]),
                                                     "locate": dict(entry, aliases=["path"])}}))
        helper.unlink()
        helper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{BIN / "siso-capabilities"}" --caps "{caps}" "$@"\n')
        helper.chmod(0o755)
        self.assertIn("capability ui-bank -> kit: ui/bin/add", self.run_cli("--topic", "ui bank", exe=ORIENT)[1])
        for topic in ("toy calc", "fix the path"):  # unknown words, then one stray alias word
            self.assertEqual(self.chain_json("orient", "--topic", topic)[1]["capability"], {"status": "none", "matches": []})

    @unittest.skipUnless((BIN.parent / "capabilities.json").exists(), "private repo file absent in public export")
    def test_orient_topic_names_the_capability_owner_only_on_a_confident_hit(self):
        for topic, line in (("ui bank", "capability ui-bank -> uiBank: npm run gate"),
                            ("agency preparation", "capability agency-delivery -> agency: node bin/agency.mjs example --check continuity"),
                            ("client os", "capability business-os -> platform: packages/client-os/src/kernel.ts"),
                            ("toy calc", None)):  # unknown words abstain
            rc, out, err = self.run_cli("--topic", topic, exe=ORIENT)
            shown = line in out if line else "capability" not in out
            self.assertEqual((rc, len(out.encode()) < 2048, shown), (0, True, True), out + err)
        # one stray alias word ("path" -> locate) must also abstain
        rc, r = self.chain_json("orient", "--topic", "fix the path")
        self.assertEqual(r["capability"], {"status": "none", "matches": []})

    def test_git_is_started_no_more_often_than_needed(self):
        shim, log, bare = self.tmp / "shim", self.tmp / "asked", self.tmp / "no-helpers"
        shim.mkdir(), bare.mkdir()
        (shim / "git").write_text(f'#!/bin/sh\necho >> "{log}"\nexec "{shutil.which("git")}" "$@"\n')
        (shim / "git").chmod(0o755)
        env = dict(self.env, PATH=f"{shim}{os.pathsep}{self.env['PATH']}", SISO_CHAIN_HELPERS_DIR=str(bare))
        for args, most in ((("orient",), 7), (("relay-pack", "--goal", "g"), 10)):
            log.write_text("")
            rc, _, err = self.run_cli(*args, env=env)
            self.assertEqual(rc, 0, err)
            asked = len(log.read_text().splitlines())
            self.assertTrue(0 < asked <= most, f"{args[0]} started git {asked} times (ceiling {most})")

    def test_orient_json_reports_git_and_clear_lease(self):
        self.write("bin/foo.py", FOO + "\n# wip\n")
        rc, r = self.chain_json("orient", "--files", "bin/foo.py")
        self.assertEqual(rc, 0)
        self.assertEqual(r["git"]["branch"], "feat/x")
        self.assertEqual(r["git"]["dirty"], ["bin/foo.py"])
        self.assertEqual(r["lease"]["status"], "ok")
        self.assertEqual(r["verdict"], "OK")

    def test_orient_fails_closed_on_lease_conflict(self):
        subprocess.run([str(BIN / "siso-lease-plane"), "--json", "claim", "--owner", "someone-else", "--repo", "origin",
                        "--paths", "bin/foo.py", "--goal", "other work"], env=self.env, capture_output=True,
                       check=True)
        rc, r = self.chain_json("orient", "--files", "bin/foo.py")
        self.assertEqual(rc, 1)
        self.assertEqual(r["lease"]["status"], "conflict")
        self.assertEqual(r["lease"]["conflicts"][0]["owner"], "someone-else")
        # Our own owner name is excluded from conflicts.
        rc, r = self.chain_json("orient", "--files", "bin/foo.py", "--owner", "someone-else")
        self.assertEqual(rc, 0, r)

    def test_not_a_repo_is_incomplete(self):
        rc, out, err = self.run_cli("orient", "--repo", str(self.tmp / "home"))
        self.assertEqual(rc, 2)
        self.assertIn("not a git checkout", err)


class Check(ChainBase):
    def test_committed_only_branch_defaults_to_merge_base(self):
        self.write("bin/foo.py", FOO.replace("a - b", "a - b  # tweak"))
        self.commit("tweak")
        self.assertEqual(self.g(self.repo, "status", "--porcelain"), "")
        for extra in ((), ("--diff",)):  # absent and bare --diff behave the same
            rc, r = self.chain_json("check", *extra)
            self.assertEqual(rc, 0, r)
            self.assertTrue(r["base_source"].startswith("merge-base(origin/HEAD"), r["base_source"])
            self.assertEqual(r["files"], 1)
            self.assertEqual([t["test"] for t in r["tests"]], ["bin/tests/test_foo.py"])
            self.assertEqual(r["verdict"], "PLAN")
            self.assertEqual(r["ran"], [])  # plan-only by default

    def test_run_green_passes_and_docs_do_not_block(self):
        self.write("bin/foo.py", FOO + "\n")
        self.write("docs/notes.md", "notes\n")
        self.write("bin/pkg/__init__.py", '"""marker"""\n')
        self.commit("change")
        rc, r = self.chain_json("check", "--run")
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["verdict"], "PASS")
        self.assertEqual(r["ran"][0]["rc"], 0)
        self.assertEqual(r["docs_unmapped"], ["bin/pkg/__init__.py", "docs/notes.md"])

    def test_run_red_fails_closed(self):
        self.write("bin/foo.py", FOO.replace("return a + b", "return a + b + 1"))
        self.commit("break add")
        rc, out, _ = self.run_cli("check", "--run")
        self.assertEqual(rc, 1, out)
        self.assertIn("VERDICT FAIL", out)
        self.assertIn("RED: bin/tests/test_foo.py", out)

    def test_run_empty_fails_closed(self):
        rc, r = self.chain_json("check", "--run")
        self.assertEqual(rc, 1)
        self.assertTrue(any(f.startswith("EMPTY") for f in r["fails"]), r["fails"])
        rc, r = self.chain_json("check")  # plan mode: EMPTY is a verdict, not an error
        self.assertEqual((rc, r["verdict"]), (0, "EMPTY"))

    def test_run_unmapped_fails_closed_before_running(self):
        self.write("bin/bar.py", "def lonely():\n    return 1\n")
        self.write("bin/foo.py", FOO + "\n")
        self.commit("bar without tests")
        rc, r = self.chain_json("check", "--run")
        self.assertEqual(rc, 1)
        self.assertIn("bin/bar.py", r["unmapped"])
        self.assertTrue(any(f.startswith("UNMAPPED") for f in r["fails"]))
        self.assertEqual(r["ran"], [])

    def test_overlap_with_another_worktree_fails_closed(self):
        other = self.tmp / "other"
        self.g(self.repo, "worktree", "add", "-q", "-b", "feat/y", str(other), "main")
        self.write("bin/foo.py", FOO + "\n# theirs\n", root=other)  # uncommitted edit in the peer
        self.write("bin/foo.py", FOO + "\n# ours\n")
        self.commit("ours")
        rc, r = self.chain_json("check")
        self.assertEqual(rc, 1, r)
        ov = next(s for s in r["steps"] if s["step"] == "overlap")
        self.assertEqual(ov["status"], "conflict")

    def test_nearby_discovery_works_without_external_test_plan(self):
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c")
        rc, r = self.chain_json("check")
        self.assertEqual(rc, 0, r)
        self.assertEqual(r["verdict"], "PLAN")
        self.assertEqual([t["test"] for t in r["tests"]], ["bin/tests/test_foo.py"])


class PrepPr(ChainBase):
    def test_ready_branch_emits_paste_ready_summary(self):
        self.write("bin/foo.py", FOO + "\n")
        self.commit("small change")
        rc, out, err = self.run_cli("prep-pr", "--run")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("VERDICT READY", out)
        self.assertIn("## Verification", out)
        self.assertIn("pull_request_create", out)
        self.assertIn("`bin/tests/test_foo.py`: PASS", out)

    def test_private_key_fails_and_value_never_printed(self):
        body = "-----BEGIN " + "RSA PRIVATE" + " KEY-----\n" + CANARY + "\n-----END RSA PRIVATE KEY-----\n"
        self.write("deploy/key.txt", body)
        self.write("bin/conf.py", 'api_key = "' + "Z" * 20 + CANARY + '"\n')
        self.commit("oops")
        rc, r = self.chain_json("prep-pr")
        self.assertEqual(rc, 1)
        kinds = {(s["file"], s["kind"]) for s in r["secrets"]}
        self.assertIn(("deploy/key.txt", "private-key"), kinds)
        self.assertIn(("bin/conf.py", "assigned-secret"), kinds)
        rc, out, _ = self.run_cli("prep-pr")
        self.assertNotIn(CANARY, out + json.dumps(r))
        self.assertIn("SECRET deploy/key.txt:1 [private-key]", out)

    def test_diff_prefix_config_never_blinds_the_secret_scan(self):
        # 18 Dec: the laptop's diff.mnemonicprefix turned "+++ b/f" into "+++ w/f" and prep-pr passed a planted key
        for i, (key, val) in enumerate((("diff.mnemonicprefix", "true"), ("diff.noprefix", "true"),
                                        ("diff.dstPrefix", "x/")), 1):
            with self.subTest(key):
                self.g(self.repo, "config", key, val)
                self.write(f"deploy/key{i}.txt", "-----BEGIN " + "RSA PRIVATE" + " KEY-----\n" + CANARY + "\n")
                self.commit(f"oops {i}")
                rc, r = self.chain_json("prep-pr")
                self.assertEqual(rc, 1)
                self.assertIn((f"deploy/key{i}.txt", "private-key"), {(s["file"], s["kind"]) for s in r["secrets"]})

    def test_credentials_path_and_dirty_tree_fail_closed(self):
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c")
        self.write(".credentials/token", CANARY + "\n")
        rc, r = self.chain_json("prep-pr")
        self.assertEqual(rc, 1)
        self.assertTrue(any("dirty tree" in f for f in r["fails"]))
        self.assertIn({"file": ".credentials/token", "line": 0, "kind": "secret-path"}, r["secrets"])
        self.assertNotIn(CANARY, json.dumps(r))

    def test_personal_author_email_warns_masked_and_strict_fails(self):
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c", author="Someone <someone.private@gmail.example.com>")
        rc, r = self.chain_json("prep-pr")
        self.assertEqual((rc, r["verdict"]), (0, "READY"))
        self.assertEqual(r["authors_flagged"], ["s***@gmail.example.com"])
        self.assertNotIn("someone.private", json.dumps(r))
        rc, r = self.chain_json("prep-pr", "--strict")
        self.assertEqual(rc, 1)

    def test_on_main_with_nothing_ahead_fails(self):
        self.g(self.repo, "checkout", "-q", "main")
        rc, r = self.chain_json("prep-pr")
        self.assertEqual(rc, 1)
        self.assertTrue(any("feature branch" in f for f in r["fails"]))
        self.assertTrue(any("no commits ahead" in f for f in r["fails"]))


class Relay(ChainBase):
    def test_relay_pack_is_capped_and_deterministic(self):
        for i in range(120):
            self.write(f"src/module_number_{i:03d}_with_a_rather_long_descriptive_name.py", "x = 1\n")
        self.commit("many")
        args = ("relay-pack", "--goal", "finish the toy " * 50, "--next", "run check", "--blocker", "none")
        rc1, a, _ = self.run_cli(*args)
        rc2, b, _ = self.run_cli(*args)
        self.assertEqual((rc1, rc2), (0, 0))
        self.assertEqual(a, b)
        self.assertLessEqual(len(a.encode()), 4096 + 1)
        self.assertIn("... +", a)
        self.assertIn("changed files (120)", a)
        rc, j, _ = self.run_cli(*args, "--json")
        self.assertLessEqual(len(j.strip().encode()), 4096)
        self.assertEqual(json.loads(j)["changed_count"], 120)

    def test_relay_pack_leaves_a_receipt_without_its_text(self):
        """18 Dec (F6): friction_report measures relays; the receipt holds ids and sizes, never the goal."""
        rc, out, _ = self.run_cli("relay-pack", "--goal", "secret goal words", "--next", "next words",
                                  "--parent", "thread-1", "--hop", "2")
        self.assertEqual(rc, 0)
        log = self.tmp / "home" / ".local" / "state" / "siso-chain" / "relays.jsonl"
        [row] = [json.loads(l) for l in log.read_text().splitlines()]
        self.assertEqual({k: row[k] for k in ("hop", "parent", "lineage_root")}, {"hop": 2, "parent": "thread-1",
                                                                                   "lineage_root": None})
        self.assertEqual(row["bytes"], len(out.rstrip("\n").encode()))
        self.assertNotIn("secret", log.read_text())
        self.assertNotIn("next words", log.read_text())
        blocked = self.tmp / "file-not-dir"
        blocked.write_text("")
        env = dict(self.env, SISO_CHAIN_RELAY_LOG=str(blocked / "relays.jsonl"))
        rc, out, _ = self.run_cli("relay-pack", "--goal", "g", env=env)
        self.assertEqual(rc, 0, "a receipt that can't be written never fails the relay")
        self.assertIn("g", out)

    def test_relay_pack_carries_last_check_and_marks_stale(self):
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c")
        self.run_cli("check")
        out_file = self.tmp / "relay" / "pack.md"
        rc, out, _ = self.run_cli("relay-pack", "--goal", "ship it", "--next", "open PR", "--out", str(out_file))
        self.assertEqual(rc, 0)
        text = out_file.read_text()
        self.assertIn("last check: PLAN", text)
        self.assertNotIn("STALE", text)
        self.assertIn("next: open PR", text)
        self.write("bin/foo.py", FOO + "\n\n")
        self.commit("c2")
        rc, out, _ = self.run_cli("relay-pack", "--goal", "ship it")
        self.assertIn("STALE", out)

    def test_relay_pack_lifecycle_block_fields_caps_and_auto_do_not_redo_at_head(self):
        """IDEA-097: lineage, working_set (<=12 path:range), open_waits (<=5 + siso-route resume),
        done_when, route, do_not_redo (PASS steps at HEAD), decisions (<=5 x 200 chars), all <= 4 KB."""
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c1")
        # Run a siso-chain recipe + check --run at HEAD so do_not_redo picks them up automatically
        recipe_file = self.tmp / "ship.json"
        recipe_file.write_text(json.dumps({
            "chain": {"name": "ship"},
            "step": [
                {"id": "lint", "kind": "read", "run": ["true"]},
                {"id": "unit", "kind": "read", "run": ["true"]},
            ],
        }))
        rc_run, out_run, err_run = self.run_cli("run", str(recipe_file))
        self.assertEqual(rc_run, 0, out_run + err_run)
        rc_chk, out_chk, err_chk = self.run_cli("check", "--run")
        self.assertEqual(rc_chk, 0, out_chk + err_chk)

        args = [
            "relay-pack",
            "--goal", "finish lifecycle relay block",
            "--next", "open PR on green",
            "--parent", "thread-parent-01",
            "--lineage-root", "thread-root-00",
            "--hop", "3",
            "--done-when", "python3 -m unittest bin/tests/test_foo.py",
            "--route", "role=implementer machine=mini plan=claude-max",
            "--wait", "pr-ci=PR #42 CI conclusion on abcdef1",
            "--wait", "room=siso-room go on mini",
            "--wait", "worker=return from neon-2",
            "--wait", "ls=lease ls-deadbeef released",
            "--wait", "merge=PR #42 merged",
            "--wait", "extra-6=PR #99 merged",  # capped at 5
        ]
        for i in range(15):  # capped at 12
            args += ["--working-set", f"bin/foo.py:{i*10+1}-{i*10+10}"]
        for i in range(7):  # capped at 5 x 200 chars
            args += ["--decision", f"D{i}: " + "x" * 240]

        rc, data = self.chain_json(*args)
        self.assertEqual(rc, 0, data)
        self.assertEqual(data["lineage"]["parent"], "thread-parent-01")
        self.assertEqual(data["lineage"]["root"], "thread-root-00")
        self.assertEqual(data["lineage"]["hop"], 3)
        self.assertEqual(len(data["working_set"]), 12)
        self.assertEqual(len(data["open_waits"]), 5)
        self.assertEqual(data["open_waits"][0]["kind"], "pr_ci")
        self.assertEqual(data["done_when"], "python3 -m unittest bin/tests/test_foo.py")
        self.assertEqual(data["route"], "role=implementer machine=mini plan=claude-max")
        self.assertIn("check:PASS", data["do_not_redo"])
        self.assertIn("ship:lint", data["do_not_redo"])
        self.assertIn("ship:unit", data["do_not_redo"])
        self.assertEqual(len(data["decisions"]), 5)
        self.assertTrue(all(len(d) <= 200 for d in data["decisions"]))

        # Verify both human text and JSON stay strictly <= 4096 bytes
        rc_t, text_out, _ = self.run_cli(*args)
        rc_j, json_out, _ = self.run_cli(*args, "--json")
        self.assertEqual((rc_t, rc_j), (0, 0))
        self.assertLessEqual(len(text_out.rstrip("\n").encode()), 4096)
        self.assertLessEqual(len(json_out.strip().encode()), 4096)
        self.assertIn("do_not_redo (PASS @ HEAD):", text_out)
        self.assertIn("open_waits (5):", text_out)

        # Once HEAD moves, old PASS steps are NO LONGER included in do_not_redo!
        self.write("bin/foo.py", FOO + "\n# moved head\n")
        self.commit("c2")
        rc2, data2 = self.chain_json("relay-pack", "--goal", "after move")
        self.assertEqual(rc2, 0)
        self.assertEqual(data2["do_not_redo"], [])

    def test_relay_pack_rejects_content_in_working_set_and_vague_open_waits(self):
        for bad_ws in ("bin/foo.py:1-5 def add(): pass", "/etc/passwd:1-2", "../secret.py:1-5", "bin/foo.py:20-10"):
            with self.subTest(ws=bad_ws):
                rc, _, err = self.run_cli("relay-pack", "--goal", "g", "--working-set", bad_ws)
                self.assertEqual(rc, 2, err)
        for bad_wait in ("w1=later", "w1=when ready", "w1=", "badformat"):
            with self.subTest(wait=bad_wait):
                rc, _, err = self.run_cli("relay-pack", "--goal", "g", "--wait", bad_wait)
                self.assertEqual(rc, 2, err)

    def test_relay_pack_fit_trims_working_set_before_goal_and_never_exceeds_4kb(self):
        """IDEA-097: fit_relay trims working_set before goal text, and extreme payloads stay <= 4096 bytes."""
        # 1. Construct a payload slightly over 4096 bytes so working_set trims while goal stays intact!
        goal_text = "PRESERVE-THIS-FULL-GOAL-TEXT " + ("important-invariant " * 20)
        args = [
            "relay-pack",
            "--goal", goal_text,
            "--next", "run final checks " * 15,
            "--done-when", "python3 -m unittest bin/tests/test_siso_chain.py",
            "--route", "role=implementer machine=mini plan=claude-max consumer=lead",
            "--parent", "thread-parent-long-identifier-001",
            "--wait", "w1=PR #42 CI conclusion on abcdef1234567",
            "--wait", "w2=siso-room go on mini",
            "--wait", "w3=return from neon-2",
            "--wait", "w4=lease ls-deadbeef01 released",
            "--wait", "w5=PR #42 merged",
        ]
        for i in range(12):
            args += ["--working-set", f"tools/very_long_package_name/submodule_{i:02d}/implementation_file_name_{i:02d}.py:100-250"]
        for i in range(5):
            args += ["--decision", f"Decision {i}: " + ("rationale " * 18)]
        for i in range(5):
            args += ["--blocker", f"Blocker {i}: " + ("detail " * 20)]

        # Run JSON and verify working_set trimmed while goal was NOT truncated!
        rc_j, j_out, err_j = self.run_cli(*args, "--json")
        self.assertEqual(rc_j, 0, err_j)
        self.assertLessEqual(len(j_out.strip().encode()), 4096)
        parsed = json.loads(j_out)
        self.assertLess(len(parsed["working_set"]), 12, "expected working_set to be trimmed first")
        self.assertEqual(parsed["goal"], " ".join(goal_text.split()), "goal text must stay intact while working_set trims")

        # 2. Extreme adversarial payload with 120 changed files + max lifecycle block -> both text & JSON <= 4096 B
        for i in range(120):
            self.write(f"src/extreme_module_{i:03d}_with_very_long_filename.py", "x = 1\n")
        self.commit("extreme")
        rc_t, t_out, err_t = self.run_cli(*args)
        rc_j2, j_out2, err_j2 = self.run_cli(*args, "--json")
        self.assertEqual((rc_t, rc_j2), (0, 0), err_t + err_j2)
        self.assertLessEqual(len(t_out.rstrip("\n").encode()), 4096)
        self.assertLessEqual(len(j_out2.strip().encode()), 4096)
        self.assertIsInstance(json.loads(j_out2), dict)

        # 3. Redaction applies to new lifecycle fields too
        tok = "ghp_" + "B" * 36
        rc_r, r_data = self.chain_json("relay-pack", "--goal", "ok", "--decision", "never leak " + tok,
                                       "--done-when", "check " + tok, "--route", "r " + tok)
        self.assertEqual(rc_r, 0)
        blob = json.dumps(r_data)
        self.assertNotIn(tok, blob)
        self.assertIn("[redacted:github-token]", blob)


class PrivacyAndInstall(ChainBase):
    def test_privacy_canary_never_leaks(self):
        home = self.tmp / "home"
        for rel in (".claude/projects/p/session.jsonl", ".codex/sessions/s.jsonl", ".credentials/seat.json"):
            self.write(rel, json.dumps({"prompt": CANARY}) + "\n", root=home)
        self.write("bin/foo.py", FOO + "\n")
        self.commit("c")
        env = dict(self.env, SISO_TEST_SECRET=CANARY)
        token = "ghp_" + "A" * 36
        outs = []
        for args in (("orient", "--topic", "toy"), ("check", "--json"), ("prep-pr", "--json"),
                     ("relay-pack", "--goal", "use " + token, "--next", "n"),
                     ("relay-pack", "--goal", "use " + token, "--next", "n", "--json")):
            outs.append("".join(self.run_cli(*args, env=env)[1:]))
        blob = "\n".join(outs)
        self.assertNotIn(CANARY, blob)
        self.assertNotIn(token, blob)
        self.assertIn("[redacted:github-token]", blob)
        src = CHAIN_PY.read_text()
        for word in ("transcript", "jsonl", ".claude/projects", ".codex/sessions"):
            self.assertNotRegex(src, r"open\([^)]*" + re.escape(word))

    def test_symlinked_from_unrelated_cwd_without_pythonpath(self):
        link_bin = self.tmp / "linkbin"
        link_bin.mkdir()
        os.symlink(CHAIN, link_bin / "siso-chain")
        os.symlink(ORIENT, link_bin / "siso-orient")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        env = dict(self.env)
        env.pop("PYTHONPATH", None)
        rc, out, err = self.run_cli("relay-pack", "--repo", str(self.repo), "--goal", "g",
                                    exe=link_bin / "siso-chain", cwd=elsewhere, env=env, subproc=True)
        self.assertEqual(rc, 0, err)
        rc, out, err = self.run_cli("--repo", str(self.repo), exe=link_bin / "siso-orient", cwd=elsewhere, env=env, subproc=True)
        self.assertEqual(rc, 0, err)
        self.assertIn("ORIENT", out)
        # siso-runtime-sync links (rather than copies) tools that import the checkout's tools/.
        checkout_import = re.compile(r"sys\.path\.insert\([^\n]*['\"]tools['\"]")
        for exe in (CHAIN, ORIENT):
            self.assertRegex(exe.read_text()[:8192], checkout_import)

    def test_help_works(self):
        for exe in (CHAIN, ORIENT):
            rc, out, _ = self.run_cli("--help", exe=exe, subproc=True)
            self.assertEqual(rc, 0)
            self.assertIn("usage", out)


class Benchmark(ChainBase):
    @staticmethod
    def spent():
        """Processor seconds of finished children. Clock time also counts whatever else a busy test machine is doing."""
        used = resource.getrusage(resource.RUSAGE_CHILDREN)
        return used.ru_utime + used.ru_stime

    def test_one_call_beats_the_hand_sequence(self):
        """Measured: orient/check collapse the raw multi-call sequence an agent would otherwise run."""
        big = FOO + "".join(f"\n\ndef helper_{i}(x):\n    '''Helper {i}.'''\n    return x * {i}\n" for i in range(40))
        self.write("bin/foo.py", big)
        self.commit("grow")
        lease = [str(BIN / "siso-lease-plane"), "--json", "check", "--repo", "origin", "--paths", "bin/foo.py"]
        hand = [["git", "rev-parse", "--abbrev-ref", "HEAD"], ["git", "rev-parse", "HEAD"], ["git", "status"],
                ["git", "log", "-5"], ["git", "rev-list", "--left-right", "--count", "origin/HEAD...HEAD"],
                ["cat", "bin/foo.py"], lease]
        hand_check = [["git", "merge-base", "origin/HEAD", "HEAD"], ["git", "diff", "--stat", "origin/HEAD"],
                      ["git", "diff", "origin/HEAD"],
                      [str(BIN / "siso-overlap"), "--repo", ".", "--commits", "bin/foo.py"]]
        rows = []
        for label, seq, one in (("orient", hand, ("orient", "--files", "bin/foo.py")),
                                ("check", hand_check, ("check",))):
            t0, hand_bytes = self.spent(), 0
            for cmd in seq:
                hand_bytes += len(subprocess.run(cmd, cwd=self.repo, env=self.env, capture_output=True).stdout)
            hand_s = self.spent() - t0
            t0 = self.spent()
            rc, out, _ = self.run_cli(*one, subproc=True)
            one_s = self.spent() - t0
            rows.append((label, len(seq), hand_bytes, round(hand_s, 3), len(out.encode()), round(one_s, 3)))
            self.assertIn(rc, (0, 1))
            self.assertLess(len(out.encode()), hand_bytes, label)
            self.assertLess(one_s, hand_s * 4 + 2, label)
        dest = os.environ.get("SISO_CHAIN_BENCH_OUT")
        if dest:
            Path(dest).write_text(json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
