"""Offline tests for:
1. `siso-codegraph salvage` (unwired-gold vs superseded-salvage vs pure-cruft + git why-it-died + MCP tool)
2. Bedrock Source -> Release -> Installed -> Consumer adoption check (`siso-bets adoption-check`) + stale control
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))

from codegraph import db as cg_db, indexer as cg_indexer, mcp as cg_mcp, salvage as cg_salvage  # noqa: E402
from control_plane import bedrock_adoption as BA, bets_cli as BCLI  # noqa: E402


def _git(repo, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-c", "init.defaultBranch=main", *args],
        cwd=repo, env=env, check=True, capture_output=True, text=True,
    )


def _commit(repo, files, msg="init"):
    repo = Path(repo)
    if not (repo / ".git").exists():
        repo.mkdir(parents=True, exist_ok=True)
        _git(repo, "init", "-q")
    for rel, body in files.items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", msg)


def _head(repo):
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


# A verify workflow exactly as Bedrock's kit stamps it for a consumer (rendered by packages/kit at v2.11.41, Bedrock
# pinned at STAMP_REF), not packages/teeth/templates: the adoption check must pass the real stamp and nothing broken.
STAMP = (Path(__file__).resolve().parent / "fixtures" / "bedrock-kit-verify-stamp.yml").read_text(encoding="utf-8")
STAMP_REF = "0" * 40


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _consumer(repo, version, ref, workflow, stamp=None, stamped=None):
    """A consumer at one commit: its kit.lock (hashing `stamped`, default the workflow) and its verify workflow."""
    files = {"kit.lock": json.dumps({"kitVersion": version, "bedrockRef": ref,
                                     "files": {BA.VERIFY_YML: stamp or _sha(stamped or workflow)}})}
    if workflow is not None:
        files[BA.VERIFY_YML] = workflow
    _commit(repo, files)


class TestCodegraphSalvage(unittest.TestCase):
    def test_classifies_unwired_gold_superseded_salvage_and_pure_cruft(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "demo"
            _commit(repo, {
                # Active live module that supersedes legacy/cache.ts
                "packages/core/cache.ts": (
                    "export function getCached(k: string) { return k; }\n"
                ),
                "packages/core/app.ts": (
                    "import { getCached } from './cache.ts';\n"
                    "export function runApp() { return getCached('x'); }\n"
                ),
                # 1. UNWIRED GOLD: substantial infra module with sibling test & 0 importers!
                "packages/remote/remote-cache.ts": (
                    "// Content-addressed remote proof cache backed by SQLite + HTTP.\n"
                    "import { DatabaseSync } from 'node:sqlite';\n"
                    "import { createServer } from 'node:http';\n"
                    "const ENDPOINT = process.env.SISO_REMOTE_CACHE_URL || '';\n"
                    "export class RemoteProofCache {\n"
                    + "".join(f"  step{i}() {{ return {i} + ENDPOINT.length; }}\n" for i in range(45))
                    + "}\n"
                    "export function createCachePool(db: DatabaseSync) { return [db, createServer]; }\n"
                ),
                "packages/remote/remote-cache.test.ts": (
                    "export function testRemoteCache() { return true; }\n"
                ),
                # 2. SUPERSEDED SALVAGE: older legacy copy of cache.ts with substantial logic
                "legacy/cache.ts": (
                    "// Earlier LRU cache prototype with sqlite eviction notes.\n"
                    "export class LegacyCache {\n"
                    + "".join(f"  m{i}() {{ return {i}; }}\n" for i in range(42))
                    + "}\n"
                ),
                # 3. PURE CRUFT: small unreferenced helper
                "packages/misc/tiny-unused.ts": (
                    "export function unusedTinyHelper(x: number) {\n"
                    + "".join(f"  x += {i};\n" for i in range(16))
                    + "  return x;\n}\n"
                ),
            }, msg="feat: add remote proof cache and legacy prototype")

            db_path = str(base / "cg.sqlite")
            con = cg_db.connect(db_path)
            try:
                cg_indexer.index(con, [{"name": "demo", "root": str(repo), "include": None}], workers=1)
                res = cg_salvage.salvage(con, repo="demo", min_lines=10, top=20, include_git=True)
            finally:
                con.close()

            by_path = {x["relpath"]: x for x in res["items"]}
            self.assertIn("packages/remote/remote-cache.ts", by_path)
            gold = by_path["packages/remote/remote-cache.ts"]
            self.assertEqual(gold["disposition"], "unwired-gold")
            self.assertIn("Content-addressed remote proof cache", gold["purpose"])
            self.assertIn("SISO_REMOTE_CACHE_URL", gold["env_vars"])
            self.assertIn("built-never-wired", gold["why_it_died"])
            self.assertTrue(gold["has_sibling_test"])

            self.assertIn("legacy/cache.ts", by_path)
            sup = by_path["legacy/cache.ts"]
            self.assertEqual(sup["disposition"], "superseded-salvage")
            self.assertIn("superseded-by-live-owner", sup["why_it_died"])
            self.assertTrue(any("packages/core/cache.ts" in r for r in sup["live_replacements"]))

            self.assertIn("packages/misc/tiny-unused.ts", by_path)
            self.assertEqual(by_path["packages/misc/tiny-unused.ts"]["disposition"], "pure-cruft")

            # Verify catalog + markdown writer and MCP dispatch
            cat_path = str(base / "salvage.json")
            md_path = str(base / "SALVAGE.md")
            written = cg_salvage.write_catalog(res, cat_path, md_path)
            self.assertEqual(set(written), {"catalog", "markdown"})
            self.assertIn("Unwired Gold", Path(md_path).read_text(encoding="utf-8"))

            srv = cg_mcp.Server(db_path)
            reply = srv.handle({
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "codegraph_salvage", "arguments": {"repo": "demo", "format": "json"}},
            })
            payload = json.loads(reply["result"]["content"][0]["text"])
            self.assertEqual(payload["counts"]["unwired-gold"], 1)


class TestRetiredBetRanker(unittest.TestCase):
    def test_retired_subcommands_exit_2_without_import_errors(self):
        import contextlib, io
        for cmd in ("rank", "claim", "status", "record"):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(BCLI.main([cmd]), 2)
            self.assertIn("retired", err.getvalue())


class TestBedrockAdoptionCheck(unittest.TestCase):
    def test_verifies_source_to_installed_chain_anonymized_cohorts_and_stale_control(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            _commit(home / "Projects/siso-ecosystem", {
                "package.json": json.dumps({"name": "@siso/ecosystem", "version": "2.11.39"}),
                "packages/teeth/templates/verify.yml": "concurrency:\n  group: verify-${{ github.ref }}\n",
            })
            _commit(home / "Projects/siso-world-graph", {
                "kit.lock": json.dumps({"kitVersion": "2.11.36", "bedrockRef": "a" * 40}),
                ".github/workflows/verify.yml": "concurrency:\n  group: verify-${{ github.ref }}\n",
            })
            src = _head(home / "Projects/siso-ecosystem")
            good = STAMP.replace(STAMP_REF, src).replace(
                BA._PER_COMMIT_GROUP, "verify-${{ github.event_name == 'pull_request' && github.ref || github.sha }}")
            _consumer(home / "Projects/siso-token-factory", "2.11.39", src, good)
            caps = home / "capabilities.json"
            caps.write_text(json.dumps({
                "repos": {
                    "bedrock": {"path": "Projects/siso-ecosystem", "rev": "HEAD"},
                    "worldGraph": {"path": "Projects/siso-world-graph", "rev": "HEAD"},
                    "tokenFactory": {"path": "Projects/siso-token-factory", "rev": "HEAD"},
                    "missingRepo": {"path": "Projects/not-cloned", "rev": "HEAD"},
                }
            }), encoding="utf-8")

            cohorts = [
                {"cohort_id": "cohort-frozen-1", "frozen": True, "installed_kit": "2.11.30"},
                {"cohort_id": "cohort-dev-1", "installed_kit": "2.11.39", "consumer_verified": False},
            ]
            rep = BA.check_bedrock_adoption(root=home, capabilities_path=caps, cohorts=cohorts)
            self.assertTrue(rep["stale_control"]["passed"])
            self.assertTrue(rep["source"]["template_w4_trunk_conflation"])
            by_cohort = {c["cohort"]: c for c in rep["consumers"]}

            # Stale consumer with W4 bug stays advisory
            self.assertEqual(by_cohort["internal-worldGraph"]["status"], "stale")
            self.assertEqual(by_cohort["internal-worldGraph"]["enforcement_tier"], "advisory")
            self.assertTrue(by_cohort["internal-worldGraph"]["w4_trunk_conflation"])
            # Up-to-date consumer without W4 bug is gating-ready
            self.assertEqual(by_cohort["internal-tokenFactory"]["status"], "current")
            self.assertEqual(by_cohort["internal-tokenFactory"]["enforcement_tier"], "gating")
            # Absent checkout -> unknown (advisory), never silently current
            self.assertEqual(by_cohort["internal-missingRepo"]["status"], "unknown")
            # Frozen and unverified external cohorts stay advisory with anonymized IDs only
            self.assertEqual(by_cohort["cohort-frozen-1"]["status"], "frozen")
            self.assertEqual(by_cohort["cohort-dev-1"]["enforcement_tier"], "advisory")


class TestBedrockAdoptionControls(unittest.TestCase):
    """The adoption check against one correct consumer and a broken twin per link, on synthetic git objects only."""

    def _report(self, home, names, bedrock_rev="HEAD"):
        caps = home / "capabilities.json"
        repos = {"bedrock": {"path": "Projects/siso-ecosystem", "rev": bedrock_rev}}
        repos.update({n: {"path": f"Projects/{n}", "rev": "HEAD"} for n in names})
        caps.write_text(json.dumps({"repos": repos}), encoding="utf-8")
        rep = BA.check_bedrock_adoption(root=home, capabilities_path=caps)
        return rep, {c["cohort"].removeprefix("internal-"): c for c in rep["consumers"]}

    def _source(self, home):
        _commit(home / "Projects/siso-ecosystem", {
            "package.json": json.dumps({"name": "@siso/ecosystem", "version": "2.11.41"}),
            "packages/teeth/templates/verify.yml": f"concurrency:\n  group: {BA._PER_COMMIT_GROUP}\n",
            "packages/kit/kit.ts": "concurrency:\n  group: verify-\\${{ github.workflow }}-\\${{ github.sha }}\n",
        })
        return _head(home / "Projects/siso-ecosystem")

    def test_only_the_real_stamp_is_gating_and_each_broken_twin_names_its_blocker(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            src = self._source(home)

            def wf(ref=src, group=BA._PER_COMMIT_GROUP):
                return STAMP.replace(STAMP_REF, ref).replace(BA._PER_COMMIT_GROUP, group)

            twins = {
                "control": ("2.11.41", src, wf(), None, None, None),
                "missingWorkflow": ("2.11.41", src, None, None, wf(), "verify_workflow_missing"),
                "wrongRef": ("2.11.41", "2" * 40, wf("2" * 40), None, None, "kit_lock_bedrock_ref_not_in_source_history"),
                "splitPin": ("2.11.41", src, wf("3" * 40), None, None, "workflow_bedrock_ref_differs_from_kit_lock"),
                "driftedHash": ("2.11.41", src, wf(), "4" * 64, None, "verify_workflow_differs_from_its_stamp"),
                "otherPrefix": ("2.11.41", src, wf(group="ci-${{ github.ref }}"), None, None, "trunk_commits_share_concurrency_key"),
                "staleKit": ("2.11.36", src, wf(), None, None, "kit_lock_behind_source (2.11.36 < 2.11.41)"),
                "staleGroup": ("2.11.41", src, wf(group="verify-${{ github.ref }}"), None, None, "trunk_commits_share_concurrency_key"),
            }
            for name, (version, ref, workflow, stamp, stamped, _) in twins.items():
                _consumer(home / "Projects" / name, version, ref, workflow, stamp, stamped)
            rep, by = self._report(home, twins)
            self.assertTrue(rep["controls"]["passed"], rep["controls"])
            self.assertTrue(rep["stale_control"]["passed"])
            self.assertEqual(sorted(n for n, c in by.items() if c["enforcement_tier"] == "gating"), ["control"])
            self.assertEqual(by["control"]["blockers"], [])
            for name, (*_, blocker) in twins.items():
                if blocker is not None:
                    self.assertIn(blocker, by[name]["blockers"], name)
                    self.assertEqual(by[name]["enforcement_tier"], "advisory", name)
            self.assertFalse(rep["source"]["kit_stamp_w4_trunk_conflation"])
            self.assertFalse(rep["source"]["template_w4_trunk_conflation"])

            # The same good consumer measured against a Bedrock revision that does not exist: unknown, never ready.
            rep, by = self._report(home, ["control"], bedrock_rev="9" * 40)
            self.assertEqual(rep["source"]["version"], "unknown")
            self.assertEqual(by["control"]["enforcement_tier"], "advisory")
            self.assertIn("bedrock_source_unknown", by["control"]["blockers"])

    def test_a_blind_evaluator_fails_its_controls_and_no_consumer_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            src = self._source(home)
            _consumer(home / "Projects/control", "2.11.41", src, STAMP.replace(STAMP_REF, src))
            with mock.patch.object(BA, "_trunk_blockers", lambda _workflow: []):
                controls = BA.adoption_controls()
                rep, by = self._report(home, ["control"])
            self.assertFalse(controls["passed"])
            self.assertTrue(controls["cases"]["refWideGroup"]["gating"], "the blind evaluator calls a ref-wide group ready")
            self.assertFalse(rep["stale_control"]["passed"])
            self.assertEqual(by["control"]["enforcement_tier"], "advisory")
            self.assertIn("adoption_check_controls_failed", by["control"]["blockers"])
            self.assertEqual(BA.check_bedrock_adoption(root=home, capabilities_path=home / "capabilities.json")
                             ["summary"]["gating_ready"], 1, "with the real evaluator the same consumer gates")

    def test_concurrency_groups_are_evaluated_like_actions_and_unreadable_ones_never_pass(self):
        ctx = BA._push_ctx("a" * 40, 1)
        self.assertEqual(BA._gh_render("v-${{ github.event_name == 'pull_request' && github.ref || github.sha }}", ctx),
                         "v-" + "a" * 40)
        self.assertEqual(BA._gh_render("${{ github.event.pull_request.number || github.sha }}", ctx), "a" * 40)
        self.assertEqual(BA._gh_render("${{ !(github.event_name == 'PUSH') }}", ctx), "false")
        for bad in ("format('{0}', github.ref)", "vars.SOMETHING", "github.sha ||", "(github.sha"):
            with self.assertRaises(ValueError, msg=bad):
                BA._gh_eval(bad, ctx)
        self.assertEqual(BA._trunk_blockers("concurrency: ci-${{ github.ref }}\n"), ["trunk_commits_share_concurrency_key"])
        self.assertEqual(BA._trunk_blockers("concurrency: { group: 'x-${{ github.ref }}', cancel-in-progress: true }\n"),
                         ["trunk_commits_share_concurrency_key"])
        self.assertEqual(BA._trunk_blockers("jobs:\n  a:\n    concurrency:\n      group: a-${{ github.run_id }}\n"), [])
        self.assertEqual(BA._trunk_blockers("concurrency:\n  group: v-${{ format('{0}', github.ref) }}\n"),
                         ["concurrency_group_unreadable"])
        self.assertEqual(BA._trunk_blockers("name: verify\n"), [], "no concurrency setting queues nothing")


if __name__ == "__main__":
    unittest.main()
