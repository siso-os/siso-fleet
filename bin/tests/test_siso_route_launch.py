"""Offline tests for the siso-route launch preflight (dedupe) and the replay of the 13 Dec duplicate spawn build.

Snapshots are saved JSON in the shapes `siso-lease-plane --json list` and T3's thread list return. Nothing is probed,
launched or written; lease ids, owners and thread ids are sanitized labels.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "bin/tests")]
from control_plane import route as R  # noqa: E402
import inproc  # noqa: E402

CLI = ROOT / "bin" / "siso-route"
FX = ROOT / "bin" / "tests" / "fixtures" / "route"
OS = "sisodias/siso-omarchy"


def load(name):
    return json.loads((FX / name).read_text())


def impl(doc):
    return next(r for r in doc["roles"] if r["role"] == "implementer")


def lease(lid, owner, repo, paths, goal, left=3600):
    return {"id": lid, "owner": owner, "machine": "mini", "repo": repo, "paths": paths, "goal": goal,
            "kind": "claimed", "branch": None, "pr": None, "expires_in_s": left}


def thread(tid, title, status="running", settled=False):
    return {"threadId": tid, "title": title, "status": status, "settled": settled}


def clean_env():
    return {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}


def agents_room(host, slots=2, verdict="available"):
    """A `siso-room agents --json` reading: agent capacity, the only room a governed launch is admitted on."""
    return {"schema": "siso.agent-capacity/1", "host": host, "verdict": verdict, "slots": slots}


def ready(doc):
    """route-clean.json (governed) with a launch that only the check under test can hold: the implementer pins its
    model and both machines report agent slots."""
    impl(doc)["planned"] = {"provider": "claude", "model": "claude-opus-5-5"}
    doc["rooms"] = {"mini": agents_room("mini"), "laptop": agents_room("laptop")}
    return doc


SPAWN_GOAL = "spawn births an agent home from one spec; the kit says it is built to be improved"


class SpawnReplay(unittest.TestCase):
    """13 Dec: the same spawn command was built twice, in two repos. What the check says with what existed then, and
    once the first build declares its work."""

    def setUp(self):
        self.fx = load("launch-dedupe-2026-12-13.json")
        self.route = ready(load("route-clean.json"))
        impl(self.route)["launch"] = self.fx["launch"]

    def check(self, leases, threads, launch=None):
        doc = copy.deepcopy(self.route)
        if launch:
            impl(doc)["launch"] = launch
        return R.check_route(doc, active=R.load_active(leases, threads))

    def declared(self, **change):
        leases = copy.deepcopy(self.fx["leases_before"])
        leases["leases"].append({**self.fx["lease_declared"], **change})
        return leases

    def test_before_nothing_was_declared_so_nothing_is_flagged(self):
        r = self.check(self.fx["leases_before"], self.fx["threads_at_launch"])
        self.assertEqual(r["codes"], self.fx["want"]["before"])

    def test_after_the_first_build_declares_a_lease_the_second_launch_is_flagged(self):
        r = self.check(self.declared(), self.fx["threads_at_launch"])
        self.assertEqual(r["codes"], self.fx["want"]["after"])
        f = r["findings"][0]
        self.assertEqual((f["role"], f["owner"], f["lease"], f["shared"]),
                         ("implementer", self.fx["want"]["after_owner"], "ls-bedrock-spawn",
                          self.fx["want"]["after_shared"]))

    def test_flagged_however_either_side_was_declared(self):
        for a_paths in (self.fx["lease_declared"]["paths"], self.fx["a_files"]):
            for goal in self.fx["b_goals"]:
                with self.subTest(a=len(a_paths), goal=goal[:20]):
                    r = self.check(self.declared(paths=a_paths), self.fx["threads_at_launch"],
                                   {**self.fx["launch"], "goal": goal})
                    self.assertEqual(r["codes"], ["OVERLAPPING_LAUNCH"])

    def test_the_owner_checked_it_and_waives_it(self):
        launch = {**self.fx["launch"], "overlap_ok": [self.fx["want"]["after_owner"]]}
        self.assertEqual(self.check(self.declared(), self.fx["threads_at_launch"], launch)["codes"], [])

    def test_findings_never_echo_titles_or_goals(self):
        r = self.check(self.declared(), self.fx["threads_at_launch"])
        text = json.dumps(r)
        for private in (SPAWN_GOAL, "built to be improved", "Bedrock", "cross-repo adoption", self.fx["launch"]["goal"]):
            self.assertNotIn(private, text)
        for unshared in ("improved", "built", "says", "folder", "memory"):  # only the shared words are evidence
            self.assertNotIn(unshared, text.lower())


class LaunchCheck(unittest.TestCase):
    def setUp(self):
        self.route = ready(load("route-clean.json"))
        impl(self.route)["launch"] = {"repo": OS, "paths": ["agents/templates/lead/kind.json", "bin/siso-spawn"],
                                      "goal": "siso-spawn births an agent from one spec", "owner": "t-j3"}

    def codes(self, leases=(), threads=(), doc=None, rooms=None):
        doc = copy.deepcopy(doc or self.route)
        return R.check_route(doc, rooms, active=R.load_active({"leases": list(leases)}, {"threads": list(threads)}))

    def test_another_owners_lease_on_a_launch_path_is_a_duplicate_never_waived(self):
        for repo in (OS, "siso-os", "siso-omarchy"):
            with self.subTest(repo):
                r = self.codes([lease("ls-1", "builder-e", repo, ["agents/templates/"], "templates rework")])
                self.assertEqual(r["codes"], ["DUPLICATE_LAUNCH"])
                self.assertEqual((r["findings"][0]["owner"], r["findings"][0]["lease"]), ("builder-e", "ls-1"))
        doc = copy.deepcopy(self.route)
        impl(doc)["launch"]["overlap_ok"] = ["builder-e"]
        r = self.codes([lease("ls-1", "builder-e", OS, ["bin/siso-spawn"], "x")], doc=doc)
        self.assertEqual(r["codes"], ["DUPLICATE_LAUNCH"], "overlap_ok never waives a path another owner holds")

    def test_same_paths_in_another_repo_are_not_a_duplicate(self):
        r = self.codes([lease("ls-1", "builder-e", "sisodias/other", ["agents/templates/"], "unrelated chores")])
        self.assertEqual(r["codes"], [])

    def test_own_and_route_members_work_never_counts(self):
        same = "siso-spawn births an agent from one spec"
        r = self.codes([lease("ls-1", "t-j3", OS, ["bin/siso-spawn"], same),
                        lease("ls-2", "thread:t-lead-01", OS, ["agents/templates/"], same)],
                       [thread("t-lead-01", same), thread("t-impl-01", same), thread("t-j3", same)])
        self.assertEqual(r["codes"], [])

    def test_expired_leases_and_threads_not_working_are_ignored(self):
        same = "siso-spawn births an agent from one spec"
        r = self.codes([lease("ls-1", "builder-e", OS, ["bin/siso-spawn"], same, left=0),
                        lease("ls-2", "builder-f", OS, ["bin/siso-spawn"], same, left=-30)],
                       [thread("t-a", same, status="idle"), thread("t-b", same, status="completed"),
                        thread("t-c", same, settled=True), thread("t-d", same, status="failed")])
        self.assertEqual(r["codes"], [])

    def test_running_or_queued_thread_with_the_same_goal_overlaps(self):
        for status in ("running", "queued", "starting", "waiting"):
            with self.subTest(status):
                r = self.codes(threads=[thread("t-other", "Kit · spawn: births an agent from a spec", status)])
                self.assertEqual(r["codes"], ["OVERLAPPING_LAUNCH"])
                self.assertEqual(r["findings"][0]["owner"], "t-other")

    def test_unrelated_and_fleet_generic_work_is_not_flagged(self):
        r = self.codes([lease("ls-1", "builder-e", "sisodias/siso-world-graph", ["src/fresh.ts"],
                              "freshness and usage numbers")],
                       [thread("t-1", "Library · freshness and usage numbers"),
                        thread("t-2", "Mini One Opus · Builder 2: ACME labs advisor wave"),
                        thread("t-3", "SISO · Agent Kit and fleet efficiency")])
        self.assertEqual(r["codes"], [])
        doc = copy.deepcopy(self.route)
        impl(doc)["launch"]["goal"] = "Mini One Opus builder: ACME labs advisor wave 3"
        impl(doc)["launch"]["paths"] = ["agents/skills/"]
        r = self.codes(threads=[thread("t-2", "Mini One Opus · Builder 2: ACME labs advisor wave")], doc=doc)
        self.assertEqual(r["codes"], [], "machine, model, batch and area words alone never match")

    def test_one_shared_word_is_not_enough(self):
        r = self.codes(threads=[thread("t-1", "Spawn dashboard")])  # half of its words, but only one
        self.assertEqual(r["codes"], [])

    def test_overlap_ok_waives_only_the_named_owner(self):
        doc = copy.deepcopy(self.route)
        impl(doc)["launch"]["overlap_ok"] = ["t-a"]
        r = self.codes(threads=[thread("t-a", "spawn births agents"), thread("t-b", "births via spawn")], doc=doc)
        self.assertEqual([(f["code"], f["owner"]) for f in r["findings"]], [("OVERLAPPING_LAUNCH", "t-b")])

    def test_room_wait_on_the_launch_machine(self):
        def mine(r):  # the lead also sits on the Mini; only the launching role is judged here
            return [f["code"] for f in r["findings"] if f["role"] == "implementer"]
        doc = copy.deepcopy(self.route)
        impl(doc)["allowed_machines"] = ["mini"]
        wait = agents_room("mini", 0, "wait")
        self.assertEqual(mine(self.codes(doc=doc, rooms={"mini": wait})), ["LAUNCH_WAIT"])
        r = self.codes(rooms={"mini": wait})
        self.assertEqual(mine(r), ["LAUNCH_WAIT", "PARKED_WITH_CAPACITY"],
                         "governed: the launch is held on the Mini and pointed at the laptop's agent slots")
        self.assertEqual([f.get("alternative") for f in r["findings"] if f["code"] == "LAUNCH_WAIT"], ["laptop"])
        self.assertEqual(mine(self.codes(doc=doc)), [])

    def test_open_route_room_wait_is_unchanged(self):
        """A client's custom (open) route keeps the generic default: wait holds only when no allowed machine says go."""
        def mine(r):
            return [f["code"] for f in r["findings"] if f["role"] == "implementer"]
        doc = copy.deepcopy(self.route)
        doc["model_policy"] = "open"
        wait, go = {"host": "mini", "verdict": "wait"}, {"host": "laptop", "verdict": "available"}
        self.assertEqual(mine(self.codes(doc=doc, rooms={"mini": wait, "laptop": go})), ["PARKED_WITH_CAPACITY"],
                         "another allowed machine says go: run it there instead of waiting")
        impl(doc)["allowed_machines"] = ["mini"]
        self.assertEqual(mine(self.codes(doc=doc, rooms={"mini": wait})), ["LAUNCH_WAIT"])
        self.assertEqual(mine(self.codes(doc=doc, rooms={"mini": go})), [])

    def test_a_launch_without_snapshots_is_unchecked(self):
        r = R.check_route(copy.deepcopy(self.route))
        self.assertEqual(r["codes"], ["LAUNCH_UNCHECKED"])

    def test_routes_without_a_launch_and_finished_roles_are_unchanged(self):
        busy = [lease("ls-1", "builder-e", OS, ["**"], "everything")]
        self.assertEqual(self.codes(busy, doc=load("route-clean.json"))["codes"], [])
        self.assertEqual(R.check_route(load("route-clean.json"))["codes"], [])
        doc = copy.deepcopy(self.route)
        impl(doc)["state"] = "done"
        self.assertNotIn("DUPLICATE_LAUNCH", self.codes(busy, doc=doc)["codes"])

    def test_bad_launch_and_snapshot_input(self):
        for bad in ({"repo": "nope", "paths": ["a"], "goal": "g"}, {"repo": OS, "paths": [], "goal": "g"},
                    {"repo": OS, "paths": ["a"] * 51, "goal": "g"}, {"repo": OS, "paths": [""], "goal": "g"},
                    {"repo": OS, "paths": ["a"]}, {"repo": OS, "paths": ["a"], "goal": "g", "overlap_ok": "t-a"},
                    {"repo": OS, "paths": ["a"], "goal": "g", "owner": 7}, "bin/siso-spawn"):
            doc = copy.deepcopy(self.route)
            impl(doc)["launch"] = bad
            with self.subTest(bad), self.assertRaises(R.RouteError):
                R.check_route(doc, active=R.load_active({"leases": []}, None))
        for leases, threads in (({"leases": "x"}, None), ({"leases": [{"repo": OS}]}, None),
                                ({"leases": [{"repo": OS, "owner": "o", "paths": "bin/"}]}, None),
                                (None, {"threads": ["t-1"]}), (None, 7)):
            with self.subTest(leases=leases, threads=threads), self.assertRaises(R.RouteError):
                R.load_active(leases, threads)

    def test_launch_words_fold_plurals_and_drop_generic_words(self):
        self.assertEqual(R.launch_words(["agents/skills/siso-spawn/SKILL.md", "bin/tests/test_siso_spawn.py"],
                                        "Mini One Opus builder: spawns births 1000x"), {"spawn", "birth"})


class LaunchCli(unittest.TestCase):
    def test_installed_cli_from_an_unrelated_cwd(self):
        fx = load("launch-dedupe-2026-12-13.json")
        route = ready(load("route-clean.json"))
        impl(route)["launch"] = fx["launch"]
        leases = copy.deepcopy(fx["leases_before"])
        leases["leases"].append(fx["lease_declared"])
        with tempfile.TemporaryDirectory() as td:
            link = Path(td) / "bin" / "siso-route"
            link.parent.mkdir()
            link.symlink_to(CLI)
            here = Path(td) / "elsewhere"
            here.mkdir()
            (here / "route.json").write_text(json.dumps(route))
            (here / "leases.json").write_text(json.dumps(leases))
            (here / "before.json").write_text(json.dumps(fx["leases_before"]))
            (here / "threads.json").write_text(json.dumps(fx["threads_at_launch"]))

            def run(*args):
                p = subprocess.run([str(link), "check", "route.json", *args], capture_output=True, text=True,
                                   cwd=here, env=clean_env())
                return p.returncode, p.stdout, p.stderr

            rc, out, err = run("--leases", "leases.json", "--threads", "threads.json", "--json")
            self.assertEqual((rc, json.loads(out)["codes"]), (1, ["OVERLAPPING_LAUNCH"]), err)
            for private in (SPAWN_GOAL, "Bedrock", fx["launch"]["goal"]):
                self.assertNotIn(private, out)
            rc, out, err = run("--leases", "leases.json", "--threads", "threads.json")
            self.assertEqual(rc, 1, err)
            self.assertIn("t-bedrock-adoption", out)
            self.assertNotIn(SPAWN_GOAL, out)
            rc, out, err = run("--leases", "before.json", "--threads", "threads.json", "--json")
            self.assertEqual((rc, json.loads(out)["codes"]), (0, []), err)
            rc, out, err = run("--json")
            self.assertEqual((rc, json.loads(out)["codes"]), (1, ["LAUNCH_UNCHECKED"]), err)
            (here / "bad.json").write_text(json.dumps({"leases": "x"}))
            rc, out, err = run("--leases", "bad.json")
            self.assertEqual(rc, 2, out + err)


class GovernedAdmission(unittest.TestCase):
    """ACME's dispatch controls: a governed launch goes only on affirmative evidence (model, agent capacity on the
    chosen host, both ownership snapshots); a client's open route keeps its generic defaults."""

    @classmethod
    def setUpClass(cls):
        cls.fx = load("launch-admission-2026-12-13.json")
        cls.dedupe = load("launch-dedupe-2026-12-13.json")

    def build(self, case):
        """-> (route doc, leases snapshot or None, threads snapshot or None), as ACME's consumer builds them."""
        doc = load("route-clean.json")
        doc["model_policy"] = case.get("policy", "governed")
        for role in doc["roles"]:
            role["allowed_machines"] = [role["machine"]]
        rec = impl(doc)
        rec["launch"] = dict(self.dedupe["launch"])
        rec["allowed_machines"] = case.get("allowed_machines", ["mini"])
        rec["machine"], rec["executed"] = case.get("machine", "mini"), None
        model = case.get("model", "claude-opus-5-5")
        if model is None:
            rec.pop("planned", None)
        else:
            rec["planned"] = {"provider": "claudeAgent", "model": model}
        room = case.get("room", self.fx["healthy_room"])
        room = self.fx.get(room, room) if isinstance(room, str) else room
        doc["rooms"] = {"laptop": self.fx["laptop_room"]}
        if room is not None:
            doc["rooms"]["mini"] = room
        leases = {"leases": []}
        if case.get("lease") == "conflict":
            leases["leases"].append(dict(self.dedupe["lease_declared"], owner="another-team", paths=rec["launch"]["paths"],
                                         repo=rec["launch"]["repo"]))
        snaps = case.get("snapshots", ["leases", "threads"])
        return doc, leases if "leases" in snaps else None, {"threads": []} if "threads" in snaps else None

    def test_every_case_in_process(self):
        for case in self.fx["cases"]:
            with self.subTest(case["case"]):
                doc, leases, threads = self.build(case)
                r = R.check_route(doc, active=R.load_active(leases, threads))
                self.assertEqual(r["codes"], case["want"])
                if "alternative" in case:
                    self.assertIn(case["alternative"], [f.get("alternative") for f in r["findings"]])
                if "msg_has" in case:
                    self.assertIn(case["msg_has"], " | ".join(f["msg"] for f in r["findings"]))

    def test_every_case_through_the_cli_exit_code(self):
        with tempfile.TemporaryDirectory() as td:
            for case in self.fx["cases"]:
                doc, leases, threads = self.build(case)
                args = [str(CLI), "check", f"{td}/route.json", "--json"]
                Path(td, "route.json").write_text(json.dumps(doc))
                for flag, snap in (("--leases", leases), ("--threads", threads)):
                    if snap is not None:
                        Path(td, f"{flag[2:]}.json").write_text(json.dumps(snap))
                        args += [flag, f"{td}/{flag[2:]}.json"]
                p = inproc.run(args, text=True, cwd=td, env=clean_env())
                with self.subTest(case["case"]):
                    self.assertEqual((p.returncode, json.loads(p.stdout)["codes"]), (case["exit"], case["want"]),
                                     p.stderr)

    def test_the_six_wrong_allows_acme_found_are_all_held(self):
        gaps = [c for c in self.fx["cases"] if c.get("was_allowed")]
        self.assertEqual(sorted(c["case"] for c in gaps), ["leases-only", "missing-host-reading", "threads-only",
                                                           "unknown-host-reading", "unspecified-model", "zero-slots"])
        for case in gaps:
            self.assertNotEqual(case["exit"], 0, case["case"])

    def test_a_governed_route_without_a_launch_is_judged_as_before(self):
        """route-clean.json is governed, plans no model and reports build rooms: no launch, nothing new to say."""
        self.assertEqual(R.check_route(load("route-clean.json"))["codes"], [])
        doc = load("route-clean.json")
        impl(doc)["state"] = "done"
        before = R.check_route(copy.deepcopy(doc))["codes"]
        impl(doc)["launch"] = dict(self.dedupe["launch"])
        self.assertEqual(R.check_route(doc)["codes"], before, "a finished launch is history, not a start")

    def test_agent_capacity_reads_only_affirmative_evidence(self):
        cap = R.agent_capacity
        self.assertEqual(cap(agents_room("mini", 1), "mini")[0], "go")
        self.assertEqual(cap(agents_room("mini", 0, "reserved"), "mini")[0], "go", "--admit reserved this start")
        for reading, want in ((None, "unknown"), ("available", "unknown"), ("wait", "wait"),
                              ({"verdict": "unknown"}, "unknown"), ({"host": "mini", "verdict": "go"}, "unknown"),
                              (agents_room("mini", True), "unknown"), (agents_room("mini", 1.0), "unknown"),
                              (agents_room("mini", -1), "wait"), (agents_room("laptop", 2), "unknown"),
                              (agents_room("mini", 2, "defer"), "wait"), (agents_room("mini", 2, "busy"), "unknown"),
                              (self.fx["build_reading"], "unknown"), (self.fx["agents_reading"], "go")):
            with self.subTest(reading=reading):
                self.assertEqual(cap(reading, "mini")[0], want)

    def test_load_active_names_the_snapshots_it_was_given(self):
        self.assertEqual(R.load_active({"leases": []}, None)["inputs"], ["leases"])
        self.assertEqual(R.load_active(None, [])["inputs"], ["threads"])
        self.assertEqual(R.load_active([], {"threads": []})["inputs"], ["leases", "threads"])
        doc, _, _ = self.build({})
        hand_built = {"leases": [], "threads": []}   # a caller that predates inputs counts as both
        self.assertEqual(R.check_route(doc, active=hand_built)["codes"], [])


if __name__ == "__main__":
    unittest.main()
