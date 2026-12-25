"""Adversarial tests for tools/control_plane/leverage_ingest.py and bin/siso-leverage-ingest.

Failure modes challenged:
  1. duplicate dispatch / idempotent safe re-ingest
  2. graveyard collision rejection with reason
  3. privacy key + secret-token canary rejection
  4. capacity wait/defer and active lease conflict blocking handoff
  5. unscored / stale proof refusal and false readiness
"""
import copy
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.control_plane import leases as L  # noqa: E402
from tools.control_plane import leverage as LV  # noqa: E402
from tools.control_plane import leverage_ingest as LI  # noqa: E402

NOW = dt.datetime(2026, 12, 13, 6, 0, tzinfo=dt.timezone.utc)
CLI = REPO / "bin" / "siso-leverage-ingest"


def _write(root: Path, name: str, rows):
    (root / name).write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _seed(root: Path) -> None:
    _write(root, "benchmarks.jsonl", [{
        "id": "BM-CI-WALL", "title": "CI wall time", "domain": "ci-speed", "unit": "s",
        "direction": "lower_is_better", "baseline": 120.0, "current": 60.0, "physics_ceiling": 6.0,
        "evidence": "[MEASURED] fixture", "owner": "ci-infra",
    }])
    _write(root, "ideas.jsonl", [
        {"id": "IDEA-001", "title": "Parallel test workers across cores", "domain": "ci-speed",
         "target_benchmark": "BM-CI-WALL", "status": "queued", "scout": "seed", "created_at": "2026-12-01T00:00:00Z",
         "repo": "siso-omarchy", "paths": ["bin/ci-run"], "mechanism": "process pool", "est_multiplier_x": 4.0,
         "effort": "S", "stacks_on": [], "evidence": "[MEASURED] fixture", "boundary_risk": ""},
        {"id": "IDEA-002", "title": "Persistent warm daemon runner pool", "domain": "ci-speed",
         "target_benchmark": "BM-CI-WALL", "status": "graveyard", "scout": "seed",
         "created_at": "2026-12-01T00:00:00Z", "mechanism": "keep a warm daemon runner pool alive between pushes",
         "killed_reason": "daemon runner pool leaks state between suites", "resurrect_if": "suites become hermetic"},
    ])
    _write(root, "scouts.jsonl", [])


def _payload(**over):
    p = {
        "schema": LI.PAYLOAD_SCHEMA, "scout_id": "SCOUT-001", "scout": "test-scout", "domain": "ci-speed",
        "at": "2026-12-13T05:00:00Z", "summary": "fixture scout pass",
        "benchmarks": [{
            "id": "BM-CI-SETUP", "title": "CI setup overhead", "unit": "s", "direction": "lower_is_better",
            "baseline": 90, "current": 90, "physics_ceiling": 9, "evidence": "[MEASURED] step durations",
            "proof_at": "2026-12-13",
        }],
        "ideas": [{
            "title": "Cache toolchain downloads keyed by lockfile", "target_benchmark": "BM-CI-SETUP",
            "est_multiplier_x": 3, "effort": "S", "mechanism": "actions/cache on lockfile hash",
            "evidence": "[MEASURED] 90s setup", "proof_at": "2026-12-13", "repo": "siso-omarchy",
            "paths": [".github/workflows/ci.yml"], "falsifier": "setup stays >45s",
            "consumer_check_cmd": "siso-leverage check",
        }],
        "graveyard": [{
            "title": "Self-hosted runner on the laptop", "target_benchmark": "BM-CI-SETUP",
            "killed_reason": "laptop sleeps and drops jobs", "resurrect_if": "always-on host exists",
            "evidence": "[MEASURED] 3 dropped jobs",
        }],
    }
    p.update(over)
    return p


class FakeLeaseStore:
    def __init__(self, conflicts=None, raise_exc=None):
        self.conflicts = conflicts or []
        self.raise_exc = raise_exc
        self.calls = []

    def check(self, repo, paths=None, goal=None, owner=None, branch=None, now=None):
        self.calls.append((repo, tuple(paths or []), owner))
        if self.raise_exc:
            raise self.raise_exc
        return {"status": "conflict" if self.conflicts else "ok", "conflicts": self.conflicts}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "leverage"
        self.root.mkdir()
        _seed(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self):
        return {p.name: p.read_bytes() for p in sorted(self.root.glob("*.jsonl"))}

    def ingest(self, payload, **kw):
        return LI.ingest_scout(payload, root=self.root, now=NOW, **kw)

    def outcomes(self, res):
        return {(i["kind"], i["title"]): i for i in res["items"]}


# ------------------------------------------------------------ 1. idempotency / duplicate dispatch
class IdempotencyTests(Base):
    def test_accepts_then_retry_is_safe_noop(self):
        first = self.ingest(_payload())
        self.assertEqual(first["status"], "ok")
        self.assertEqual((first["added"], first["already_ingested"], first["rejected"]), (3, 0, 0))
        self.assertEqual(first["scout_id"], "SCOUT-001")
        before = self.snapshot()
        second = self.ingest(_payload())
        self.assertEqual((second["added"], second["already_ingested"], second["rejected"]), (0, 3, 0))
        self.assertEqual(second["status"], "ok")
        self.assertEqual(self.snapshot(), before, "retry must not rewrite any jsonl")
        for it in second["items"]:
            self.assertEqual(it["outcome"], "already_ingested")
            self.assertTrue(it["matched_id"])
        atlas = LV.load_atlas(self.root)
        self.assertEqual(len(atlas["scouts"]), 1)
        self.assertEqual(len(atlas["ideas"]), 4)
        self.assertEqual(len(atlas["benchmarks"]), 2)

    def test_row_hash_is_normalized_and_deterministic(self):
        a = LI.row_hash("Scout", "ci-speed", "  Cache  Toolchain ", "BM-X")
        b = LI.row_hash("scout", "CI-SPEED", "cache toolchain", "bm-x")
        self.assertEqual(a, b)
        self.assertNotEqual(a, LI.row_hash("scout", "ci-speed", "cache toolchain", "BM-Y"))
        self.ingest(_payload())
        keys = [i.get("row_hash") for i in LV.load_atlas(self.root)["ideas"] if i.get("row_hash")]
        self.assertEqual(len(keys), len(set(keys)))

    def test_same_title_from_other_scout_is_rejected_duplicate(self):
        self.ingest(_payload())
        other = _payload(scout="other-scout", scout_id="SCOUT-009", benchmarks=[], graveyard=[])
        res = self.ingest(other)
        it = res["items"][0]
        self.assertEqual(it["outcome"], "rejected_duplicate")
        self.assertTrue(it["matched_id"].startswith("IDEA-"))
        self.assertIn("duplicate of active idea", it["reason"])

    def test_repeat_within_payload_and_existing_benchmark_id(self):
        p = _payload()
        p["ideas"] = p["ideas"] * 2
        p["benchmarks"].append(dict(p["benchmarks"][0], id="BM-CI-WALL", title="other source"))
        res = self.ingest(p)
        outs = [i["outcome"] for i in res["items"]]
        self.assertEqual(outs.count("rejected_duplicate"), 2)
        self.assertEqual(res["status"], "partial")

    def test_dry_run_writes_nothing(self):
        before = self.snapshot()
        res = self.ingest(_payload(), dry_run=True)
        self.assertEqual(res["added"], 3)
        self.assertEqual(self.snapshot(), before)


# ------------------------------------------------------------ 2. graveyard collision
class GraveyardTests(Base):
    def test_graveyard_collision_rejected_with_reason(self):
        p = _payload(benchmarks=[], graveyard=[])
        p["ideas"] = [dict(p["ideas"][0], title="Warm daemon runner pool between pushes", target_benchmark="BM-CI-WALL",
                           mechanism="keep a persistent warm daemon runner pool")]
        res = self.ingest(p)
        it = res["items"][0]
        self.assertEqual(it["outcome"], "rejected_graveyard")
        self.assertEqual(it["matched_id"], "IDEA-002")
        self.assertIn("leaks state", it["reason"])
        self.assertIn("resurrect only if", it["reason"])
        p["ideas"][0]["resurrect_reason"] = "suites are hermetic since PR #99"
        self.assertEqual(self.ingest(p)["items"][0]["outcome"], "accepted")

    def test_handoff_blocks_graveyard_idea_and_unknown_idea(self):
        cap = {"decision": "ALLOW", "allow": True}
        pk = LI.build_handoff("IDEA-002", "owner-a", root=self.root, lease_store=FakeLeaseStore(), capacity_status=cap, now=NOW)
        self.assertFalse(pk["ready"])
        self.assertIn("graveyard_idea:IDEA-002", pk["blocked_reasons"])
        pk = LI.build_handoff("IDEA-999", "owner-a", root=self.root, lease_store=FakeLeaseStore(), capacity_status=cap, now=NOW)
        self.assertFalse(pk["ready"])
        self.assertIn("unknown_idea:IDEA-999", pk["blocked_reasons"])

    def test_sibling_falsification_from_same_pass_is_not_a_collision(self):
        p = _payload(benchmarks=[])
        p["ideas"][0].update(title="Hermetic fixtures for laptop runner jobs",
                             mechanism="hermetic fixtures so jobs survive laptop sleeps", target_benchmark="BM-CI-WALL")
        p["graveyard"][0]["target_benchmark"] = "BM-CI-WALL"
        res = self.ingest(p)
        self.assertEqual(res["added"], 2)
        iid = next(i["assigned_id"] for i in res["items"] if i["kind"] == "idea")
        pk = LI.build_handoff(iid, "owner-a", root=self.root, lease_store=FakeLeaseStore(), capacity_status="allow", now=NOW)
        self.assertTrue(pk["pre_flight"]["graveyard_clear"], pk["blocked_reasons"])
        # A different pass proposing the same thing *does* collide.
        p2 = _payload(scout="late-scout", scout_id="SCOUT-002", benchmarks=[], graveyard=[])
        p2["ideas"][0].update(title="Jobs that survive laptop sleeps", mechanism="laptop sleeps drops jobs runner",
                              target_benchmark="BM-CI-WALL")
        self.assertEqual(self.ingest(p2)["items"][0]["outcome"], "rejected_graveyard")


# ------------------------------------------------------------ 3. privacy firewall
class PrivacyTests(Base):
    def _assert_rejected(self, payload):
        before = self.snapshot()
        res = self.ingest(payload)
        self.assertEqual(res["status"], "rejected")
        self.assertEqual(res["rejection_reason"], "privacy_violation")
        self.assertEqual(res["added"], 0)
        self.assertTrue(all(i["outcome"] == "rejected_privacy" for i in res["items"]))
        self.assertEqual(self.snapshot(), before)
        return res

    def test_forbidden_keys_rejected(self):
        for key in ("raw_prompt", "messages", "transcript", "credentials", "api_key", "payload_json"):
            p = _payload()
            p["ideas"][0][key] = "x"
            res = self._assert_rejected(p)
            self.assertIn(f"forbidden_key:{key}", [f["kind"] for f in res["privacy_findings"]])

    def test_secret_canaries_rejected_and_never_echoed(self):
        canaries = [
            "sk-" + "ant-api03-" + "A" * 24,
            "ghp" + "_" + "b" * 36,
            "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
            "github_pat_" + "c" * 30,
            "AKIA" + "D" * 16,
        ]
        for canary in canaries:
            p = _payload()
            p["ideas"][0]["evidence"] = f"[MEASURED] leaked {canary}"
            res = self._assert_rejected(p)
            self.assertNotIn(canary, json.dumps(res))

    def test_nested_and_oversized_blobs_rejected(self):
        p = _payload()
        p["graveyard"][0]["notes"] = {"deep": [{"Transcript": "..."}]}
        self._assert_rejected(p)
        p = _payload()
        p["summary"] = "x" * (LI.MAX_STRING_LEN + 1)
        self._assert_rejected(p)

    def test_benign_words_not_false_positive(self):
        p = _payload()
        p["ideas"][0]["mechanism"] = "task-runner disk-cache with token budgets per desk-check"
        self.assertEqual(self.ingest(p)["status"], "ok")

    def test_cli_privacy_exit_code_2(self):
        p = _payload()
        p["messages"] = []
        f = Path(self.tmp.name) / "bad.json"
        f.write_text(json.dumps(p))
        r = subprocess.run([sys.executable, str(CLI), "ingest", str(f), "--root", str(self.root)],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("privacy_violation", r.stdout)


# ------------------------------------------------------------ 4. capacity + lease blocking
class HandoffPreflightTests(Base):
    def setUp(self):
        super().setUp()
        res = self.ingest(_payload())
        self.iid = next(i["assigned_id"] for i in res["items"] if i["kind"] == "idea")

    def handoff(self, store=None, cap="allow", owner="owner-a", idea=None):
        return LI.build_handoff(idea or self.iid, owner, root=self.root, lease_store=store,
                                capacity_status=cap, now=NOW)

    def test_ready_packet_shape_and_determinism(self):
        a = self.handoff(FakeLeaseStore())
        b = self.handoff(FakeLeaseStore())
        self.assertTrue(a["ready"], a["blocked_reasons"])
        self.assertEqual(a, b)
        for fld in ("handoff_id", "idea_id", "owner", "repo", "paths", "target_benchmark", "baseline_to_target",
                    "stack_chain", "falsifier", "consumer_check_cmd", "pre_flight", "ready", "blocked_reasons"):
            self.assertIn(fld, a)
        self.assertEqual(a["pre_flight"], {"lease_conflict": False, "capacity_defer": False, "graveyard_clear": True})
        self.assertEqual(LI.privacy_scan(a), [])
        self.assertNotEqual(a["handoff_id"], self.handoff(FakeLeaseStore(), owner="owner-b")["handoff_id"])

    def test_capacity_wait_defer_unknown_block(self):
        for cap in ("wait", "defer", "unknown", None,
                    {"decision": "DEFER", "state": "blocked", "allow": False},
                    {"decision": "ALLOW", "allow": False}):
            pk = self.handoff(FakeLeaseStore(), cap=cap)
            self.assertFalse(pk["ready"], cap)
            self.assertTrue(pk["pre_flight"]["capacity_defer"], cap)
            self.assertTrue(any(r.startswith("capacity_") for r in pk["blocked_reasons"]))

    def test_active_lease_conflict_blocks_duplicate_dispatch(self):
        store = FakeLeaseStore(conflicts=[{"lease_id": "ls-abc", "owner": "owner-b", "reasons": [{"type": "path"}]}])
        pk = self.handoff(store)
        self.assertFalse(pk["ready"])
        self.assertTrue(pk["pre_flight"]["lease_conflict"])
        self.assertIn("lease_conflict:ls-abc:owner-b", pk["blocked_reasons"])
        self.assertEqual(store.calls[0][2], "owner-a")

    def test_real_lease_store_conflict_and_missing_or_failing_store(self):
        store = L.LeaseStore(str(Path(self.tmp.name) / "leases.db"))
        store.claim("owner-b", "m", "siso-omarchy", [".github/workflows/"], "other work")
        pk = self.handoff(store)
        self.assertFalse(pk["ready"])
        self.assertTrue(any(r.startswith("lease_conflict:") for r in pk["blocked_reasons"]))
        self.assertTrue(self.handoff(L.LeaseStore(str(Path(self.tmp.name) / "empty.db")))["ready"])
        self.assertIn("lease_unchecked", self.handoff(None)["blocked_reasons"])
        failing = self.handoff(FakeLeaseStore(raise_exc=OSError("plane down")))
        self.assertFalse(failing["ready"])
        self.assertIn("lease_check_failed:OSError", failing["blocked_reasons"])


# ------------------------------------------------------------ 5. unscored / stale proof + false readiness
class ProofTests(Base):
    def test_unscored_and_stale_ingest_rejected(self):
        p = _payload(graveyard=[])
        p["benchmarks"][0]["evidence"] = "guess from vibes"
        p["ideas"][0]["target_benchmark"] = "BM-CI-WALL"
        p["ideas"] = [
            dict(p["ideas"][0], title="Unscored idea alpha", evidence="seems faster"),
            dict(p["ideas"][0], title="Stale idea bravo", proof_at="2026-09-01"),
            dict(p["ideas"][0], title="Undated idea charlie", proof_at=None),
            dict(p["ideas"][0], title="Flat idea delta", est_multiplier_x=1.0),
            dict(p["ideas"][0], title="Ghost target echo", target_benchmark="BM-NOPE"),
            dict(p["ideas"][0], title="Rejected-sibling target foxtrot", target_benchmark="BM-CI-SETUP"),
        ]
        res = self.ingest(p)
        o = {i["title"]: i for i in res["items"]}
        self.assertEqual(o["BM-CI-SETUP"]["outcome"], "rejected_unscored_proof")
        self.assertEqual(o["Unscored idea alpha"]["outcome"], "rejected_unscored_proof")
        self.assertIn("stale_proof", o["Stale idea bravo"]["reason"])
        self.assertIn("missing proof_at", o["Undated idea charlie"]["reason"])
        self.assertEqual(o["Flat idea delta"]["outcome"], "rejected_unscored_proof")
        self.assertEqual(o["Ghost target echo"]["outcome"], "rejected_invalid_benchmark")
        self.assertEqual(o["Rejected-sibling target foxtrot"]["outcome"], "rejected_invalid_benchmark")
        self.assertEqual(res["added"], 0)

    def test_invalid_benchmark_rows_rejected(self):
        p = _payload(ideas=[], graveyard=[])
        p["benchmarks"] = [
            dict(p["benchmarks"][0], id="bad id"),
            dict(p["benchmarks"][0], id="BM-DIR", direction="sideways"),
            dict(p["benchmarks"][0], id="BM-NAN", baseline="fast"),
        ]
        res = self.ingest(p)
        self.assertEqual([i["outcome"] for i in res["items"]], ["rejected_invalid_benchmark"] * 3)

    def test_handoff_refuses_legacy_idea_without_falsifier_or_proof(self):
        pk = LI.build_handoff("IDEA-001", "owner-a", root=self.root, lease_store=FakeLeaseStore(),
                              capacity_status="allow", now=NOW)
        self.assertFalse(pk["ready"])
        for reason in ("missing_falsifier", "missing_consumer_check_cmd"):
            self.assertIn(reason, pk["blocked_reasons"])
        self.assertTrue(any(r.startswith("unscored_proof") for r in pk["blocked_reasons"]))

    def test_stale_proof_blocks_handoff_and_check_catches_false_readiness(self):
        res = self.ingest(_payload())
        iid = next(i["assigned_id"] for i in res["items"] if i["kind"] == "idea")
        pk = LI.build_handoff(iid, "owner-a", root=self.root, lease_store=FakeLeaseStore(), capacity_status="allow", now=NOW)
        self.assertTrue(pk["ready"])
        ok = LI.check_handoff(pk, root=self.root, lease_store=FakeLeaseStore(), capacity_status="allow", now=NOW)
        self.assertTrue(ok["ok"], ok["problems"])
        later = NOW + dt.timedelta(days=45)
        stale = LI.build_handoff(iid, "owner-a", root=self.root, lease_store=FakeLeaseStore(), capacity_status="allow", now=later)
        self.assertFalse(stale["ready"])
        self.assertTrue(any(r.startswith("stale_proof") for r in stale["blocked_reasons"]))
        chk = LI.check_handoff(pk, root=self.root, lease_store=FakeLeaseStore(), capacity_status="allow", now=later)
        self.assertFalse(chk["ok"])
        self.assertTrue(any(p.startswith("false_readiness") for p in chk["problems"]))
        forged = copy.deepcopy(pk)
        forged["consumer_check_cmd"] = "true"
        self.assertIn("drift:consumer_check_cmd",
                      LI.check_handoff(forged, root=self.root, lease_store=FakeLeaseStore(),
                                       capacity_status="allow", now=NOW)["problems"])


# ------------------------------------------------------------ CLI
class CliTests(Base):
    def test_cli_symlinked_from_unrelated_cwd_without_pythonpath(self):
        link_dir = Path(self.tmp.name) / "elsewhere"
        link_dir.mkdir()
        link = link_dir / "sli"
        os.symlink(CLI, link)
        f = Path(self.tmp.name) / "p.json"
        f.write_text(json.dumps(_payload()))
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        run = lambda *a: subprocess.run([str(link), *a], capture_output=True, text=True, cwd="/", env=env)  # noqa: E731
        r1 = run("ingest", str(f), "--root", str(self.root), "--json")
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(json.loads(r1.stdout)["added"], 3)
        self.assertEqual(LV.validate_atlas(self.root)["errors"], [])  # ATLAS.md rendered
        r2 = run("ingest", str(f), "--root", str(self.root), "--json")
        self.assertEqual(r2.returncode, 0)
        self.assertEqual(json.loads(r2.stdout)["already_ingested"], 3)
        iid = json.loads(r1.stdout)["items"][1]["assigned_id"]
        db = str(Path(self.tmp.name) / "l.db")
        r3 = run("handoff", "--id", iid, "--owner", "o", "--root", str(self.root), "--capacity", "defer",
                 "--lease-db", db, "--json")
        self.assertEqual(r3.returncode, 1)
        self.assertIn("capacity_defer", json.loads(r3.stdout)["blocked_reasons"])
        r4 = run("handoff", "--id", iid, "--owner", "o", "--root", str(self.root), "--capacity", "allow",
                 "--lease-db", db, "--json")
        self.assertEqual(r4.returncode, 0, r4.stdout)
        pkt = Path(self.tmp.name) / "pkt.json"
        pkt.write_text(r4.stdout)
        r5 = run("check-handoff", str(pkt), "--root", str(self.root), "--capacity", "allow", "--lease-db", db)
        self.assertEqual(r5.returncode, 0, r5.stdout)


@unittest.skipUnless((REPO / "factory").is_dir(), "no leverage/ in a public copy")
class RepoAtlasTests(unittest.TestCase):
    def test_committed_atlas_is_valid_and_ingest_rows_are_private(self):
        res = LV.validate_atlas(check_rendered=True)
        self.assertEqual(res["errors"], [])
        atlas = LV.load_atlas()
        for name in ("benchmarks", "ideas", "scouts"):
            for row in atlas[name]:
                self.assertEqual(LI.privacy_scan(row, row.get("id", "?")), [], row.get("id"))
                # A hash in a field called "..key" reads as an API key to gitleaks: from 14 to 22 Dec that refused every new row.
                self.assertEqual([k for k in row if "key" in k or "token" in k or "secret" in k], [], row.get("id"))
        keys = [r["row_hash"] for n in ("benchmarks", "ideas") for r in atlas[n] if r.get("row_hash")]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual({s["id"] for s in atlas["scouts"]} >= {"SCOUT-003", "SCOUT-004", "SCOUT-005"}, True)


if __name__ == "__main__":
    unittest.main()
