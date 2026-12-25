"""Offline tests for the siso-route zero-rework return gate (accept + receipt check), the 13 Dec rework replay and
the model policy (no Sol, current floors, unknown families held on governed routes) on dispatch preflight and
returns.

The known-bad controls are real runs of `siso-route accept` on throwaway git repos: (a) a tools/-backed
bin/siso-x missing from SISO_OS_TOOLS, (b) a scout payload with direction "down", (c) a receipt from an older tree.
No worker or model is launched; the model fixtures are names only.
"""
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "bin/tests")]
from control_plane import route as R  # noqa: E402
from control_plane.overlay import load_overlay_json  # noqa: E402
import inproc  # noqa: E402

CLI = ROOT / "bin" / "siso-route"
FX = ROOT / "bin" / "tests" / "fixtures" / "route"
S1, S2 = "1" * 40, "2" * 40
T1, T2 = "e" * 40, "f" * 40
CHECK = "npm test -- --filter wk-042"
RS_TEST = ("python3 -m unittest "
           "bin.tests.test_runtime_sync.RuntimeSyncTests.test_managed_set_pins_what_is_installed_today")
INGEST = "siso-leverage-ingest ingest --dry-run return.json --root .atlas-empty"
SISO_X = ('#!/usr/bin/env python3\n"""siso-x: sanitized fixture of a new tools/-backed CLI."""\nimport os\nimport sys\n\n'
          'sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "tools"))\n'
          'from control_plane import route  # noqa: E402,F401\n')


def load(name):
    return json.loads((FX / name).read_text())


def who(doc, role):
    return next(r for r in doc["roles"] if r["role"] == role)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(extra)
    return env


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.email=fixture@example.invalid", "-c",
                           "user.name=fixture", *args], capture_output=True, text=True, check=True).stdout.strip()


def commit_all(repo, msg):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)
    return git(repo, "rev-parse", "HEAD")


def result(art, **kw):
    return {"from": "thread:t-impl-01", "role": "implementer", "kind": "result", "status": "ready",
            "artifact": art, **kw}


PR = {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S1}


class Receipt(unittest.TestCase):
    def setUp(self):
        self.route = load("route-clean.json")

    def gate(self, receipt, trees=None, art=PR, check=CHECK):
        return R.check_acceptance(receipt, art, check, trees)

    def test_round_trip(self):
        line = R.receipt_line(T1, False, CHECK, 0, 2.04, S1)
        self.assertEqual(line, f"ACCEPT tree={T1} dirty=0 check={R.check_hash(CHECK)} exit=0 secs=2.0 head={S1}")
        self.assertEqual(R.parse_receipt(line)["tree"], T1)
        self.assertEqual(self.gate(line, {S1: T1})[0], None)

    def test_codes(self):
        ok = R.receipt_line(T1, False, CHECK, 0, 1, S1)
        for name, receipt, trees, code in (
                ("missing", None, {S1: T1}, "NO_ACCEPTANCE"),
                ("garbage", "ACCEPT looks fine to me", {S1: T1}, "NO_ACCEPTANCE"),
                ("dirty", R.receipt_line(T1, True, CHECK, 0, 1, S1), {S1: T1}, "NO_ACCEPTANCE"),
                ("other check", R.receipt_line(T1, False, "npm test", 0, 1, S1), {S1: T1}, "WRONG_CHECK"),
                ("older tree", ok, {S1: T2}, "STALE_PROOF"),
                ("unresolved, other head", R.receipt_line(T1, False, CHECK, 0, 1, S2), {}, "STALE_PROOF"),
                ("unresolved, same head", ok, {}, None),
                ("red", R.receipt_line(T1, False, CHECK, 1, 1, S1), {S1: T1}, "CHECK_FAILED"),
                ("empty run", R.receipt_line(T1, False, CHECK, 5, 1, S1), {S1: T1}, "CHECK_FAILED")):
            with self.subTest(name):
                self.assertEqual(self.gate(receipt, trees)[0], code)

    def test_every_gate_code_goes_back_to_the_worker_not_the_lead(self):
        for receipt in (None, R.receipt_line(T1, False, "npm test", 0, 1, S1), R.receipt_line(T2, False, CHECK, 0, 1, S1),
                        R.receipt_line(T1, False, CHECK, 1, 1, S1)):
            r = R.check_return(self.route, result(PR, acceptance=receipt), trees={S1: T1})
            self.assertEqual((r["recipient"], r["forward"], r["violation"]), ("thread:t-impl-01", True, True))

    def test_accept_off_waives_a_missing_receipt_but_still_checks_a_present_one(self):
        self.route["accept"] = "off"
        self.assertEqual(R.check_return(self.route, result(PR))["recipient"], "thread:t-ver-01")
        r = R.check_return(self.route, result(PR, acceptance=R.receipt_line(T1, False, CHECK, 1, 1, S1)),
                           trees={S1: T1})
        self.assertEqual(r["codes"], ["CHECK_FAILED"])
        self.route["accept"] = "sometimes"
        with self.assertRaises(R.RouteError):
            R.check_return(self.route, result(PR))

    def test_a_file_artifact_without_a_commit_needs_no_receipt(self):
        self.route["shared_roots"] = ["/srv/shared/"]
        art = {"kind": "file", "path": "/srv/shared/h.md", "sha256": "a" * 64}
        self.assertEqual(R.check_return(self.route, result(art))["codes"], [])
        art = {**art, "git": {"repo": "example/app", "commit": S1}}
        self.assertEqual(R.check_return(self.route, result(art))["codes"], ["NO_ACCEPTANCE"])

    def test_resubmission_with_a_receipt_is_not_a_duplicate(self):
        first = R.check_return(self.route, result(PR))
        r = R.check_return(self.route, result(PR, acceptance=R.receipt_line(T1, False, CHECK, 0, 1, S1)),
                           [first["status_hash"]], trees={S1: T1})
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-ver-01", []))


class KnownBadControls(unittest.TestCase):
    """Each control passes without the gate (the result reaches its consumer) and is caught with it."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.tmp = Path(self.td.name)
        self.addCleanup(self.td.cleanup)

    def route(self, check, accept="required"):
        doc = {"schema": R.SCHEMA, "accept": accept, "plans": {"mini": {"claudeAgent": "plan-a"}}, "roles": [
            {"role": "lead", "who": "thread:t-lead", "allowed_plans": ["plan-a"], "allowed_machines": ["mini"],
             "consumer": {"who": "thread:t-int", "check": "gh pr checks"}, "ongoing": "own",
             "resume": "return from thread:t-impl-01"},
            {"role": "implementer", "who": "thread:t-impl-01", "allowed_plans": ["plan-a"],
             "allowed_machines": ["mini"], "consumer": {"who": "thread:t-ci", "check": check}, "ongoing": "build",
             "resume": {"kind": "room_go", "host": "mini"}}]}
        p = self.tmp / f"route-{accept}.json"
        p.write_text(json.dumps(doc))
        return p

    def cli(self, *args, cwd=None, path_bin=False):
        env = clean_env(TMPDIR=str(self.tmp))  # quiet-pass keeps a FAIL log; keep it in the test's own dir
        if path_bin:
            env["PATH"] = f"{ROOT / 'bin'}{os.pathsep}{env.get('PATH', '')}"
        return inproc.run([str(CLI), *map(str, args)], text=True, cwd=cwd, env=env)

    def returned(self, route, repo, sha, acceptance=None):
        ret = result({"kind": "commit", "repo": "example/os", "sha": sha})
        if acceptance is not None:
            ret["acceptance"] = acceptance
        p = self.tmp / "return.json"
        p.write_text(json.dumps(ret))
        r = self.cli("return", route, p, "--repo", repo)
        self.assertIn(r.returncode, (0, 1), r.stderr)
        return json.loads(r.stdout)

    def test_a_runtime_sync_omission_and_c_stale_receipt(self):
        repo = self.tmp / "os"
        for d in ("bin", "tools"):
            shutil.copytree(ROOT / d, repo / d, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (repo / ".gitignore").write_text("__pycache__/\n")
        git(repo, "init", "-q")
        commit_all(repo, "base")
        gated, open_ = self.route(RS_TEST), self.route(RS_TEST, "off")
        base = self.cli("accept", gated, "--role", "implementer", "--repo", repo)
        self.assertEqual(base.returncode, 0, base.stdout + base.stderr)
        old_receipt = base.stdout.strip()
        (repo / "bin" / "siso-x").write_text(SISO_X)
        (repo / "bin" / "siso-x").chmod(0o755)
        dirty = self.cli("accept", gated, "--role", "implementer", "--repo", repo)
        self.assertEqual(dirty.returncode, 1)
        self.assertIn("dirty=1", dirty.stdout)
        head = commit_all(repo, "add siso-x without a runtime-sync entry")
        # (a) The 13 Dec omission: runtime-sync derives its set from bin/ (#174), so the new tools-backed siso-x is
        # managed and the consumer check stays green. Red checks are covered by control (b) and the rework replays.
        new = self.cli("accept", gated, "--role", "implementer", "--repo", repo)
        self.assertEqual(new.returncode, 0, new.stdout + new.stderr)
        self.assertEqual(len(new.stdout.splitlines()), 1)
        self.assertRegex(new.stdout, r"^ACCEPT tree=[0-9a-f]{40} dirty=0 check=[0-9a-f]{64} exit=0 secs=")
        # Without the gate the result reaches its consumer unproven; with it, it needs a receipt for this head.
        self.assertEqual(self.returned(open_, repo, head)["recipient"], "thread:t-ci")
        r = self.returned(gated, repo, head)
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-impl-01", ["NO_ACCEPTANCE"]))
        r = self.returned(gated, repo, head, new.stdout.strip())
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-ci", []))
        # (c) The green receipt from the older tree does not cover the new head.
        r = self.returned(gated, repo, head, old_receipt)
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-impl-01", ["STALE_PROOF"]))

    def test_b_scout_payload_with_direction_down(self):
        repo = self.tmp / "scout"
        repo.mkdir()
        payload = {"schema": "siso-leverage-scout/1", "scout_id": "SCOUT-901", "scout": "fixture-scout",
                   "domain": "ci-speed", "at": "2026-12-13T05:00:00Z", "summary": "sanitized fixture",
                   "benchmarks": [{"id": "BM-FIXTURE-WALL", "title": "CI wall time fixture", "unit": "s",
                                   "direction": "down", "baseline": 120, "current": 60, "physics_ceiling": 6,
                                   "evidence": "[MEASURED] fixture", "proof_at": "2026-12-13"}]}
        (repo / "return.json").write_text(json.dumps(payload))
        git(repo, "init", "-q")
        head = commit_all(repo, "scout return")
        gated, open_ = self.route(INGEST), self.route(INGEST, "off")
        self.assertEqual(self.returned(open_, repo, head)["recipient"], "thread:t-ci")
        bad = self.cli("accept", gated, "--role", "implementer", "--repo", repo, path_bin=True)
        self.assertEqual(bad.returncode, 1, bad.stdout + bad.stderr)
        self.assertIn("direction 'down'", bad.stderr)
        r = self.returned(gated, repo, head, bad.stdout.strip())
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-impl-01", ["CHECK_FAILED"]))
        payload["benchmarks"][0]["direction"] = "lower_is_better"
        (repo / "return.json").write_text(json.dumps(payload))
        fixed = commit_all(repo, "fix direction")
        ok = self.cli("accept", gated, "--role", "implementer", "--repo", repo, path_bin=True)
        self.assertEqual(ok.returncode, 0, ok.stdout + ok.stderr)
        r = self.returned(gated, repo, fixed, ok.stdout.strip())
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-ci", []))
        self.assertFalse((repo / ".atlas-empty").exists(), "the dry run wrote nothing")

    def test_symlinked_cli_accepts_from_unrelated_cwd_without_pythonpath(self):
        repo = self.tmp / "r"
        repo.mkdir()
        (repo / "ok.txt").write_text("ok\n")
        git(repo, "init", "-q")
        commit_all(repo, "one")
        link = self.tmp / "bin" / "siso-route"
        link.parent.mkdir()
        link.symlink_to(CLI)
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        route = self.route("grep -q ok ok.txt")
        r = subprocess.run([str(link), "accept", str(route), "--role", "implementer", "--repo", str(repo)],
                           capture_output=True, text=True, cwd=elsewhere, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(R.parse_receipt(r.stdout.strip())["tree"], git(repo, "rev-parse", "HEAD^{tree}"))
        r = subprocess.run([str(link), "simulate", str(FX / "rework-2026-12-13.json")], capture_output=True,
                           text=True, cwd=elsewhere, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("route    0 rework cycles", r.stdout)

    def test_accept_needs_one_record_and_a_consumer_check(self):
        route = self.route("true")
        doc = json.loads(route.read_text())
        doc["roles"][1].pop("consumer")
        route.write_text(json.dumps(doc))
        r = self.cli("accept", route, "--role", "implementer", "--repo", ROOT)
        self.assertEqual(r.returncode, 2)
        self.assertIn("NO_CONSUMER", r.stderr)
        self.assertEqual(self.cli("accept", route, "--role", "verifier", "--repo", ROOT).returncode, 2)


class Replay(unittest.TestCase):
    def setUp(self):
        self.scn = load("rework-2026-12-13.json")

    def test_five_rework_cases_before_and_after(self):
        b, a = R.simulate(self.scn, False), R.simulate(self.scn, True)
        self.assertEqual(len(self.scn["faults"]), 5)
        self.assertEqual((b["rework_cycles"], b["rework_min_est"], b["caught_at_worker"]), (5, [150, 300], 0))
        self.assertEqual((a["rework_cycles"], a["rework_min_est"], a["caught_at_worker"]), (0, [5, 25], 5))
        self.assertEqual(a["messages_to_lead"], 0)
        self.assertTrue(all(x["to"] == "thread:t-impl-01" and x["codes"] == ["CHECK_FAILED"] for x in a["trail"]))

    def test_after_numbers_come_from_the_checker(self):
        scn = copy.deepcopy(self.scn)
        ev = next(e for e in scn["events"] if e["id"] == "C3-pr160")
        ev["return"]["acceptance"] = ev["return"]["acceptance"].replace("exit=1", "exit=0")
        a = R.simulate(scn, True)
        self.assertEqual((a["rework_cycles"], a["caught_at_worker"], a["violations_reaching_acceptance"]), (0, 4, 1))

    def test_estimates_are_labelled(self):
        r = subprocess.run([str(CLI), "simulate", str(FX / "rework-2026-12-13.json")], capture_output=True,
                           text=True, env=clean_env())
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("baseline 5 rework cycles · est 150-300 min (estimate)", r.stdout)
        self.assertIn("route    0 rework cycles · est 5-25 min (estimate) · 5 of 5 caught at the worker", r.stdout)


class ModelPolicy(unittest.TestCase):
    def setUp(self):
        self.route = load("route-clean.json")
        self.route["accept"] = "off"
        self.route["plans"]["mini"].update({"codex": "plan:codex", "neonOne": "plan-neon"})
        who(self.route, "implementer")["allowed_plans"] = ["plan-a", "plan:codex", "plan-neon"]
        self.cases = load("model-policy-2026-12-13.json")["cases"]

    def apply(self, case):
        doc = copy.deepcopy(self.route)
        if "model_policy" in case:
            doc["model_policy"] = case["model_policy"]
        impl = who(doc, "implementer")
        impl["planned"] = case["planned"]
        impl["executed"] = None
        return doc, impl

    def test_names(self):
        for name, want in (("gpt-6.2-sol", "deny"), ("gpt-6.1-sol", "deny"), ("Sol 6.2", "deny"), ("gpt-6-sol", "deny"),
                           ("gpt-6.3-sol", "deny"), ("gpt-6.3-astra", "allow"), ("claude-opus-5-5", "allow"),
                           ("gemini-4-neon", "allow"), ("console-6.1", "allow"), ("Sol-family", "deny"),
                           ("inherit", "unknown"), (None, "unknown"), ("", "unknown"), (7, "unknown")):
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name)[0], want)

    # The owner's later direction: "Sol should not be used", any version. A newer Sol is the regression to catch.
    NEWER_SOL = ("gpt-6.3-sol", "gpt-6.3-sol-preview", "gpt-7-sol", "gpt-6.4-sol-mini", "Sol", "SOL", "sol",
                 "Sol 9", "gpt_6.4_sol", "gpt.6.5.sol", "GPT-6.3-SOL", "gpt6.3sol", "sol-family", "  Sol  ")

    def test_every_sol_is_denied_and_family_names_stay_precise(self):
        for name in self.NEWER_SOL:
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name)[0], "deny")
        for name in ("gpt-6.3-solar", "solar", "console-6.1", "isolate-1", "resolver-7", "gpt-6.3-astra",
                     "claude-fable-5-2", "gpt-5.4"):
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name)[0], "allow")

    def test_governed_floors(self):
        for name, want in (("gpt-6.2-astra", "deny"), ("gpt-6.3-astra", "allow"), ("gpt-6.4-astra", "allow"),
                           ("gpt-6.3-astra-2026-11-01", "allow"), ("astra", "unknown"),
                           ("claude-opus-4-1", "deny"), ("claude-opus-4-1-20250805", "deny"),
                           ("claude-3-5-sonnet-20241022", "deny"), ("claude-sonnet-4-5", "deny"),
                           ("claude-sonnet-5-5", "allow"), ("claude-haiku-5-5", "allow"), ("claude-opus-5-5[1m]", "allow"),
                           ("opus", "unknown"), ("claude", "unknown"), ("claude-2.1", "deny"),
                           ("gemini-3-neon", "deny"), ("gemini-4-neon", "allow"), ("neon", "unknown")):
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name)[0], want)

    # Every model T3 on the Mini started a thread on in December 2026 and we still use. None may be refused.
    IN_USE = ("claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-5", "claude-sonnet-5-6", "claude-haiku-5-5", "claude-fable-5-2",
              "claude-opus-5-6[1m]", "gpt-6.3-astra", "gpt-6-luna", "gemini-4-neon", "gemini-4-neon-high", "gemini-4-neon-xhigh",
              "gemini-helium", "gemini-helium-high", "gemini-4-hydrogen", "gemini-4-hydrogen-tiered-high", "gemini-4-carbon",
              "gemini-pro-orchestrator-neon")

    def test_a_launch_is_refused_on_any_name_nobody_knows_and_on_no_model_we_use(self):
        for name in self.IN_USE:
            with self.subTest(name):
                self.assertIsNone(R.launch_refusal(name))
                self.assertIsNone(R.launch_refusal(name, helper=True))
                self.assertEqual(R.model_verdict(name, governed=True)[0], "allow")
        for name in ("gpt-5.5", "gpt-5.6-luna", "gpt-6.1-terra", "gemini-3.5-flash", "o4-mini", "grok-5", "claude-opus-4-7", "gpt-6.2-astra",
                     "gpt-6.3-sol", "claude-gpt-5-6-terra-high", "claude-gpt-5-6-luna-medium", "claude-minimax-m3[1m]", "best", "opusplan"):
            with self.subTest(name):
                self.assertTrue(R.launch_refusal(name))
                self.assertTrue(R.launch_refusal(name, helper=True))

    def test_an_alias_is_fine_for_a_helper_and_not_for_a_launch_of_its_own(self):
        for name in ("opus", "sonnet", "haiku", "fable", "Opus", "opus[1m]", "inherit", "", None):
            with self.subTest(name):
                self.assertIsNone(R.launch_refusal(name, helper=True))
                self.assertTrue(R.launch_refusal(name))

    def test_newer_sol_is_denied_on_preflight_runtime_self_report_and_fallback(self):
        for name in self.NEWER_SOL:
            with self.subTest(name):
                doc, impl = self.apply({"planned": {"provider": "codex", "model": name}})
                self.assertEqual(R.check_route(doc)["codes"], ["WRONG_MODEL"])
                doc, impl = self.apply({"planned": {"provider": "codex", "model": "gpt-6.3-astra"}})
                for ex in ({"model": name}, {"reported_model": name},
                           {"model": "gpt-6.3-astra", "fallback_models": [name]}):
                    r = R.check_return(doc, result(PR, executed={"machine": "mini", "provider_instance": "codex", **ex}))
                    self.assertEqual((r["model_verdict"], r["codes"], r["recipient"]),
                                     ("deny", ["WRONG_MODEL"], "thread:t-lead-01"), ex)

    def test_installed_cli_denies_newer_sol_from_an_unrelated_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            link = Path(td) / "bin" / "siso-route"
            link.parent.mkdir()
            link.symlink_to(CLI)
            elsewhere = Path(td) / "elsewhere"
            elsewhere.mkdir()
            for name, rc, policy in (("gpt-6.3-sol", 1, "governed"), ("gpt-6.3-sol-preview", 1, "governed"),
                                     ("SOL", 1, "governed"), ("gpt-6.2-astra", 1, "governed"),
                                     ("gpt-6.3-astra", 0, "governed"), ("opus", 3, "governed"),
                                     ("unclassified-synthetic-model", 3, "governed"),
                                     ("unclassified-synthetic-model", 0, "open"), ("gpt-6.3-sol", 1, "open")):
                doc, _ = self.apply({"planned": {"provider": "codex", "model": name}, "model_policy": policy})
                (elsewhere / "route.json").write_text(json.dumps(doc))
                r = subprocess.run([str(link), "check", "route.json"], capture_output=True, text=True, cwd=elsewhere,
                                   env=clean_env())
                self.assertEqual(r.returncode, rc, name + r.stdout + r.stderr)

    def test_fixture_cases_on_preflight_and_return(self):
        code = {"deny": "WRONG_MODEL", "unknown": "MODEL_UNKNOWN"}
        for case in self.cases:
            with self.subTest(case["id"]):
                doc, impl = self.apply(case)
                if case.get("stage") == "planned":
                    got = R.check_route(doc)["codes"]
                    self.assertEqual(got, [code[case["want"]]] if case["want"] in code else [])
                    continue
                self.assertEqual(R.check_route(doc)["codes"], [], "the planned model is allowed")
                r = R.check_return(doc, result(PR, executed=case["executed"]))
                self.assertEqual(r["model_verdict"], case["want"])
                if case["want"] == "allow":
                    self.assertEqual((r["recipient"], r["codes"]), ("thread:t-ver-01", []))
                else:
                    self.assertEqual((r["recipient"], r["codes"], r["violation"]),
                                     ("thread:t-lead-01", [code[case["want"]]], True))

    def test_governed_routes_hold_an_unknown_family_and_open_routes_still_pass_it(self):
        # In one repo, a governed route allowed an unknown model that the host denied.
        # Governed routes hold unknown models. Open routes still allow them.
        self.assertEqual(self.route["model_policy"], "governed", "the reference route is governed")
        for name in ("unclassified-synthetic-model", "gpt-6.3-solar", "gpt-5.4", "console-6.1", "llama-4-70b"):
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name, governed=True)[0], "unknown")
                self.assertEqual(R.model_verdict(name)[0], "allow")
        for name, want in (("gpt-6.3-astra", "allow"), ("claude-opus-5-5", "allow"), ("claude-fable-5-2", "allow"),
                           ("gemini-4-neon", "allow"), ("gpt-6.3-sol", "deny"), ("gpt-6.2-astra", "deny"),
                           ("inherit", "unknown"), ("opus", "unknown")):
            with self.subTest(name):
                self.assertEqual(R.model_verdict(name, governed=True)[0], want)
        for policy, codes, verdict, to in (("governed", ["MODEL_UNKNOWN"], "unknown", "thread:t-lead-01"),
                                           ("open", [], "allow", "thread:t-ver-01")):
            with self.subTest(policy):
                doc, _ = self.apply({"planned": {"provider": "codex", "model": "unclassified-synthetic-model"},
                                     "model_policy": policy})
                self.assertEqual(R.check_route(doc)["codes"], codes)
                doc, _ = self.apply({"planned": {"provider": "codex", "model": "gpt-6.3-astra"}, "model_policy": policy})
                r = R.check_return(doc, result(PR, executed={"machine": "mini", "provider_instance": "codex",
                                                             "model": "unclassified-synthetic-model"}))
                self.assertEqual((r["model_verdict"], r["codes"], r["recipient"]), (verdict, codes, to))
        doc = copy.deepcopy(self.route)
        del doc["model_policy"]
        self.assertEqual(R.load_route(doc)["governed"], False, "a route that says nothing stays open")
        for bad in ("Governed", "strict", None, 1):
            doc["model_policy"] = bad
            with self.subTest(bad), self.assertRaises(R.RouteError):
                R.check_route(doc)

    def test_wrong_model_next_action_names_the_current_policy(self):
        doc, _ = self.apply({"planned": {"provider": "codex", "model": "gpt-6.3-astra"}})
        r = R.check_return(doc, result(PR, executed={"machine": "mini", "provider_instance": "codex",
                                                     "model": "gpt-6.3-sol"}))
        self.assertIn("never Sol", r["next_action"])
        for floor in ("Astra 6.3", "Neon 4", "Opus 5.5", "Sonnet 5.5", "Haiku 5.5"):
            self.assertIn(floor, r["next_action"])
        self.assertNotIn("6.2 or older", r["next_action"])

    def test_lead_opus_and_worker_neon_stay_allowed(self):
        for cid in ("lead-opus", "worker-neon"):
            case = next(c for c in self.cases if c["id"] == cid)
            doc, impl = self.apply(case)
            impl["executed"] = case["executed"]
            self.assertEqual(R.check_route(doc)["codes"], [], cid)

    def test_fallback_to_a_denied_model_is_denied_and_says_so(self):
        case = next(c for c in self.cases if c["id"] == "fallback-astra-to-sol")
        doc, _ = self.apply(case)
        r = R.check_return(doc, result(PR, executed=case["executed"]))
        self.assertEqual(r["codes"], ["WRONG_MODEL"])
        self.assertIn("fallback from gpt-6.3-astra", r["findings"][0]["msg"])
        self.assertIn("allowed model", r["next_action"])

    def test_a_routine_status_with_a_denied_self_report_reaches_the_lead(self):
        doc, _ = self.apply({"planned": {"provider": "codex", "model": "gpt-6.3-astra"}})
        ret = {"from": "thread:t-impl-01", "role": "implementer", "kind": "status", "status": "working",
               "executed": {"machine": "mini", "provider_instance": "codex", "reported_model": "gpt-6.2-sol"}}
        r = R.check_return(doc, ret)
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-lead-01", ["WRONG_MODEL"]))
        ret["executed"] = {"machine": "mini", "provider_instance": "codex"}
        self.assertEqual(R.check_return(doc, ret)["codes"], [], "no identity on a routine status is not a finding")

    def test_model_rides_on_the_plan_check_not_beside_it(self):
        doc, impl = self.apply(next(c for c in self.cases if c["id"] == "lead-opus"))
        impl["executed"] = {"machine": "laptop", "provider_instance": "claudeAgent", "plan": None,
                            "model": "claude-opus-5-5"}
        self.assertEqual(R.check_route(doc)["codes"], ["WRONG_PLAN"], "Opus on the other plan is a plan problem")
        impl["executed"]["model"] = "gpt-6.2-sol"
        self.assertEqual(R.check_route(doc)["codes"], ["WRONG_MODEL", "WRONG_PLAN"])

    def test_cli_exit_codes_allow_deny_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            for cid, rc in (("lead-opus", 0), ("sol-6.2-planned", 1), ("native-inherit", 3)):
                doc, _ = self.apply(next(c for c in self.cases if c["id"] == cid))
                p = Path(td) / "route.json"
                p.write_text(json.dumps(doc))
                r = subprocess.run([str(CLI), "check", str(p)], capture_output=True, text=True, env=clean_env())
                self.assertEqual(r.returncode, rc, cid + r.stdout + r.stderr)
            doc, _ = self.apply(next(c for c in self.cases if c["id"] == "no-identity-returned"))
            (Path(td) / "route.json").write_text(json.dumps(doc))
            (Path(td) / "ret.json").write_text(json.dumps(result(PR, executed={"machine": "mini",
                                                                                "provider_instance": "codex"})))
            r = subprocess.run([str(CLI), "return", str(Path(td) / "route.json"), str(Path(td) / "ret.json")],
                               capture_output=True, text=True, env=clean_env())
            self.assertEqual((r.returncode, json.loads(r.stdout)["codes"]), (3, ["MODEL_UNKNOWN"]), r.stderr)

    def test_fixtures_carry_no_private_strings(self):
        text = "".join(p.read_text() for p in FX.glob("*-2026-12-13.json")).lower()
        ours = load_overlay_json("factory/overlay/tests-siso-route.json", {"never_shown": []}, repo_root=ROOT)["never_shown"]
        for bad in ("@", "transcript", "sk-ant", *ours):
            self.assertNotIn(bad, text)


if __name__ == "__main__":
    unittest.main()
