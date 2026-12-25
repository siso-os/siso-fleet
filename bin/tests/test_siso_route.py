"""Offline tests for siso-route: owner route check, return check and the before/after replay.

Fixtures are sanitized (fake thread ids, plan-a / plan-b, fake SHAs). The 2026-12-13 provider-id mapping is
bin/tests/fixtures/route/provider-map-2026-12-13.json.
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
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import route as R  # noqa: E402
from control_plane.overlay import load_overlay_json  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

CLI = ROOT / "bin" / "siso-route"
FX = ROOT / "bin" / "tests" / "fixtures" / "route"
S1, S2 = "1" * 40, "2" * 40


def load(name):
    return json.loads((FX / name).read_text())


def who(doc, role):
    return next(r for r in doc["roles"] if r["role"] == role)


def codes(doc, **kw):
    return R.check_route(doc, **kw)["codes"]


class Base(unittest.TestCase):
    def setUp(self):
        self.route = load("route-clean.json")
        self.scn = load("scenario-2026-12-13.json")

    def ret(self, **kw):
        base = {"from": "thread:t-impl-01", "role": "implementer", "kind": "status", "status": "working"}
        return {**base, **kw}


class PlanIdentity(Base):
    def test_clean_route_is_ok(self):
        self.assertEqual(R.check_route(self.route), {"schema": R.SCHEMA, "ok": True, "findings": [], "codes": []})

    def test_fixture_is_the_13_dec_mapping(self):
        self.assertEqual(self.route["plans"], load("provider-map-2026-12-13.json")["plans"])
        self.assertEqual(self.scn["route"]["plans"], self.route["plans"])

    def test_same_instance_id_is_a_different_plan_per_machine(self):
        impl = who(self.route, "implementer")
        for machine, inst, bad in (("mini", "claudeAgent", False), ("laptop", "claudeAgent", True),
                                   ("laptop", "claudeOne", False), ("mini", "claudeTwo", True)):
            with self.subTest(machine=machine, inst=inst):
                impl["executed"] = {"machine": machine, "provider_instance": inst, "plan": None}
                self.assertEqual("WRONG_PLAN" in codes(self.route), bad)

    def test_bare_provider_instance_in_allowed_plans_is_bad_input(self):
        who(self.route, "lead")["allowed_plans"] = ["claudeAgent"]
        with self.assertRaises(R.RouteError) as e:
            R.check_route(self.route)
        self.assertIn("providerInstanceId", str(e.exception))

    def test_claimed_plan_contradicting_the_map_is_wrong_plan(self):
        who(self.route, "lead")["executed"] = {"machine": "laptop", "provider_instance": "claudeAgent",
                                               "plan": "plan-a"}
        f = [x for x in R.check_route(self.route)["findings"] if x["code"] == "WRONG_PLAN"]
        self.assertTrue(any("but claudeAgent on laptop is plan-b" in x["msg"] for x in f), f)

    def test_unknown_instance_stays_null_not_guessed(self):
        who(self.route, "lead")["executed"] = {"machine": "laptop", "provider_instance": "claudeNew", "plan": None}
        self.assertEqual(codes(self.route), ["PLAN_UNKNOWN"])
        self.assertIsNone(R.resolve_plan(self.route["plans"], "laptop", "claudeNew"))

    def test_an_account_the_map_does_not_list_is_held_whatever_it_claims(self):
        lead = who(self.route, "lead")
        lead["executed"] = {"machine": "laptop", "provider_instance": "claudeNew", "plan": lead["allowed_plans"][0]}
        [f] = R.check_route(self.route)["findings"]
        self.assertEqual(f["code"], "PLAN_UNKNOWN")
        self.assertIn("claudeNew on laptop is not in this route's plan map", f["msg"])
        self.assertIn("use claudeOne", f["msg"])

    def test_wrong_plan_names_the_right_instance_on_that_machine(self):
        who(self.route, "lead")["executed"] = {"machine": "laptop", "provider_instance": "claudeAgent", "plan": None}
        f = next(x for x in R.check_route(self.route)["findings"] if x["code"] == "WRONG_PLAN")
        self.assertEqual(f["fix_instance"], "claudeOne")

    def test_wrong_machine(self):
        who(self.route, "integration")["executed"] = {"machine": "mini", "provider_instance": "claudeAgent"}
        self.assertEqual(codes(self.route), ["WRONG_MACHINE"])


class Roles(Base):
    def test_verifier_listed_as_integration_owner(self):
        who(self.route, "integration")["who"] = "thread:t-ver-01"
        self.assertIn("ROLE_CONFUSION", codes(self.route))

    def test_record_naming_verifier_as_integration_owner(self):
        who(self.route, "lead")["integration_owner"] = "thread:t-ver-01"
        self.assertEqual(codes(self.route), ["ROLE_CONFUSION"])

    def test_verifier_claiming_integration_on_return(self):
        r = R.check_return(self.route, {"from": "thread:t-ver-01", "role": "verifier", "kind": "result",
                                        "status": "verified", "claims_integration": True,
                                        "artifact": {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S1}})
        self.assertEqual((r["codes"], r["recipient"]), (["ROLE_CONFUSION"], "thread:t-int-01"))


class Handoffs(Base):
    def art(self, a):
        lead = who(self.route, "lead")
        lead["artifact"] = a
        return codes(self.route)

    def test_immutable_both_machine_pointers_pass(self):
        for a in ({"kind": "commit", "repo": "example/app", "sha": S1},
                  {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S1},
                  {"kind": "file", "path": "docs/handoff.md", "sha256": "b" * 64,
                   "git": {"repo": "example/app", "commit": S1}}):
            with self.subTest(a=a):
                self.assertEqual(self.art(a), [])

    def test_one_machine_or_mutable_pointers_fail(self):
        for a in ({"kind": "file", "path": "/Users/user/SISO_Workspace/_data/scratch/h.md", "sha256": "b" * 64,
                   "git": {"repo": "example/app", "commit": S1}},
                  {"kind": "file", "path": "/tmp/h.md", "sha256": "b" * 64},
                  {"kind": "file", "path": "/home/user/notes/h.md", "sha256": "b" * 64},
                  {"kind": "file", "path": "docs/h.md"},
                  {"kind": "commit", "repo": "/home/user/Projects/app", "sha": S1},
                  {"kind": "commit", "repo": "example/app", "sha": "1111111"},
                  {"kind": "pr_head", "repo": "example/app", "sha": "main"},
                  {"kind": "url", "path": "x"}):
            with self.subTest(a=a):
                self.assertEqual(self.art(a), ["LOCAL_ONLY_HANDOFF"])

    def test_declared_both_machine_root(self):
        self.route["shared_roots"] = ["/srv/shared/"]
        self.assertEqual(self.art({"kind": "file", "path": "/srv/shared/h.md", "sha256": "b" * 64}), [])
        self.route["shared_roots"] = ["/tmp/"]
        with self.assertRaises(R.RouteError):
            R.check_route(self.route)

    def test_stale_proof(self):
        pr = {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S1}
        lead = who(self.route, "lead")
        for art, proof in (({**pr}, {"sha": S2}),
                           ({**pr, "observed_head": S2}, {"sha": S1}),
                           ({**pr, "at": "2026-12-13T10:00:00Z"}, {"sha": S1, "at": "2026-12-13T09:00:00Z"})):
            with self.subTest(art=art, proof=proof):
                lead["artifact"], lead["proof"] = art, proof
                self.assertEqual(codes(self.route), ["STALE_PROOF"])
        lead["artifact"], lead["proof"] = {**pr, "at": "2026-12-13T09:00:00Z"}, {"sha": S1, "at": "2026-12-13T10:00:00Z"}
        self.assertEqual(codes(self.route), [])


class Parking(Base):
    def rooms(self, mini, laptop):
        self.route["rooms"] = {"mini": {"verdict": mini}, "laptop": {"verdict": laptop}}
        return R.check_route(self.route)

    def test_parked_on_mini_floor_while_laptop_has_room(self):
        r = self.rooms("wait", "available")
        f = [x for x in r["findings"] if x["code"] == "PARKED_WITH_CAPACITY"]
        self.assertEqual({x["who"] for x in f}, {"thread:t-lead-01", "thread:t-impl-01"})
        self.assertTrue(all(x["alternative"] == "laptop" and x["alternative_instance"] == "claudeOne" for x in f))
        self.assertIn("run it on laptop via claudeOne (plan-a)", f[0]["msg"])

    def test_no_alternative_means_no_finding(self):
        for mini, laptop in (("wait", "wait"), ("wait", "unknown"), ("defer", "defer"), ("unknown", "wait")):
            with self.subTest(mini=mini, laptop=laptop):
                self.assertNotIn("PARKED_WITH_CAPACITY", self.rooms(mini, laptop)["codes"])

    def test_laptop_wait_moves_only_roles_allowed_on_the_mini(self):
        f = [x for x in self.rooms("available", "wait")["findings"] if x["code"] == "PARKED_WITH_CAPACITY"]
        # integration and consumer are pinned to the laptop; only the verifier may move.
        self.assertEqual([(x["who"], x["alternative"], x["alternative_instance"]) for x in f],
                         [("thread:t-ver-01", "mini", "claudeAgent")])

    def test_pinned_machine_is_not_parked(self):
        for r in self.route["roles"]:
            r["allowed_machines"] = [r["machine"]]
        self.assertNotIn("PARKED_WITH_CAPACITY", self.rooms("wait", "available")["codes"])

    def test_room_override_from_siso_room_snapshot(self):
        r = R.check_route(self.route, {"mini": {"host": "mini", "verdict": "wait", "reasons": ["disk"]}})
        self.assertIn("PARKED_WITH_CAPACITY", r["codes"])


class Resume(Base):
    def test_vague_or_missing(self):
        for ev in (None, "", "later", "soon", "when ready", "TBD", "after lunch maybe", {"kind": "pr_ci", "pr": 3},
                   {"kind": "whenever"}):
            with self.subTest(ev=ev):
                who(self.route, "lead")["resume"] = ev
                self.assertEqual(codes(self.route), ["NO_RESUME"])

    def test_precise_forms(self):
        for ev in ("PR #12 CI conclusion on " + S1, "siso-room go on host laptop", "siso-room go on mini",
                   "return from thread:t-x", "at 2026-12-13T10:00Z", {"kind": "pr_merged", "pr": 12}):
            with self.subTest(ev=ev):
                self.assertIsNotNone(R.parse_resume(ev))

    def test_done_record_needs_no_resume(self):
        lead = who(self.route, "lead")
        lead.update(state="done", resume=None, artifact={"kind": "commit", "repo": "example/app", "sha": S1})
        self.assertEqual(codes(self.route), [])

    def test_missing_consumer(self):
        who(self.route, "implementer")["consumer"] = {"who": "thread:t-ver-01"}
        self.assertEqual(codes(self.route), ["NO_CONSUMER"])


class Returns(Base):
    def test_every_return_has_one_action_and_one_recipient(self):
        seen = []
        for ev in self.scn["events"]:
            if ev["type"] != "return":
                continue
            r = R.check_return(self.route, ev["return"], seen)
            seen.append(r["status_hash"])
            self.assertIsInstance(r["recipient"], str, ev["id"])
            self.assertTrue(r["recipient"] and r["next_action"], ev["id"])

    def test_routine_status_is_dropped_back_to_sender(self):
        r = R.check_return(self.route, self.ret())
        self.assertEqual((r["forward"], r["recipient"], r["codes"]), (False, "thread:t-impl-01", []))
        self.assertIn("siso-room go on mini", r["next_action"])

    def test_duplicate_is_dropped(self):
        first = R.check_return(self.route, self.ret(kind="failure", status="build-red"))
        self.assertTrue(first["forward"])
        again = R.check_return(self.route, self.ret(kind="failure", status="build-red"), [first["status_hash"]])
        self.assertEqual((again["forward"], again["codes"]), (False, ["DUPLICATE"]))

    def test_failures_and_decisions_go_to_the_lead(self):
        for kind in ("failure", "decision"):
            r = R.check_return(self.route, self.ret(kind=kind, status="x-1"))
            self.assertEqual((r["forward"], r["recipient"]), (True, "thread:t-lead-01"))

    def test_clean_result_goes_to_its_consumer_not_the_lead(self):
        art = {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S1}
        r = R.check_return(self.route, self.ret(kind="result", status="ready", artifact=art))
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-impl-01", ["NO_ACCEPTANCE"]))
        receipt = R.receipt_line("e" * 40, False, "npm test -- --filter wk-042", 0, 1.0, S1)
        r = R.check_return(self.route, self.ret(kind="result", status="ready", artifact=art, acceptance=receipt))
        self.assertEqual((r["recipient"], r["violation"]), ("thread:t-ver-01", False))
        self.assertIn("npm test -- --filter wk-042", r["next_action"])

    def test_scratch_result_bounces_to_sender(self):
        r = R.check_return(self.route, self.ret(kind="result", status="ready", artifact={
            "kind": "file", "path": "/Users/user/SISO_Workspace/_data/scratch/h.md", "sha256": "a" * 64}))
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-impl-01", ["LOCAL_ONLY_HANDOFF"]))

    def test_stale_verifier_result_goes_back_to_verifier(self):
        r = R.check_return(self.route, {"from": "thread:t-ver-01", "role": "verifier", "kind": "result",
                                        "status": "verified", "proof": {"sha": S1},
                                        "artifact": {"kind": "pr_head", "repo": "example/app", "pr": 12, "sha": S2}})
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-ver-01", ["STALE_PROOF"]))

    def test_quota_fallback_return_is_wrong_plan_to_lead(self):
        r = R.check_return(self.route, self.ret(executed={"machine": "mini", "provider_instance": "claudeTwo"}))
        self.assertEqual((r["recipient"], r["codes"]), ("thread:t-lead-01", ["WRONG_PLAN"]))
        self.assertIn("claudeAgent on mini", r["next_action"])

    def test_moved_head_without_proof_and_missing_check_cannot_slip_through(self):
        art = {"kind": "commit", "repo": "example/app", "sha": S1, "observed_head": S2}
        ret = self.ret(kind="result", artifact=art)
        self.assertEqual(R.check_return(self.route, ret)["codes"], ["STALE_PROOF"])
        del art["observed_head"]
        who(self.route, "implementer")["consumer"].pop("check")
        self.assertEqual(R.check_return(self.route, ret)["codes"], ["NO_CONSUMER"])

    def test_repeat_on_a_new_assignment_or_changed_consumer_is_not_a_duplicate(self):
        ret = self.ret(kind="failure", status="red", work_id="a")
        seen = [R.check_return(self.route, ret)["status_hash"]]
        self.assertTrue(R.check_return(self.route, {**ret, "work_id": "b"}, seen)["forward"])
        ret = self.ret(kind="result", artifact={"kind": "commit", "repo": "example/app", "sha": S1})
        seen = [R.check_return(self.route, ret)["status_hash"]]
        who(self.route, "implementer")["consumer"]["who"] = "alternate"
        self.assertTrue(R.check_return(self.route, ret, seen)["forward"])

    def test_reworded_result_same_attempt_and_head_is_quiet(self):
        ret = self.ret(kind="result", work_id="a", attempt=2, detail="built",
                       artifact={"kind": "commit", "repo": "example/app", "sha": S1})
        seen = [R.check_return(self.route, ret)["status_hash"]]
        self.assertFalse(R.check_return(self.route, {**ret, "detail": "ready"}, seen)["forward"])
        self.assertTrue(R.check_return(self.route, {**ret, "attempt": 3}, seen)["forward"])

    def test_verifier_cannot_borrow_proof_from_prior_run(self):
        who(self.route, "verifier")["proof"] = {"sha": S1}
        ret = self.ret(kind="result", role="verifier", artifact={"kind": "commit", "repo": "example/app", "sha": S1})
        ret["from"] = who(self.route, "verifier")["who"]
        for patch in ({}, {"proof": {}}, {"proof": None}):
            self.assertEqual(R.check_return(self.route, {**ret, **patch})["codes"], ["NO_PROOF"])

    def test_only_preassigned_repairs_bypass_lead_once(self):
        rec = who(self.route, "implementer")
        rec["repair_owner"] = rec["who"]
        ret = self.ret(kind="failure", status="test_failed", work_id="abc", attempt=1)
        self.assertFalse(R.check_return(self.route, ret)["forward"])
        for bad in (dict(attempt=2), dict(attempt=True), dict(attempt=0), dict(status="permission"),
                    dict(kind="decision"), dict(work_id=None)):
            self.assertEqual(R.check_return(self.route, {**ret, **bad})["recipient"], "thread:t-lead-01")
        rec["repair_owner"] = "missing"
        self.assertEqual(R.check_return(self.route, ret)["recipient"], "thread:t-lead-01")

    def test_bad_input(self):
        for ret in ({"from": "thread:nobody", "kind": "status", "status": "x"},
                    self.ret(kind="chatter"), self.ret(status="x" * 401), self.ret(status="")):
            with self.subTest(ret=ret), self.assertRaises(R.RouteError):
                R.check_return(self.route, ret)


class Measure(Base):
    def test_before_after_numbers(self):
        b, a = R.simulate(self.scn, False), R.simulate(self.scn, True)
        self.assertEqual((b["accepted_at_min"], b["messages_routed"], b["violations_reaching_acceptance"]), (448, 12, 1))
        self.assertEqual((a["accepted_at_min"], a["messages_routed"], a["violations_reaching_acceptance"]), (173, 8, 0))
        self.assertEqual(a["messages_to_lead"], 3)
        self.assertEqual(sum(1 for x in a["trail"] if "DUPLICATE" in x.get("codes", [])), 2)

    def test_after_numbers_come_from_the_checker(self):
        # Hide the moved head: the checker cannot see the stale proof, so the fault escapes in the replay too.
        scn = copy.deepcopy(self.scn)
        ev = next(e for e in scn["events"] if e["id"] == "E08-stale-proof")
        del ev["return"]["artifact"]["observed_head"]
        a = R.simulate(scn, True)
        self.assertEqual(a["violations_reaching_acceptance"], 1)
        self.assertIsNone(next(f for f in a["faults"] if f["code"] == "STALE_PROOF")["caught_at"])

    def test_fixtures_carry_no_private_strings(self):
        text = "".join(p.read_text() for p in FX.glob("*.json")).lower()
        ours = load_overlay_json("factory/overlay/tests-siso-route.json", {"never_shown": []}, repo_root=ROOT)["never_shown"]
        for bad in ("@", "transcript", "sk-ant", *ours):
            self.assertNotIn(bad, text)


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(extra)
    return env


class Cli(Base):
    def run_cli(self, *args, exe=CLI, cwd=None, start=False):
        cmd = [str(exe), *map(str, args)]
        if start:
            return subprocess.run(cmd, capture_output=True, text=True, cwd=cwd, env=clean_env())
        return inproc.run(cmd, text=True, cwd=cwd, env=clean_env())

    def test_portable_cli_without_coverage_or_seat_route(self):
        with tempfile.TemporaryDirectory() as td:
            exe = Path(td) / "bin" / CLI.name
            exe.parent.mkdir()
            shutil.copy2(CLI, exe)
            shutil.copytree(ROOT / "tools/control_plane", Path(td) / "tools/control_plane",
                            ignore=shutil.ignore_patterns("coverage.py", "__pycache__"))
            result = self.run_cli("check", FX / "route-clean.json", exe=exe, start=True)
            self.assertEqual((result.returncode, result.stdout.strip()), (0, "OK route"), result.stderr)
            result = self.run_cli("gaps", "ledger.json", "--json", exe=exe, start=True)
            self.assertEqual((result.returncode, result.stderr.strip()), (2, "siso-route gaps: coverage is not installed"))

    def test_symlinked_cli_runs_from_unrelated_cwd_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as td:
            link = Path(td) / "bin" / "siso-route"
            link.parent.mkdir()
            link.symlink_to(CLI)
            elsewhere = Path(td) / "elsewhere"
            elsewhere.mkdir()
            r = self.run_cli("check", FX / "route-clean.json", exe=link, cwd=elsewhere, start=True)
            self.assertEqual((r.returncode, r.stdout.strip()), (0, "OK route"), r.stderr)
            r = self.run_cli("simulate", FX / "scenario-2026-12-13.json", exe=link, cwd=elsewhere, start=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("baseline accepted at 448 min · 12 messages routed", r.stdout)
            self.assertIn("route    accepted at 173 min · 8 messages routed", r.stdout)

    def test_exit_codes_and_room_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            room = Path(td) / "mini.json"
            room.write_text(json.dumps({"host": "mini", "verdict": "wait", "reasons": ["disk floor"]}))
            r = self.run_cli("check", FX / "route-clean.json", "--room", f"mini={room}", "--json")
            self.assertEqual(r.returncode, 1)
            self.assertEqual(json.loads(r.stdout)["codes"], ["PARKED_WITH_CAPACITY"])
            bad = Path(td) / "bad.json"
            bad.write_text("{")
            self.assertEqual(self.run_cli("check", bad).returncode, 2)
            self.assertEqual(self.run_cli("check").returncode, 2)

    def test_return_ledger_dedupes_across_calls(self):
        with tempfile.TemporaryDirectory() as td:
            ret, ledger = Path(td) / "ret.json", Path(td) / "seen.txt"
            ret.write_text(json.dumps(self.ret(kind="failure", status="build-red", work_id="job-1", attempt=1)))
            args = ("return", FX / "route-clean.json", ret, "--seen", ledger, "--record")
            one, two = self.run_cli(*args), self.run_cli(*args)
            self.assertEqual((one.returncode, two.returncode), (0, 0), one.stderr + two.stderr)
            self.assertTrue(json.loads(one.stdout)["forward"])
            self.assertEqual(json.loads(two.stdout)["codes"], ["DUPLICATE"])
            self.assertEqual(len(ledger.read_text().split()), 1)

    def test_short_repair_budget_is_persistent_across_rewording(self):
        rec = who(self.route, "implementer")
        rec["repair_owner"] = rec["who"]
        ret = self.ret(kind="failure", status="test_failed", work_id="a", attempt=1)
        first = R.check_return(self.route, ret)
        seen = [first["status_hash"]]
        again = R.check_return(self.route, {**ret, "detail": "different"}, seen)
        self.assertEqual((again["codes"], again["forward"]), (["REPAIR_EXHAUSTED"], True))
        seen.append(again["status_hash"])
        self.assertEqual(R.check_return(self.route, ret, seen)["codes"], ["DUPLICATE"])

    def test_interrupted_consumer_and_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            ret, ledger = Path(td) / "ret.json", Path(td) / "seen.txt"
            job = self.ret(kind="failure", status="build-red")
            ret.write_text(json.dumps(job))
            args = ("return", FX / "route-clean.json", ret, "--seen", ledger)
            self.assertEqual(self.run_cli(*args, "--claim").returncode, 2)
            ret.write_text(json.dumps({**job, "attempt": 1, "work_id": "a"}))
            first = json.loads(self.run_cli(*args, "--claim").stdout)
            retry = json.loads(self.run_cli(*args, "--claim").stdout)
            self.assertEqual((retry["codes"], retry["forward"]), (["PENDING_DELIVERY"], False))
            self.assertEqual(self.run_cli(*args, "--release", first["claim_id"]).returncode, 0)
            second = json.loads(self.run_cli(*args, "--claim").stdout)
            self.assertTrue(second["forward"])
            self.assertEqual(self.run_cli(*args, "--confirm", first["claim_id"]).returncode, 2)
            self.assertEqual(self.run_cli(*args, "--confirm", second["claim_id"]).returncode, 0)
            self.assertEqual(json.loads(self.run_cli(*args, "--claim").stdout)["codes"], ["DUPLICATE"])

    def test_concurrent_claim_only_forwards_once(self):
        with tempfile.TemporaryDirectory() as td:
            ret, ledger = Path(td) / "ret.json", Path(td) / "seen.txt"
            ret.write_text(json.dumps(self.ret(kind="failure", status="build-red", work_id="job-1", attempt=1)))
            args = (str(CLI), "return", FX / "route-clean.json", ret, "--seen", ledger, "--claim")
            children = [subprocess.Popen(args, stdout=subprocess.PIPE, text=True) for _ in range(4)]
            results = [json.loads(c.communicate(timeout=15)[0]) for c in children]
            self.assertEqual(sum(result["forward"] for result in results), 1)
            self.assertEqual(len(ledger.read_text().splitlines()), 1)
            self.assertEqual(sum("PENDING_DELIVERY" in r["codes"] for r in results), 3)

    def test_runtime_sync_links_it_to_the_checkout(self):
        # runtime-sync derives its set from bin/: it links every bin/siso-* that puts tools/ on sys.path.
        self.assertRegex((ROOT / "bin" / "siso-route").read_text()[:8192], r"sys\.path\.insert\([^\n]*['\"]tools['\"]")


if __name__ == "__main__":
    unittest.main()
