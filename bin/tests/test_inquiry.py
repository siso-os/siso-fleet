"""Offline unit tests for siso-inquiry CLI, corpus validation, leak gate, 4-sink distillation, and skill hygiene."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BIN = REPO / "bin" / "siso-inquiry"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tools.inquiry.corpus import (  # noqa: E402
    DEFAULT_BACKUP_REPO,
    LEVERAGE_DOMAINS,
    leverage_route,
    distill_inquiry,
    init_inquiry,
    stats_inquiry,
    validate_inquiry,
)


def sample_record(rec_id: str = "BG-001", lane: str = "bedrock", kind: str = "gold_nugget", **overrides):
    rec = {
        "id": rec_id,
        "lane": lane,
        "pass_num": 12,
        "wave": 3,
        "kind": kind,
        "title": "Simplex Control Barrier Kernel for Business Invariants",
        "claim": "Separate hard safety invariants into a tiny verified kernel so frontline agents stay free.",
        "deep_reasoning": "Lui Sha Simplex architecture proves bounded recovery without freezing normal adaptation.",
        "what_earlier_passes_missed": "Safety-I vs Safety-II tension is solvable via formal switching envelopes.",
        "primary_sources": [
            {"title": "Using Simplicity to Control Complexity", "url_or_doi": "https://doi.org/10.1109/52.936215", "key_evidence": "Simplex safety switch"}
        ],
        "steelman_objection": "Formal envelopes can still miss unmodeled economic failure modes.",
        "unlock_10x_1000x": "Allows autonomous business actions without catastrophic blowups.",
        "confidence": "high",
        "at": "2026-12-13T19:30:00Z",
    }
    rec.update(overrides)
    return rec


class InquiryTests(unittest.TestCase):
    def leverage_atlas(self) -> Path:
        """The committed leverage/, or in a public copy, which has none, the benchmarks the routes below should reach."""
        if (REPO / "factory").is_dir():
            return REPO / "leverage"
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        rows = [{"id": i, "title": i, "domain": d, "unit": "n", "direction": "lower_is_better", "baseline": 9.0, "current": 6.0,
                 "physics_ceiling": 1.0, "evidence": "[MEASURED] synthetic fixture", "owner": "test"} for i, d in (
                     ("BM-REFIX", "cohesion-reliability"), ("BM-UNVERIFIED-HANDBACK", "cohesion-reliability"),
                     ("BM-PRIM-ADOPT", "cohesion-reliability"), ("BM-MUT-FLOOR-GAPS", "test-mutation"),
                     ("BM-KIT-DISCOVER-M", "workflow-shortcuts"), ("BM-TB-BOOT-TAX", "token-burn"))]
        (Path(td.name) / "benchmarks.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        return Path(td.name)

    def test_init_siso_and_client_private_walls(self):
        with tempfile.TemporaryDirectory() as td:
            siso_dir = Path(td) / "siso-run"
            m1 = init_inquiry(siso_dir, subject="Bedrock", lanes=["bedrock", "redteam-gold"], scope="siso")
            self.assertEqual(m1["backup_repo"], DEFAULT_BACKUP_REPO)
            self.assertTrue((siso_dir / "bedrock" / "corpus.jsonl").is_file())
            self.assertTrue((siso_dir / "redteam-gold" / "brief.md").is_file())
            self.assertTrue((siso_dir / "START-HERE.md").is_file())

            client_dir = Path(td) / "client-run"
            m2 = init_inquiry(
                client_dir,
                subject="Client Ops",
                lanes=["core", "redteam-gold"],
                scope="client-private",
                backup_repo="sisodias/siso-inquiries",
            )
            # Client-private MUST force backup_repo=None even if caller passed one
            self.assertIsNone(m2["backup_repo"])

    def test_validate_and_stats_happy_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inq"
            init_inquiry(root, subject="Test", lanes=["bedrock", "redteam-gold"], scope="siso")
            (root / "bedrock" / "corpus.jsonl").write_text(
                json.dumps(sample_record("BG-001", "bedrock", "gold_nugget", pass_num=14, wave=3)) + "\n"
                + json.dumps(sample_record("BG-002", "bedrock", "bigger_objective", pass_num=22, wave=5, primary_sources=[])) + "\n",
                encoding="utf-8",
            )
            (root / "redteam-gold" / "corpus.jsonl").write_text(
                json.dumps(sample_record("RT-001", "redteam-gold", "counter_proof", pass_num=4, wave=1)) + "\n"
                + json.dumps(sample_record("RT-002", "redteam-gold", "primary_source_deep_read", pass_num=8, wave=2)) + "\n",
                encoding="utf-8",
            )

            v = validate_inquiry(root)
            self.assertTrue(v["ok"], v)
            self.assertTrue(v["backup_safe"])
            self.assertEqual(v["total_records"], 4)

            st = stats_inquiry(root)
            self.assertEqual(st["lanes"]["bedrock"]["max_pass"], 22)
            self.assertEqual(st["by_sink"], {"leverage": 1, "objectives": 1, "domain_memory": 1, "library": 1})
            self.assertEqual(st["unique_primary_sources"], 1)

    def test_validate_rejects_duplicate_id_missing_source_and_lane_mismatch(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inq"
            init_inquiry(root, subject="Bad", lanes=["bedrock", "redteam-gold"], scope="siso")
            (root / "bedrock" / "corpus.jsonl").write_text(
                json.dumps(sample_record("DUP-1", "bedrock", "hole_found", primary_sources=[])) + "\n",
                encoding="utf-8",
            )
            (root / "redteam-gold" / "corpus.jsonl").write_text(
                json.dumps(sample_record("DUP-1", "wrong-lane", "gold_nugget")) + "\n",
                encoding="utf-8",
            )
            v = validate_inquiry(root)
            self.assertFalse(v["ok"])
            self.assertFalse(v["backup_safe"])
            joined = "\n".join(v["errors"])
            self.assertIn("requires at least 1 primary_sources", joined)
            self.assertIn("duplicate id 'DUP-1'", joined)
            self.assertIn("does not match folder 'redteam-gold'", joined)

    def test_validate_fails_closed_on_secret_or_credential_leak(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inq"
            init_inquiry(root, subject="Leak", lanes=["bedrock"], scope="siso")
            (root / "bedrock" / "corpus.jsonl").write_text(
                json.dumps(sample_record("BG-001", "bedrock", claim="found " + "ghp" + "_12345678901234567890123456 in log")) + "\n",
                encoding="utf-8",
            )
            (root / "bedrock" / "brief.md").write_text("check .credentials/secret for token\n", encoding="utf-8")
            v = validate_inquiry(root)
            self.assertFalse(v["ok"])
            self.assertFalse(v["backup_safe"])
            self.assertGreaterEqual(len(v["leaks"]), 2)

            d = distill_inquiry(root)
            self.assertFalse(d["ok"])

    def test_distill_routes_four_sinks_and_blocks_client_backup(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "client-inq"
            init_inquiry(root, subject="Client Vertical", lanes=["core", "redteam-gold"], scope="client-private")
            (root / "core" / "corpus.jsonl").write_text(
                json.dumps(sample_record("C-1", "core", "bigger_objective", title="100x Operating Margin Engine")) + "\n"
                + json.dumps(sample_record("C-2", "core", "mechanism_design", title="Verified Ledger Switch")) + "\n",
                encoding="utf-8",
            )
            (root / "redteam-gold" / "corpus.jsonl").write_text(
                json.dumps(sample_record("R-1", "redteam-gold", "blind_spot", title="Distribution Bottleneck")) + "\n"
                + json.dumps(sample_record("R-2", "redteam-gold", "frontier_question", title="Minimum Verification Density", primary_sources=[])) + "\n",
                encoding="utf-8",
            )
            out_md = root / "DISTILLATION.md"
            out_json = root / "distillation.json"
            res = distill_inquiry(root, out_md=out_md, out_json=out_json)
            self.assertTrue(res["ok"])
            p = res["payload"]
            self.assertFalse(p["backup_safe"])
            self.assertIsNone(p["backup_repo"])
            self.assertEqual(p["counts"], {"leverage": 1, "objectives": 1, "domain_memory": 1, "library": 1})
            self.assertIn("siso-leverage propose", p["sinks"]["leverage"][0]["leverage_cmd"])
            self.assertTrue(out_md.is_file() and "Founder Approval Required" in out_md.read_text(encoding="utf-8"))
            self.assertTrue(out_json.is_file())

    def test_distill_emits_runnable_leverage_commands_with_no_placeholders(self):
        """Regression (PR #215): 166 commands carried literal <DOMAIN>/<BENCHMARK_ID>, so 0 of 479 entered the pool."""
        import shlex
        import shutil

        from tools.control_plane import leverage as LV

        self.assertEqual(LEVERAGE_DOMAINS, frozenset(LV.DOMAINS))
        atlas = self.leverage_atlas()
        bms = {b["id"]: b["domain"] for b in LV.load_atlas(atlas)["benchmarks"]}
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "inq"
            lanes = ["bedrock", "agent-kit", "ecosystem", "redteam-gold", "misc"]
            init_inquiry(root, subject="SISO Core", lanes=lanes)
            recs = {
                "bedrock": [sample_record("BG-001", "bedrock", "gold_nugget", title="Kernel switch envelope"),
                            sample_record("BG-002", "bedrock", "mechanism_design", title="Mutation floor for invariants",
                                          claim="Raise the mutation kill floor on every property invariant.")],
                "agent-kit": [sample_record("AG-001", "agent-kit", "paradigm_inversion", title="Zero-hint kit")],
                "ecosystem": [sample_record("EG-001", "ecosystem", "asymmetric_bet", title="Primitive adoption bet",
                                            leverage_domain="<DOMAIN>", leverage_target="<BENCHMARK_ID>")],
                "redteam-gold": [sample_record("RT-001", "redteam-gold", "gold_nugget", title="Handback verify gate")],
                "misc": [sample_record("ZZ-001", "misc", "gold_nugget", title="Unrouted lane idea",
                                       leverage_domain="token-burn", leverage_target="BM-TB-BOOT-TAX")],
            }
            for ln, rows in recs.items():
                (root / ln / "corpus.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            res = distill_inquiry(root, out_md=root / "DISTILLATION.md", out_json=root / "distillation.json")
            self.assertTrue(res["ok"], res)
            items = res["payload"]["sinks"]["leverage"]
            self.assertEqual(len(items), 6)
            blob = res["markdown"] + (root / "distillation.json").read_text(encoding="utf-8")
            for ph in ("<DOMAIN>", "<BENCHMARK_ID>"):
                self.assertEqual(blob.count(ph), 0, ph)
            routes = {it["id"]: (it["leverage_domain"], it["leverage_target"], it["leverage_route"]) for it in items}
            self.assertEqual(routes["BG-002"], ("test-mutation", "BM-MUT-FLOOR-GAPS", "keyword"))
            self.assertEqual(routes["AG-001"], ("workflow-shortcuts", "BM-KIT-DISCOVER-M", "lane"))
            self.assertEqual(routes["EG-001"][2], "lane")
            self.assertEqual(routes["ZZ-001"], ("token-burn", "BM-TB-BOOT-TAX", "record"))
            for it in items:
                self.assertIn(it["leverage_target"], bms, it["id"])
                self.assertEqual(bms[it["leverage_target"]], it["leverage_domain"], it["id"])
            # Every emitted command parses and is accepted by the real CLI against a scratch atlas copy.
            lev = Path(td) / "leverage"
            shutil.copytree(atlas, lev)
            env = {**os.environ, "SISO_LEVERAGE_DIR": str(lev)}
            for it in items:
                argv = shlex.split(it["leverage_cmd"])
                self.assertEqual(argv[:2], ["siso-leverage", "propose"])
                r = subprocess.run([sys.executable, str(REPO / "bin" / "siso-leverage"), *argv[1:]],
                                   capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, (it["id"], r.stdout[-400:], r.stderr[-400:]))

    def test_leverage_route_defaults_for_every_lane_and_prefix(self):
        for lane in ("bedrock", "agent-kit", "ecosystem", "redteam-gold", "anything"):
            d, t, _ = leverage_route({"id": "X-1", "lane": lane, "title": "t", "claim": "c"})
            self.assertIn(d, LEVERAGE_DOMAINS)
            self.assertTrue(t.startswith("BM-") and "<" not in t)
        self.assertEqual(leverage_route({"id": "RT-9", "lane": "odd", "title": "t", "claim": "c"})[2], "lane")

    def test_cli_works_from_unrelated_cwd_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as td:
            inq = Path(td) / "cli-run"
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            r1 = subprocess.run(
                [sys.executable, str(BIN), "init", str(inq), "--subject", "CLI Smoke", "--lanes", "alpha,redteam-gold"],
                cwd="/tmp", env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            (inq / "alpha" / "corpus.jsonl").write_text(
                json.dumps(sample_record("A-1", "alpha", "gold_nugget")) + "\n", encoding="utf-8"
            )
            r2 = subprocess.run(
                [sys.executable, str(BIN), "validate", str(inq), "--json"],
                cwd="/tmp", env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue(json.loads(r2.stdout)["backup_safe"])

            r3 = subprocess.run(
                [sys.executable, str(BIN), "distill", str(inq)],
                cwd="/tmp", env=env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertTrue((inq / "DISTILLATION.md").is_file())

    def test_validate_rejects_bool_pass_and_corrupt_manifest_and_works_without_manifest(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. Works without MANIFEST.json (legacy/in-flight inquiry dirs)
            legacy = Path(td) / "legacy-run"
            (legacy / "bedrock").mkdir(parents=True)
            (legacy / "bedrock" / "corpus.jsonl").write_text(
                json.dumps(sample_record("BG-1", "bedrock", "gold_nugget")) + "\n", encoding="utf-8"
            )
            v_ok = validate_inquiry(legacy)
            self.assertTrue(v_ok["ok"], v_ok)
            self.assertTrue(v_ok["backup_safe"])

            # 2. Rejects bool pass_num and malformed MANIFEST.json cleanly
            bad = Path(td) / "bad-run"
            (bad / "bedrock").mkdir(parents=True)
            (bad / "MANIFEST.json").write_text("{not valid json", encoding="utf-8")
            (bad / "bedrock" / "corpus.jsonl").write_text(
                json.dumps(sample_record("BG-1", "bedrock", "gold_nugget", pass_num=True)) + "\n", encoding="utf-8"
            )
            v_bad = validate_inquiry(bad)
            self.assertFalse(v_bad["ok"])
            joined = "\n".join(v_bad["errors"])
            self.assertIn("MANIFEST.json: invalid JSON", joined)
            self.assertIn("pass_num must be int >= 1", joined)


if __name__ == "__main__":
    unittest.main()
