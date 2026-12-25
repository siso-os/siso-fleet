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
from tools.control_plane import mcp as M  # noqa: E402

PRIVATE = (REPO / "factory").is_dir()   # a public copy has no factory/ and no leverage/


def _seed_tmp(root: Path) -> None:
    bms = [
        {
            "id": "BM-CI-WALL",
            "title": "CI wall time",
            "domain": "ci-speed",
            "unit": "s",
            "direction": "lower_is_better",
            "baseline": 120.0,
            "current": 60.0,
            "physics_ceiling": 6.0,
            "evidence": "[MEASURED] synthetic fixture",
            "owner": "ci-infra",
        },
        {
            "id": "BM-TOKS",
            "title": "Batch tok/s",
            "domain": "compute-cost",
            "unit": "tok/s",
            "direction": "higher_is_better",
            "baseline": 500.0,
            "current": 2500.0,
            "physics_ceiling": 5000.0,
            "evidence": "[MEASURED] synthetic fixture",
            "owner": "token-factory",
        },
        {
            "id": "BM-ZERO",
            "title": "Drift errors",
            "domain": "machine-health",
            "unit": "errors",
            "direction": "lower_is_better",
            "baseline": 5.0,
            "current": 0.0,
            "physics_ceiling": 0.0,
            "evidence": "[MEASURED] synthetic fixture",
            "owner": "siso-os",
        },
    ]
    ideas = [
        {
            "id": "IDEA-001",
            "title": "Parallel test runner",
            "domain": "ci-speed",
            "target_benchmark": "BM-CI-WALL",
            "status": "shipped",
            "scout": "claude-opus-5-5",
            "created_at": "2026-12-13T00:00:00Z",
            "shipped_at": "2026-12-13T01:00:00Z",
            "repo": "siso-omarchy",
            "paths": ["bin/ci-run"],
            "mechanism": "Run test files across workers",
            "est_multiplier_x": 2.0,
            "measured_before": 120.0,
            "measured_after": 60.0,
            "measured_x": 2.0,
            "receipt": "PR #100",
            "effort": "S",
            "stacks_on": [],
            "evidence": "test",
            "boundary_risk": "flaky shared state",
        },
        {
            "id": "IDEA-002",
            "title": "Remote verdict cache",
            "domain": "ci-speed",
            "target_benchmark": "BM-CI-WALL",
            "status": "queued",
            "scout": "gemini-4-neon",
            "created_at": "2026-12-13T01:00:00Z",
            "repo": "siso-ecosystem",
            "paths": ["packages/testloop/remote-cache.ts"],
            "mechanism": "Skip unchanged verified tree hashes",
            "est_multiplier_x": 5.0,
            "effort": "M",
            "stacks_on": ["IDEA-001"],
            "evidence": "remote-cache.ts:1",
            "boundary_risk": "stale cache key",
        },
        {
            "id": "IDEA-003",
            "title": "Paths-ignore on required workflows",
            "domain": "ci-speed",
            "target_benchmark": "BM-CI-WALL",
            "status": "graveyard",
            "scout": "manual",
            "created_at": "2026-12-13T00:00:00Z",
            "killed_at": "2026-12-13T00:30:00Z",
            "mechanism": "Add paths-ignore filter to required GitHub Actions pull_request workflows",
            "killed_reason": "Kit lock forbids workflow/paths-narrowed and strands required PR checks pending",
            "resurrect_if": "GitHub Actions supports required check skip verdicts without stranding PRs",
        },
    ]
    scouts = [
        {
            "id": "SCOUT-001",
            "at": "2026-12-13T01:00:00Z",
            "model": "gemini-4-neon",
            "domain": "ci-speed",
            "ideas_added": ["IDEA-002"],
            "graveyard_added": ["IDEA-003"],
            "benchmarks_added": ["BM-CI-WALL"],
            "summary": "Initial CI seed",
        }
    ]
    LV._write_jsonl(root / "benchmarks.jsonl", bms)
    LV._write_jsonl(root / "ideas.jsonl", ideas)
    LV._write_jsonl(root / "scouts.jsonl", scouts)
    (root / "ATLAS.md").write_text(LV.render_atlas(root), encoding="utf-8")


class LeverageTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory(prefix="siso-leverage-test-")
        self.root = Path(self._td.name)
        _seed_tmp(self.root)

    def tearDown(self):
        self._td.cleanup()

    def test_benchmark_metrics_and_bands(self):
        res = LV.benchmark_map(root=self.root)
        by_id = {b["id"]: b for b in res["benchmarks"]}
        self.assertEqual(by_id["BM-CI-WALL"]["achieved_x"], 2.0)
        self.assertEqual(by_id["BM-CI-WALL"]["headroom_x"], 10.0)
        self.assertEqual(by_id["BM-CI-WALL"]["band"], "partial")
        self.assertEqual(by_id["BM-CI-WALL"]["max_stack_x"], 10.0)

        self.assertEqual(by_id["BM-TOKS"]["achieved_x"], 5.0)
        self.assertEqual(by_id["BM-TOKS"]["headroom_x"], 2.0)
        self.assertEqual(by_id["BM-TOKS"]["band"], "harvested")

        self.assertEqual(by_id["BM-ZERO"]["band"], "harvested")
        self.assertTrue(by_id["BM-ZERO"]["at_ceiling"])
        self.assertEqual(by_id["BM-ZERO"]["headroom_x"], 1.0)

    def test_stacking_chain_computes_transitive_product(self):
        LV.propose_idea(
            title="Signed local pre-push receipts",
            domain="ci-speed",
            target_benchmark="BM-CI-WALL",
            mechanism="Ed25519 daemon signs verified local test runs",
            est_multiplier_x=3.0,
            effort="M",
            stacks_on=["IDEA-002"],
            scout="claude-sonnet-5-5",
            root=self.root,
        )
        pool = LV.idea_pool(root=self.root)
        by_id = {i["id"]: i for i in pool["ideas"]}
        self.assertEqual(by_id["IDEA-004"]["stack_chain"], ["IDEA-001", "IDEA-002", "IDEA-004"])
        self.assertEqual(by_id["IDEA-004"]["combined_x"], 30.0)
        self.assertEqual(by_id["IDEA-004"]["combined_tag"], "ESTIMATED")
        self.assertEqual(by_id["IDEA-001"]["combined_tag"], "MEASURED")

    def test_graveyard_blocks_repeat_unless_explicitly_resurrected(self):
        gv = LV.check_graveyard("Add paths-ignore filter on required pull_request workflows", root=self.root)
        self.assertTrue(gv["blocked"])
        self.assertEqual(gv["matches"][0]["id"], "IDEA-003")

        with self.assertRaises(LV.LeverageError) as ctx:
            LV.propose_idea(
                title="Add paths-ignore to required pull_request workflows",
                domain="ci-speed",
                target_benchmark="BM-CI-WALL",
                mechanism="Use paths-ignore filter to skip docs PR workflows",
                est_multiplier_x=4.0,
                root=self.root,
            )
        self.assertIn("blocked by graveyard IDEA-003", str(ctx.exception))

        ok = LV.propose_idea(
            title="Add paths-ignore to required pull_request workflows",
            domain="ci-speed",
            target_benchmark="BM-CI-WALL",
            mechanism="Use paths-ignore filter with new GitHub required-skip feature",
            est_multiplier_x=4.0,
            resurrect_reason="GitHub shipped native required-skip verdict",
            root=self.root,
        )
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["idea"]["resurrect_reason"], "GitHub shipped native required-skip verdict")

    def test_promote_enforces_ratchet_and_updates_benchmark(self):
        with self.assertRaises(LV.LeverageError):
            LV.promote_idea(idea_id="IDEA-002", measured_before=60, measured_after=65, receipt="PR #2", root=self.root)
        with self.assertRaises(LV.LeverageError):
            LV.promote_idea(idea_id="IDEA-002", measured_before=60, measured_after=12, receipt="", root=self.root)

        res = LV.promote_idea(idea_id="IDEA-002", measured_before=60, measured_after=12, receipt="PR #200", root=self.root)
        self.assertEqual(res["idea"]["status"], "shipped")
        self.assertEqual(res["idea"]["measured_x"], 5.0)
        self.assertEqual(res["benchmark"]["current"], 12.0)

    def test_cycle_detection_and_privacy_firewall(self):
        ideas = LV._read_jsonl(self.root / "ideas.jsonl")
        ideas[0]["stacks_on"] = ["IDEA-002"]
        LV._write_jsonl(self.root / "ideas.jsonl", ideas)
        val = LV.validate_atlas(root=self.root, check_rendered=False)
        self.assertEqual(val["status"], "error")
        self.assertTrue(any("cycle" in e for e in val["errors"]))

        bad = self.root / "ideas.jsonl"
        bad.write_text(json.dumps({"id": "IDEA-999", "raw_prompt": "secret"}) + "\n", encoding="utf-8")
        with self.assertRaises(LV.LeverageError) as ctx:
            LV.load_atlas(self.root)
        self.assertIn("forbidden privacy key", str(ctx.exception))

    def test_kill_idea_and_scout_log_and_next_queue(self):
        killed = LV.kill_idea(
            idea_id="IDEA-002",
            killed_reason="Cache miss rate too high on ephemeral runners",
            resurrect_if="Content-addressed layer cache hits >70%",
            root=self.root,
        )
        self.assertEqual(killed["graveyard_entry"]["status"], "graveyard")
        sc = LV.record_scout(
            model="gpt-6.3-astra",
            domain="cohesion-reliability",
            ideas_added=[],
            graveyard_added=["IDEA-002"],
            summary="Audited cache assumptions",
            root=self.root,
        )
        self.assertEqual(sc["scout"]["id"], "SCOUT-002")
        nxt = LV.next_actions(root=self.root)
        by_dom = {r["domain"]: r for r in nxt["scout_iteration_queue"]}
        self.assertTrue(by_dom["ci-speed"]["needs_scout"])

    def test_the_map_says_which_figures_nobody_measured(self):
        path = self.root / "benchmarks.jsonl"
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        rows[0]["evidence"], rows[1]["evidence"] = "[ESTIMATED] a scout's guess", "[MEASURED] fixture"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out = subprocess.run([sys.executable, str(REPO / "bin" / "siso-leverage"), "map"], capture_output=True, text=True,
                             env=dict(os.environ, SISO_LEVERAGE_DIR=str(self.root)), check=True).stdout
        said = {line.split("]")[1].split()[0]: "ESTIMATED, nobody measured it" in line for line in out.splitlines() if "] BM-" in line}
        self.assertEqual({k: said[k] for k in (rows[0]["id"], rows[1]["id"])}, {rows[0]["id"]: True, rows[1]["id"]: False})

    def test_cli_and_mcp_tools(self):
        env = dict(os.environ, SISO_LEVERAGE_DIR=str(self.root))
        r = subprocess.run([sys.executable, str(REPO / "bin" / "siso-leverage"), "check", "--json"],
                           capture_output=True, text=True, env=env, check=True)
        self.assertEqual(json.loads(r.stdout)["status"], "ok")

        r2 = subprocess.run(
            [sys.executable, str(REPO / "bin" / "siso-leverage"), "graveyard", "--query", "paths-ignore pull_request workflows"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(r2.returncode, 2)

        old = os.environ.get("SISO_LEVERAGE_DIR")
        os.environ["SISO_LEVERAGE_DIR"] = str(self.root)
        try:
            m = M.call_tool("leverage_map", {})
            self.assertEqual(m["status"], "ok")
            g = M.call_tool("leverage_graveyard", {"query": "paths-ignore required workflows"})
            self.assertTrue(g["blocked"])
            n = M.call_tool("leverage_next", {"limit": 5})
            self.assertEqual(n["status"], "ok")
            p = M.call_tool("leverage_pool", {"status": "queued"})
            self.assertEqual(p["returned"], 1)
        finally:
            if old is None:
                os.environ.pop("SISO_LEVERAGE_DIR", None)
            else:
                os.environ["SISO_LEVERAGE_DIR"] = old

    def test_symlinked_cli_runs_from_unrelated_cwd_without_pythonpath(self):
        # Regression: installed ~/.local/bin/siso-leverage symlink must work from any cwd with no PYTHONPATH,
        # and siso-runtime-sync must classify it as needs_checkout() so it is always symlinked (never copied).
        import importlib.machinery
        import importlib.util
        spec = importlib.util.spec_from_loader(
            "runtime_sync_mod",
            importlib.machinery.SourceFileLoader("runtime_sync_mod", str(REPO / "bin" / "siso-runtime-sync")),
        )
        rs = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rs)
        self.assertTrue(rs.needs_checkout(REPO / "bin" / "siso-leverage"))

        with tempfile.TemporaryDirectory() as bin_dir, tempfile.TemporaryDirectory() as unrelated_cwd:
            link = Path(bin_dir) / "siso-leverage"
            link.symlink_to(REPO / "bin" / "siso-leverage")
            clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SISO_LEVERAGE_DIR")}
            least = 20
            if not PRIVATE:   # a public copy has no leverage/ of its own
                clean_env["SISO_LEVERAGE_DIR"], least = str(self.root), 3
            r = subprocess.run(
                [str(link), "check", "--json"],
                cwd=unrelated_cwd,
                env=clean_env,
                capture_output=True,
                text=True,
                check=True,
            )
            data = json.loads(r.stdout)
            self.assertEqual(data["status"], "ok")
            self.assertGreaterEqual(data["benchmarks"], least)

    @unittest.skipUnless(PRIVATE, "no leverage/ in a public copy")
    def test_repo_live_atlas_is_valid_and_rendered(self):
        res = LV.validate_atlas(root=REPO / "leverage", check_rendered=True)
        self.assertEqual(res["errors"], [], f"Live leverage/ Atlas errors: {res['errors']}")
        self.assertGreaterEqual(res["benchmarks"], 20)
        self.assertGreaterEqual(res["ideas"], 20)


if __name__ == "__main__":
    unittest.main()
