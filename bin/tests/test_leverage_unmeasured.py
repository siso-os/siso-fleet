"""Regression tests: Leverage Atlas ideas with an explicit unknown estimate.

An idea may carry `est_multiplier_x: null` + `estimate_status: "unmeasured"` instead of an
invented forecast. It must:
  * be accepted by propose, check, the CLI, and the siso-leverage-ingest path;
  * stay out of numeric ranking (next / pool order / ROI) and out of stacked products
    (never treated as 1.0, never dropped silently -- listed in its own section);
  * leave every existing numeric record and output byte-identical;
  * not weaken the rule that a numeric multiplier <= 1.0 is rejected.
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

from tools.control_plane import leverage as LV  # noqa: E402
from tools.control_plane import leverage_ingest as LI  # noqa: E402
from tools.control_plane import mcp as M  # noqa: E402

NOW = dt.datetime(2026, 12, 13, 6, 0, tzinfo=dt.timezone.utc)
CLI = REPO / "bin" / "siso-leverage"

BMS = [
    {"id": "BM-CI-WALL", "title": "CI wall time", "domain": "ci-speed", "unit": "s",
     "direction": "lower_is_better", "baseline": 120.0, "current": 60.0, "physics_ceiling": 6.0,
     "evidence": "[MEASURED] fixture", "owner": "ci-infra"},
    {"id": "BM-WRONG", "title": "Misdirected work corrections", "domain": "cohesion-reliability",
     "unit": "corrections", "direction": "lower_is_better", "baseline": 39.0, "current": 39.0,
     "physics_ceiling": 3.0, "evidence": "[MEASURED] fixture", "owner": "siso-os"},
]
IDEAS = [
    {"id": "IDEA-001", "title": "Parallel test runner", "domain": "ci-speed", "target_benchmark": "BM-CI-WALL",
     "status": "shipped", "scout": "seed", "created_at": "2026-12-13T00:00:00Z", "repo": "siso-omarchy",
     "paths": ["bin/ci-run"], "mechanism": "Run test files across workers", "est_multiplier_x": 2.0,
     "measured_before": 120.0, "measured_after": 60.0, "measured_x": 2.0, "receipt": "PR #100",
     "effort": "S", "stacks_on": [], "evidence": "test", "boundary_risk": "flaky shared state"},
    {"id": "IDEA-002", "title": "Remote verdict cache", "domain": "ci-speed", "target_benchmark": "BM-CI-WALL",
     "status": "queued", "scout": "seed", "created_at": "2026-12-13T01:00:00Z", "repo": "siso-ecosystem",
     "paths": ["packages/testloop/remote-cache.ts"], "mechanism": "Skip unchanged verified tree hashes",
     "est_multiplier_x": 5.0, "effort": "M", "stacks_on": ["IDEA-001"], "evidence": "remote-cache.ts:1",
     "boundary_risk": "stale cache key"},
    {"id": "IDEA-003", "title": "Paths-ignore on required workflows", "domain": "ci-speed",
     "target_benchmark": "BM-CI-WALL", "status": "graveyard", "scout": "seed",
     "created_at": "2026-12-13T00:00:00Z", "killed_at": "2026-12-13T00:30:00Z",
     "mechanism": "Add paths-ignore filter to required GitHub Actions pull_request workflows",
     "killed_reason": "strands required PR checks pending", "resurrect_if": "native required-skip verdicts"},
]


def _seed(root: Path) -> None:
    LV._write_jsonl(root / "benchmarks.jsonl", copy.deepcopy(BMS))
    LV._write_jsonl(root / "ideas.jsonl", copy.deepcopy(IDEAS))
    LV._write_jsonl(root / "scouts.jsonl", [])
    (root / "ATLAS.md").write_text(LV.render_atlas(root), encoding="utf-8")


def _propose_unknown(root: Path, **over):
    kw = dict(
        title="Cold/warm verdict-cache parity gate",
        domain="ci-speed",
        target_benchmark="BM-CI-WALL",
        mechanism="Re-run a sample of warm verdicts cold and block on any disagreement",
        est_multiplier_x=None,
        estimate_status=LV.ESTIMATE_UNMEASURED,
        effort="S",
        stacks_on=["IDEA-002"],
        evidence="siso-ecosystem#27",
        root=root,
    )
    kw.update(over)
    return LV.propose_idea(**kw)


class Base(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="siso-leverage-unmeasured-")
        self.root = Path(self._td.name)
        _seed(self.root)

    def tearDown(self):
        self._td.cleanup()


class ProposeTests(Base):
    def test_propose_unknown_writes_null_and_status(self):
        res = _propose_unknown(self.root)
        idea = res["idea"]
        self.assertIsNone(idea["est_multiplier_x"])
        self.assertEqual(idea["estimate_status"], "unmeasured")
        row = json.loads((self.root / "ideas.jsonl").read_text().splitlines()[-1])
        self.assertIn('"est_multiplier_x": null, "estimate_status": "unmeasured"',
                      (self.root / "ideas.jsonl").read_text().splitlines()[-1])
        self.assertTrue(LV.is_unmeasured(row))

    def test_null_without_explicit_status_is_rejected(self):
        with self.assertRaises(LV.LeverageError) as ctx:
            _propose_unknown(self.root, estimate_status=None)
        self.assertIn("estimate_status 'unmeasured'", str(ctx.exception))

    def test_numeric_le_one_still_rejected(self):
        for bad in (1.0, 0.5, 0, -3):
            with self.assertRaises(LV.LeverageError, msg=bad) as ctx:
                _propose_unknown(self.root, est_multiplier_x=bad, estimate_status=None, title=f"Flat idea {bad}")
            self.assertIn("must be > 1.0", str(ctx.exception))

    def test_numeric_with_unmeasured_status_is_rejected(self):
        with self.assertRaises(LV.LeverageError):
            _propose_unknown(self.root, est_multiplier_x=3.0)
        with self.assertRaises(LV.LeverageError):
            _propose_unknown(self.root, estimate_status="guessed")

    def test_numeric_propose_record_has_no_new_keys(self):
        res = LV.propose_idea(title="Signed local receipts", domain="ci-speed", target_benchmark="BM-CI-WALL",
                              mechanism="Ed25519 signs verified runs", est_multiplier_x=3.0, root=self.root)
        self.assertNotIn("estimate_status", res["idea"])
        self.assertEqual(list(res["idea"]), [
            "id", "title", "domain", "target_benchmark", "status", "scout", "created_at", "repo", "paths",
            "mechanism", "est_multiplier_x", "effort", "stacks_on", "evidence", "boundary_risk"])


class RankingAndStackingTests(Base):
    def setUp(self):
        super().setUp()
        self.unknown = _propose_unknown(self.root)["idea"]["id"]  # IDEA-004, stacks on IDEA-002
        # A numeric idea stacked on top of the unknown one, same target benchmark.
        self.child = LV.propose_idea(
            title="Shard verdict cache by package", domain="ci-speed", target_benchmark="BM-CI-WALL",
            mechanism="Per-package verdict keys", est_multiplier_x=3.0, stacks_on=[self.unknown], root=self.root,
        )["idea"]["id"]

    def test_pool_marks_unknown_without_number_and_sorts_it_last(self):
        pool = LV.idea_pool(root=self.root)
        by_id = {i["id"]: i for i in pool["ideas"]}
        u = by_id[self.unknown]
        self.assertIsNone(u["combined_x"])
        self.assertIsNone(u["roi_score"])
        self.assertEqual(u["combined_tag"], "UNMEASURED")
        self.assertEqual(u["stack_chain"], ["IDEA-001", "IDEA-002", self.unknown])
        self.assertEqual(pool["unmeasured"]["ids"], [self.unknown])
        proposed = [i["id"] for i in pool["ideas"] if i["status"] == "proposed"]
        self.assertEqual(proposed[-1], self.unknown)

    def test_next_excludes_unknown_from_ranking_but_lists_it(self):
        nxt = LV.next_actions(root=self.root)
        ranked = [i["id"] for i in nxt["top_stackable_ideas"]]
        self.assertNotIn(self.unknown, ranked)
        self.assertIn(self.child, ranked)
        self.assertEqual([i["id"] for i in nxt["unmeasured_ideas"]], [self.unknown])
        self.assertEqual(nxt["unmeasured_total"], 1)
        self.assertEqual(nxt["unmeasured_ideas"][0]["estimate_status"], "unmeasured")

    def test_stacked_product_excludes_unknown_link_not_as_one(self):
        by_id = {i["id"]: i for i in LV.load_atlas(self.root)["ideas"]}
        chain, prod, all_measured, unmeasured = LV.stack_chain_detail(self.child, by_id)
        self.assertEqual(chain, ["IDEA-001", "IDEA-002", self.unknown, self.child])
        self.assertEqual(prod, 30.0)  # 2 (measured) x 5 x 3; the unknown link contributes nothing
        self.assertFalse(all_measured)
        self.assertEqual(unmeasured, [self.unknown])
        pool = {i["id"]: i for i in LV.idea_pool(root=self.root)["ideas"]}
        self.assertEqual(pool[self.child]["combined_x"], 30.0)
        self.assertEqual(pool[self.child]["combined_tag"], "ESTIMATED")
        self.assertEqual(pool[self.child]["unmeasured_in_chain"], [self.unknown])
        # Legacy 3-tuple helper stays the same shape.
        self.assertEqual(LV._stack_chain(self.child, by_id), (chain, 30.0, False))

    def test_benchmark_max_stack_ignores_unknown(self):
        bm = {b["id"]: b for b in LV.benchmark_map(root=self.root)["benchmarks"]}["BM-CI-WALL"]
        self.assertEqual(bm["max_stack_x"], 30.0)
        self.assertIn(self.unknown, bm["active_ideas"])

    def test_render_has_unmeasured_section_and_check_passes(self):
        md = LV.render_atlas(self.root)
        self.assertIn("## 2a. Unmeasured Ideas", md)
        sec2 = md.split("## 2. ")[1].split("## 2a.")[0]
        self.assertNotIn(f"`{self.unknown}`", sec2)
        sec2a = md.split("## 2a.")[1].split("## 3.")[0]
        self.assertIn(f"`{self.unknown}`", sec2a)
        (self.root / "ATLAS.md").write_text(md, encoding="utf-8")
        self.assertEqual(LV.validate_atlas(root=self.root)["errors"], [])

    def test_mcp_tools_match_library(self):
        old = os.environ.get("SISO_LEVERAGE_DIR")
        os.environ["SISO_LEVERAGE_DIR"] = str(self.root)
        try:
            n = M.call_tool("leverage_next", {"limit": 5})
            self.assertEqual([i["id"] for i in n["unmeasured_ideas"]], [self.unknown])
            self.assertNotIn(self.unknown, [i["id"] for i in n["top_stackable_ideas"]])
            p = M.call_tool("leverage_pool", {"status": "proposed"})
            self.assertEqual(p["unmeasured"]["ids"], [self.unknown])
            self.assertIsNone({i["id"]: i for i in p["ideas"]}[self.unknown]["roi_score"])
            json.dumps(n), json.dumps(p)  # JSON-RPC serialisable
        finally:
            if old is None:
                os.environ.pop("SISO_LEVERAGE_DIR", None)
            else:
                os.environ["SISO_LEVERAGE_DIR"] = old

    def test_promoting_unknown_makes_it_numeric(self):
        LV.promote_idea(idea_id=self.unknown, measured_before=60, measured_after=30, receipt="PR #1", root=self.root)
        pool = {i["id"]: i for i in LV.idea_pool(root=self.root)["ideas"]}
        self.assertEqual(pool[self.unknown]["combined_tag"], "ESTIMATED")  # IDEA-002 is still an estimate
        self.assertEqual(pool[self.unknown]["combined_x"], 20.0)  # 2 x 5 x measured 2
        self.assertEqual(pool[self.child]["combined_x"], 60.0)


class RoundTripAndCompatTests(Base):
    def test_existing_numeric_outputs_byte_identical(self):
        before = {
            "ideas": (self.root / "ideas.jsonl").read_bytes(),
            "atlas": LV.render_atlas(self.root),
            "pool": json.dumps(LV.idea_pool(root=self.root), sort_keys=True),
            "next": json.dumps(LV.next_actions(root=self.root), sort_keys=True),
            "map": json.dumps(LV.benchmark_map(root=self.root), sort_keys=True),
        }
        # Known-good output for the seed fixture (pre-change shape, no new keys).
        nxt = json.loads(before["next"])
        self.assertNotIn("unmeasured_ideas", nxt)
        self.assertNotIn("unmeasured", json.loads(before["pool"]))
        self.assertNotIn("## 2a.", before["atlas"])
        self.assertNotIn("unmeasured_in_chain", before["pool"])
        # A load -> write round-trip leaves the numeric records byte-identical.
        LV._write_jsonl(self.root / "ideas.jsonl", LV.load_atlas(self.root)["ideas"])
        self.assertEqual((self.root / "ideas.jsonl").read_bytes(), before["ideas"])
        self.assertEqual(LV.validate_atlas(root=self.root)["errors"], [])

    def test_mixed_atlas_round_trip(self):
        _propose_unknown(self.root)
        LV.propose_idea(title="Signed local receipts", domain="ci-speed", target_benchmark="BM-CI-WALL",
                        mechanism="Ed25519 signs verified runs", est_multiplier_x=3.0, root=self.root)
        raw = (self.root / "ideas.jsonl").read_bytes()
        atlas = LV.load_atlas(self.root)
        LV._write_jsonl(self.root / "ideas.jsonl", atlas["ideas"])
        self.assertEqual((self.root / "ideas.jsonl").read_bytes(), raw)
        # Seed rows are untouched by appending mixed rows.
        for orig, now in zip(IDEAS, atlas["ideas"][:3]):
            self.assertEqual(json.dumps(orig), json.dumps(now))
        (self.root / "ATLAS.md").write_text(LV.render_atlas(self.root), encoding="utf-8")
        self.assertEqual(LV.validate_atlas(root=self.root)["status"], "ok")
        self.assertEqual(LV.render_atlas(self.root), (self.root / "ATLAS.md").read_text(encoding="utf-8"))

    def test_check_rejects_numeric_le_one_and_bare_null(self):
        ideas = LV.load_atlas(self.root)["ideas"]
        ideas[1]["est_multiplier_x"] = 1.0
        ideas.append(dict(ideas[1], id="IDEA-010", title="Bare null idea", est_multiplier_x=None))
        ideas.append(dict(ideas[1], id="IDEA-011", title="Numeric plus status", est_multiplier_x=2.0,
                          estimate_status="unmeasured"))
        ideas.append(dict(ideas[1], id="IDEA-012", title="String mult", est_multiplier_x="lots"))
        LV._write_jsonl(self.root / "ideas.jsonl", ideas)
        errs = LV.validate_atlas(root=self.root, check_rendered=False)["errors"]
        self.assertTrue(any(e.startswith("IDEA-002: est_multiplier_x must be > 1.0") for e in errs), errs)
        self.assertTrue(any(e.startswith("IDEA-010: est_multiplier_x is missing") for e in errs), errs)
        self.assertTrue(any(e.startswith("IDEA-011: estimate_status 'unmeasured' requires") for e in errs), errs)
        self.assertTrue(any(e.startswith("IDEA-012: est_multiplier_x must be numeric") for e in errs), errs)

    def test_cli_propose_unmeasured_and_reject_flat(self):
        env = dict(os.environ, SISO_LEVERAGE_DIR=str(self.root))
        base = [sys.executable, str(CLI), "propose", "--title", "Wrong plan prevention gate",
                "--domain", "cohesion-reliability", "--target", "BM-WRONG", "--mechanism", "owner route check"]
        r = subprocess.run(base + ["--unmeasured"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(json.loads(r.stdout)["idea"]["est_multiplier_x"])
        r = subprocess.run(base + ["--mult", "1.0", "--title", "Flat x"], capture_output=True, text=True, env=env)
        self.assertNotEqual(r.returncode, 0)
        r = subprocess.run(base + ["--mult", "3", "--unmeasured"], capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 2)  # argparse: mutually exclusive
        r = subprocess.run([sys.executable, str(CLI), "next"], capture_output=True, text=True, env=env, check=True)
        self.assertIn("Unmeasured Ideas", r.stdout)


class IngestUnmeasuredTests(Base):
    def payload(self, **idea_over):
        idea = {
            "title": "Installed CLI smoke from unrelated cwd", "target_benchmark": "BM-WRONG",
            "est_multiplier_x": None, "estimate_status": "unmeasured", "effort": "S",
            "mechanism": "Run each installed bin from /tmp with no PYTHONPATH",
            "evidence": "[OBSERVED] ModuleNotFoundError: tools from installed siso-leverage; siso-omarchy#156",
            "proof_at": "2026-12-13", "falsifier": "no installed-only failure found in 30 days",
            "consumer_check_cmd": "siso-leverage check",
        }
        idea.update(idea_over)
        return {"schema": LI.PAYLOAD_SCHEMA, "scout": "test-scout", "domain": "cohesion-reliability",
                "at": "2026-12-13T05:00:00Z", "summary": "unmeasured fixture", "ideas": [idea]}

    def test_ingest_accepts_unknown_and_retry_is_noop(self):
        res = LI.ingest_scout(self.payload(), root=self.root, now=NOW)
        self.assertEqual((res["added"], res["rejected"]), (1, 0), res["items"])
        row = LV.load_atlas(self.root)["ideas"][-1]
        self.assertIsNone(row["est_multiplier_x"])
        self.assertEqual(row["estimate_status"], "unmeasured")
        again = LI.ingest_scout(self.payload(), root=self.root, now=NOW)
        self.assertEqual((again["added"], again["already_ingested"]), (0, 1))
        (self.root / "ATLAS.md").write_text(LV.render_atlas(self.root), encoding="utf-8")
        self.assertEqual(LV.validate_atlas(root=self.root)["errors"], [])

    def test_ingest_rejects_flat_numeric_bare_null_and_mixed(self):
        for over in ({"est_multiplier_x": 1.0, "estimate_status": None},
                     {"est_multiplier_x": None, "estimate_status": None},
                     {"est_multiplier_x": 4.0, "estimate_status": "unmeasured"},
                     {"est_multiplier_x": None, "estimate_status": "guess"}):
            res = LI.ingest_scout(self.payload(**over), root=self.root, now=NOW, dry_run=True)
            self.assertEqual(res["items"][0]["outcome"], "rejected_unscored_proof", over)

    def test_observed_tag_only_counts_for_unmeasured(self):
        res = LI.ingest_scout(self.payload(est_multiplier_x=3.0, estimate_status=None),
                              root=self.root, now=NOW, dry_run=True)
        self.assertEqual(res["items"][0]["outcome"], "rejected_unscored_proof")
        self.assertIn("lacks a proof tag", res["items"][0]["reason"])

    def test_handoff_for_unknown_has_no_number(self):
        LI.ingest_scout(self.payload(), root=self.root, now=NOW)
        iid = LV.load_atlas(self.root)["ideas"][-1]["id"]

        class Store:
            def check(self, *a, **k):
                return {"status": "ok", "conflicts": []}

        pk = LI.build_handoff(iid, "owner-a", root=self.root, lease_store=Store(), capacity_status="allow", now=NOW)
        self.assertIsNone(pk["combined_x"])
        self.assertEqual(pk["combined_tag"], "UNMEASURED")
        self.assertTrue(pk["ready"], pk["blocked_reasons"])


class LiveAtlasTests(unittest.TestCase):
    def test_live_atlas_unmeasured_rows_are_explicit(self):
        atlas = LV.load_atlas(REPO / "leverage")
        for i in atlas["ideas"]:
            if i.get("status") == "graveyard":
                continue
            self.assertIsNone(LV.estimate_problem(i.get("est_multiplier_x"), i.get("estimate_status")), i["id"])


if __name__ == "__main__":
    unittest.main()
