"""Strict unit + CLI tests for Magic-W4D Dim A (context_diet) and Dim D (siso-gh-matrix).

Run directly: python3 tools/context_diet/test_context_diet.py
Also executed in CI via bin/tests/test_context_diet_w4d.py.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
TOOLS = ROOT / "tools"
BIN = ROOT / "bin"

if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from context_diet import agents_dedupe, gh_matrix, read_guard, spill_gc  # noqa: E402

AGENTS_DEDUPE_CLI = str(BIN / "siso-agents-dedupe")
GH_MATRIX_CLI = str(BIN / "siso-gh-matrix")


def _run_cli(argv: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if env:
        clean_env.update(env)
    return subprocess.run(argv, capture_output=True, text=True, env=clean_env, check=False)


class TestAgentsDedupe(unittest.TestCase):
    """Dim A: SHA-256 deduplicator collapses 16 duplicate AGENTS.md files with KV-stable ordering."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt_root = Path(self.tmp.name) / "worktrees"
        self.wt_root.mkdir()

        self.eco_text = "# siso-ecosystem AGENTS\n" + ("Wall: pure core, no I/O.\n" * 120)
        self.siso_text = "# siso AGENTS\n" + ("Rule: reuse existing modules first.\n" * 95)

        # Plant 16 worktrees: 10 copies of siso-ecosystem AGENTS.md + 6 copies of siso AGENTS.md.
        self.eco_paths: list[Path] = []
        for i in range(10):
            d = self.wt_root / "siso-ecosystem" / f"t3-eco-{i:02d}"
            d.mkdir(parents=True)
            f = d / "AGENTS.md"
            f.write_text(self.eco_text, encoding="utf-8")
            self.eco_paths.append(f)

        self.siso_paths: list[Path] = []
        for i in range(6):
            d = self.wt_root / "siso" / f"t3-siso-{i:02d}"
            d.mkdir(parents=True)
            f = d / "AGENTS.md"
            f.write_text(self.siso_text, encoding="utf-8")
            self.siso_paths.append(f)

    def test_collapses_16_duplicates_to_2_unique_hashes_and_reports_savings(self) -> None:
        proc = _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)

        self.assertEqual(data["schema"], "siso.agents-dedupe/1")
        self.assertEqual(data["total_files"], 16)
        self.assertEqual(data["unique_hashes"], 2)
        self.assertEqual(data["duplicate_files"], 14)

        expected_unique = len(self.eco_text.encode()) + len(self.siso_text.encode())
        expected_total = 10 * len(self.eco_text.encode()) + 6 * len(self.siso_text.encode())
        expected_saved = expected_total - expected_unique

        self.assertEqual(data["total_bytes"], expected_total)
        self.assertEqual(data["unique_bytes"], expected_unique)
        self.assertEqual(data["saved_bytes"], expected_saved)
        self.assertEqual(data["saved_tokens"], expected_saved // 4)
        self.assertGreater(data["savings_pct"], 80.0)

        hashes = [g["sha256"] for g in data["groups"]]
        self.assertEqual(hashes, sorted(hashes))
        counts = sorted(g["count"] for g in data["groups"])
        self.assertEqual(counts, [6, 10])

    def test_kv_prefix_and_group_order_stay_identical_across_worktree_add_and_delete(self) -> None:
        base_json = json.loads(
            _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--json"]).stdout
        )
        base_emit = _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--emit"]).stdout
        base_hashes = [g["sha256"] for g in base_json["groups"]]

        # Add 3 new worktrees with lexicographically earlier and later names.
        for repo, wt_name, text in (
            ("siso-ecosystem", "aaa-brand-new-wt", self.eco_text),
            ("siso-ecosystem", "zzz-brand-new-wt", self.eco_text),
            ("siso", "000-earliest-wt", self.siso_text),
        ):
            d = self.wt_root / repo / wt_name
            d.mkdir(parents=True)
            (d / "AGENTS.md").write_text(text, encoding="utf-8")

        added_json = json.loads(
            _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--json"]).stdout
        )
        added_emit = _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--emit"]).stdout

        self.assertEqual(added_json["total_files"], 19)
        self.assertEqual(added_json["unique_hashes"], 2)
        self.assertEqual([g["sha256"] for g in added_json["groups"]], base_hashes)
        self.assertEqual(added_json["kv_prefix_sha256"], base_json["kv_prefix_sha256"])
        self.assertEqual(added_emit, base_emit)

        # Delete the lexicographically first worktree of each repo (shifts canonical_path!).
        (self.wt_root / "siso-ecosystem" / "aaa-brand-new-wt" / "AGENTS.md").unlink()
        (self.wt_root / "siso-ecosystem" / "t3-eco-00" / "AGENTS.md").unlink()
        (self.wt_root / "siso" / "000-earliest-wt" / "AGENTS.md").unlink()
        (self.wt_root / "siso" / "t3-siso-00" / "AGENTS.md").unlink()

        deleted_json = json.loads(
            _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--json"]).stdout
        )
        deleted_emit = _run_cli([AGENTS_DEDUPE_CLI, "--audit-worktrees", str(self.wt_root), "--emit"]).stdout

        self.assertEqual(deleted_json["total_files"], 15)
        self.assertEqual(deleted_json["unique_hashes"], 2)
        self.assertEqual([g["sha256"] for g in deleted_json["groups"]], base_hashes)
        self.assertEqual(deleted_json["kv_prefix_sha256"], base_json["kv_prefix_sha256"])
        self.assertEqual(deleted_emit, base_emit)

    def test_explicit_workspace_roots_and_missing_usage_error(self) -> None:
        roots = [str(self.eco_paths[0].parent), str(self.eco_paths[1].parent), str(self.siso_paths[0])]
        files = agents_dedupe.discover_agents_files(roots)
        rep = agents_dedupe.dedupe_agents_files(files)
        self.assertEqual((rep["total_files"], rep["unique_hashes"], rep["duplicate_files"]), (3, 2, 1))

        bad = _run_cli([AGENTS_DEDUPE_CLI])
        self.assertEqual(bad.returncode, 2)


class TestSpillGC(unittest.TestCase):
    """Dim A: spill_gc trims over-cap spill dirs via LRU while keeping newest files and refusing traversal."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.spill_dir = Path(self.tmp.name) / "siso-spill"
        self.spill_dir.mkdir(mode=0o700)

        # Create .meter.jsonl (protected), 1 stale .tmp file, and 6 blobs of 4,000 B each (24,000 B + 2,000 B tmp).
        self.meter = self.spill_dir / ".meter.jsonl"
        self.meter.write_text('{"ev":"spill","bytes":4000}\n', encoding="utf-8")

        base_t = 1_700_000_000
        self.tmp_blob = self.spill_dir / ".tmp-stale01"
        self.tmp_blob.write_bytes(b"t" * 2000)
        os.utime(self.tmp_blob, (base_t + 999, base_t + 999))  # even if newer, .tmp-* evicts before blobs

        self.blobs: list[Path] = []
        for idx in range(6):
            p = self.spill_dir / f"{idx:016x}"
            p.write_bytes(bytes([65 + idx]) * 4000)
            ts = base_t + idx * 100
            os.utime(p, (ts, ts))
            self.blobs.append(p)

        # Plant a symlink pointing outside the spill dir — spill_gc MUST NOT follow or delete it.
        self.outside = Path(self.tmp.name) / "outside-keep.txt"
        self.outside.write_text("do-not-touch", encoding="utf-8")
        self.symlink = self.spill_dir / "deadbeef00000000"
        self.symlink.symlink_to(self.outside)

    def test_dry_run_plans_without_deleting_and_real_run_enforces_cap_keeping_newest(self) -> None:
        cap = 10_000  # enough for 2 newest blobs (8,000 B), must evict .tmp + 4 oldest blobs
        dry = spill_gc.enforce_cap(str(self.spill_dir), max_bytes=cap, dry_run=True)
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["bytes_before"], 26_000)
        self.assertLessEqual(dry["bytes_after"], cap)
        self.assertEqual(dry["evicted_count"], 5)
        # All files still exist on disk after --dry-run.
        self.assertTrue(self.tmp_blob.exists())
        self.assertTrue(all(p.exists() for p in self.blobs))

        applied = spill_gc.enforce_cap(str(self.spill_dir), max_bytes=cap, dry_run=False)
        self.assertFalse(applied["dry_run"])
        self.assertLessEqual(applied["bytes_after"], cap)
        self.assertEqual(applied["bytes_after"], 8_000)
        self.assertEqual(applied["evicted_count"], 5)
        self.assertEqual(applied["kept_count"], 2)

        # Oldest 4 blobs and stale .tmp evicted; newest 2 blobs preserved intact!
        self.assertFalse(self.tmp_blob.exists())
        for old in self.blobs[:4]:
            self.assertFalse(old.exists(), f"expected {old.name} to be evicted")
        for newest in self.blobs[4:]:
            self.assertTrue(newest.exists(), f"expected newest {newest.name} to be kept")

        # Protected .meter.jsonl and outside symlink target stay completely untouched!
        self.assertTrue(self.meter.exists())
        self.assertTrue(self.symlink.is_symlink())
        self.assertEqual(self.outside.read_text(encoding="utf-8"), "do-not-touch")

    def test_refuses_path_traversal_symlink_dir_and_protected_roots(self) -> None:
        for bad_path in (
            f"{self.spill_dir}/../outside",
            "../siso-spill",
            "/",
            os.path.expanduser("~"),
            "/tmp",
            "",
        ):
            with self.subTest(bad_path=bad_path):
                with self.assertRaises(ValueError):
                    spill_gc.enforce_cap(bad_path, max_mb=1, dry_run=True)

        # Symlinked target directory itself must be refused.
        link_dir = Path(self.tmp.name) / "link-to-spill"
        link_dir.symlink_to(self.spill_dir)
        with self.assertRaises(ValueError):
            spill_gc.enforce_cap(str(link_dir), max_mb=1, dry_run=True)

        # CLI exits non-zero (2) on path traversal.
        rc = spill_gc.main(["--dir", f"{self.spill_dir}/..", "--max-mb", "1", "--dry-run"])
        self.assertEqual(rc, 2)


class TestReadGuard(unittest.TestCase):
    """Dim A: read_guard flags >16 KB unwindowed reads and recommends exact slices/lookups."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.big_py = Path(self.tmp.name) / "engine_core.py"
        self.big_py.write_text(
            "def compute_budget(items):\n    return sum(items)\n\n" + ("# filler line for size test\n" * 800),
            encoding="utf-8",
        )
        self.big_md = Path(self.tmp.name) / "architecture.md"
        self.big_md.write_text("# Architecture\n" + ("Design notes line.\n" * 1200), encoding="utf-8")
        self.small_py = Path(self.tmp.name) / "tiny.py"
        self.small_py.write_text("x = 1\n", encoding="utf-8")
        self.env_file = Path(self.tmp.name) / ".env.local"
        self.env_file.write_text("X=1\n" * 6000, encoding="utf-8")

    def test_flags_oversized_unwindowed_code_and_doc_reads(self) -> None:
        res_code = read_guard.inspect_read({"Path": str(self.big_py)})
        self.assertTrue(res_code["flagged"])
        self.assertEqual(res_code["file_kind"], "code")
        self.assertEqual(res_code["recommended_window"]["StartLine"], 1)
        self.assertEqual(res_code["recommended_window"]["EndLine"], 200)
        self.assertTrue(any("siso-codegraph find compute_budget" in c for c in res_code["recommended_commands"]))

        res_doc = read_guard.inspect_read({"Path": str(self.big_md)})
        self.assertTrue(res_doc["flagged"])
        self.assertEqual(res_doc["file_kind"], "doc")
        self.assertTrue(any("siso vault find architecture" in c for c in res_doc["recommended_commands"]))

    def test_allows_windowed_small_and_secret_reads(self) -> None:
        self.assertFalse(read_guard.inspect_read({"Path": str(self.big_py), "StartLine": 1, "EndLine": 100})["flagged"])
        self.assertFalse(read_guard.inspect_read({"file_path": str(self.big_py), "offset": 1, "limit": 50})["flagged"])
        self.assertFalse(read_guard.inspect_read({"Path": str(self.small_py)})["flagged"])
        secret_res = read_guard.inspect_read({"Path": str(self.env_file)})
        self.assertFalse(secret_res["flagged"])
        self.assertEqual(secret_res["reason"], "secret_path_skipped")


class TestGhMatrix(unittest.TestCase):
    """Dim D: siso-gh-matrix hard fail-closed privacy wall + valid $0 public dry-run plan."""

    def setUp(self) -> None:
        overlay = tempfile.TemporaryDirectory()
        self.addCleanup(overlay.cleanup)
        Path(overlay.name, "factory/overlay").mkdir(parents=True)
        Path(overlay.name, "factory/overlay/tools-gh_matrix.json").write_text(json.dumps({"forbidden_orgs": ["acme"], "deny": {"client-name": r"(?i)\bacme\b"}}))
        patched = mock.patch.dict(os.environ, SISO_OVERLAY=overlay.name)
        patched.start()
        self.addCleanup(patched.stop)

    def test_a_private_checkout_without_client_names_dispatches_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.object(gh_matrix, "PRIVATE", {}), mock.patch.object(gh_matrix, "ROOT", td), \
                mock.patch.object(gh_matrix, "execute_plan", return_value={"shards": 1, "repo": "r", "workflow": "w", "ref": "m"}) as run, \
                mock.patch("builtins.print"):
            argv = ["--repo", "siso-os/siso-ecosystem", "--workflow", "one-pass.yml", "--shards", "1"]
            Path(td, "factory/overlay").mkdir(parents=True)
            self.assertEqual(gh_matrix.main(argv), gh_matrix.EXIT_PRIVACY_BLOCK)
            run.assert_not_called()
            gh_matrix.main([*argv, "--dry-run"])
            run.assert_called_once()

    def test_blocks_private_and_non_allowlisted_repos_fail_closed(self) -> None:
        blocked_repos = (
            "acme/shop",
            "sisodias/siso",
            "sisodias/siso-omarchy",
            "sisolabs/private-thing",
            "other-org/public-repo",
            "siso-os/../acme/shop",
        )
        for repo in blocked_repos:
            with self.subTest(repo=repo):
                proc = _run_cli([
                    GH_MATRIX_CLI,
                    "--repo", repo,
                    "--workflow", "one-pass.yml",
                    "--ref", "main",
                    "--shards", "4",
                    "--dry-run",
                ])
                self.assertEqual(proc.returncode, gh_matrix.EXIT_PRIVACY_BLOCK, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "")
                self.assertIn("BLOCKED", proc.stderr)

    def test_blocks_secrets_client_names_emails_and_tailscale_ips_fail_closed(self) -> None:
        # Construct synthetic test secret shapes dynamically so no raw credential literal sits in source.
        gh_tok = "ghp_" + "A" * 24
        sk_tok = "sk-" + "proj-" + "B" * 24
        aws_key = "AKIA" + "9" * 16
        pem_hdr = "-----BEGIN " + "PRIVATE KEY-----"
        tailscale_ip = "100.64." + "0.42"

        bad_inputs = (
            ("gh-token", f"note={gh_tok}", gh_tok),
            ("sk-key", f"note={sk_tok}", sk_tok),
            ("aws-key", f"note={aws_key}", aws_key),
            ("pem", f"note={pem_hdr}", pem_hdr),
            ("client-name", "target=acme-shop", None),
            ("private-org", "target=sisodias", None),
            ("email", "contact=dev.person@example.com", None),
            ("tailscale-ip", f"host={tailscale_ip}", None),
            ("tailscale-dns", "host=mini.tail1234.ts.net", None),
            ("secret-key-name", "api_token=benignvalue", None),
        )
        for label, kv, must_not_echo in bad_inputs:
            with self.subTest(case=label):
                proc = _run_cli([
                    GH_MATRIX_CLI,
                    "--repo", "siso-os/siso-ecosystem",
                    "--workflow", "one-pass.yml",
                    "--ref", "main",
                    "--shards", "2",
                    "--input", kv,
                    "--dry-run",
                ])
                self.assertEqual(proc.returncode, gh_matrix.EXIT_PRIVACY_BLOCK, proc.stdout + proc.stderr)
                self.assertEqual(proc.stdout.strip(), "")
                self.assertIn("BLOCKED", proc.stderr)
                if must_not_echo:
                    self.assertNotIn(must_not_echo, proc.stderr)

    def test_enforces_github_pro_40_runner_concurrency_cap(self) -> None:
        over = _run_cli([
            GH_MATRIX_CLI,
            "--repo", "siso-os/siso-ecosystem",
            "--workflow", "one-pass.yml",
            "--shards", "41",
            "--dry-run",
        ])
        self.assertEqual(over.returncode, gh_matrix.EXIT_PRIVACY_BLOCK)
        self.assertIn("40", over.stderr)

        zero = _run_cli([
            GH_MATRIX_CLI,
            "--repo", "siso-os/siso-ecosystem",
            "--workflow", "one-pass.yml",
            "--shards", "0",
            "--dry-run",
        ])
        self.assertEqual(zero.returncode, gh_matrix.EXIT_USAGE)

    def test_emits_valid_dispatch_json_for_public_siso_os_repo_in_dry_run(self) -> None:
        proc = _run_cli([
            GH_MATRIX_CLI,
            "--repo", "siso-os/siso-ecosystem",
            "--workflow", "one-pass.yml",
            "--ref", "main",
            "--shards", "4",
            "--sweep", "rattle",
            "--input", "seed=42",
            "--dry-run",
        ])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        plan = json.loads(proc.stdout)

        self.assertEqual(plan["schema"], "siso.gh-matrix/1")
        self.assertEqual(plan["mode"], "dry-run")
        self.assertEqual(plan["repo"], "siso-os/siso-ecosystem")
        self.assertEqual(plan["workflow"], "one-pass.yml")
        self.assertEqual(plan["ref"], "main")
        self.assertEqual(plan["shards"], 4)
        self.assertEqual(plan["concurrency_cap"], 40)
        self.assertEqual(plan["runner_tier"], "github-pro-public-free")
        self.assertEqual(plan["cost_usd"], 0)
        self.assertTrue(plan["privacy_checks"]["repo_allowlisted"])
        self.assertTrue(plan["privacy_checks"]["payload_clean"])
        self.assertTrue(plan["privacy_checks"]["concurrency_within_cap"])

        self.assertEqual(len(plan["dispatches"]), 4)
        for idx, item in enumerate(plan["dispatches"], 1):
            self.assertEqual(item["shard_index"], idx)
            self.assertEqual(item["shard_total"], 4)
            self.assertEqual(item["inputs"]["seed"], "42")
            self.assertEqual(item["inputs"]["sweep"], "rattle")
            self.assertEqual(item["inputs"]["shard_index"], str(idx))
            self.assertEqual(item["inputs"]["shard_total"], "4")
            self.assertEqual(
                item["command"][:7],
                ["gh", "workflow", "run", "one-pass.yml", "--repo", "siso-os/siso-ecosystem", "--ref"],
            )

        # Max valid GitHub Pro ceiling (40 shards) succeeds cleanly in --dry-run.
        max_proc = _run_cli([
            GH_MATRIX_CLI,
            "--repo", "siso-os/siso-ecosystem",
            "--workflow", "mutation-shards.yml",
            "--shards", "40",
            "--dry-run",
        ])
        self.assertEqual(max_proc.returncode, 0, max_proc.stderr)
        max_plan = json.loads(max_proc.stdout)
        self.assertEqual(len(max_plan["dispatches"]), 40)


if __name__ == "__main__":
    unittest.main()
