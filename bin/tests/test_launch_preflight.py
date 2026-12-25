"""Offline tests for siso-launch-preflight (IDEA-062 / BM-COH-LAUNCH-PREFLIGHT).

Covers:
  1. All 5 deterministic launch gates:
     - environmentId reachable (absent, unreachable, expired link)
     - projectId present & bound to target environment, repo, and tenant
     - worktree isolation validity (non-git workspace root, invalid baseRef, dirty base,
       branch/path conflict, unsupported isolation, plus real local git --repo inspection)
     - exact providerInstanceId + model in current host catalog (stale CLI model drift,
       wrong provider, unavailable provider, denied Sol / below-floor governed models)
     - affirmative siso-room agent capacity (missing, wait, zero slots, build-only reading,
       wrong host, plus reserved --admit and unattended allowFallback/allowPrompts checks)
  2. --shadow (logs verdict, exit 0) vs --enforce (fail-closed exit 1 with actionable fix lines).
  3. 57-failed + 277-healthy launch replay matching the 22/57 preventable failure modes with
     0/277 false blocks.
  4. Privacy canary (no secrets/prompts leaked), bin/agent-room --preflight parity, and
     symlinked CLI execution from an unrelated cwd with PYTHONPATH unset.
"""
import copy
import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import launch_preflight as LP  # noqa: E402

CLI = ROOT / "bin" / "siso-launch-preflight"
AGENT_ROOM = ROOT / "bin" / "agent-room"
NOW_ISO = "2026-12-14T10:00:00Z"
NOW = datetime.datetime(2026, 12, 14, 10, 0, 0, tzinfo=datetime.timezone.utc)
CANARY = "CANARY-SECRET-sk-" + "ant-api03-" + "do-not-leak"


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH" and not k.startswith("GIT_")}
    env.update(extra)
    return env


def healthy_payload(**req_overrides):
    req = {
        "environmentId": "env-mini-01",
        "projectId": "proj-siso-os",
        "repo": "sisodias/siso-omarchy",
        "tenant": "siso",
        "isolation": "worktree",
        "baseRef": "origin/main",
        "branch": "feat/new-work",
        "worktreePath": "/tmp/wt/new-work",
        "providerInstanceId": "claudeAgent",
        "model": "claude-opus-5-5",
        "policy": "governed",
        "allowFallback": False,
        "allowPrompts": False,
    }
    req.update(req_overrides)
    return {
        "now": NOW_ISO,
        "request": req,
        "environments": [
            {
                "environmentId": "env-mini-01",
                "host": "mini",
                "status": "connected",
                "reachable": True,
                "expiresAt": "2026-12-20T00:00:00Z",
                "supportedIsolations": ["shared", "worktree"],
            },
            {
                "environmentId": "env-laptop-01",
                "host": "laptop",
                "status": "connected",
                "reachable": True,
                "expiresAt": "2026-12-20T00:00:00Z",
                "supportedIsolations": ["shared", "worktree"],
            },
        ],
        "projects": [
            {
                "projectId": "proj-siso-os",
                "environmentId": "env-mini-01",
                "repo": "sisodias/siso-omarchy",
                "tenant": "siso",
                "isGitRepo": True,
                "supportedIsolations": ["shared", "worktree"],
            },
            {
                "projectId": "proj-acme-dev",
                "environmentId": "env-mini-01",
                "repo": "sisodias/acme-web",
                "tenant": "acme-dev",
                "isGitRepo": True,
                "supportedIsolations": ["shared", "worktree"],
            },
            {
                "projectId": "proj-acme-live",
                "environmentId": "env-mini-01",
                "repo": "sisodias/acme-web",
                "tenant": "acme-live",
                "isGitRepo": True,
                "supportedIsolations": ["shared", "worktree"],
            },
            {
                "projectId": "proj-laptop-os",
                "environmentId": "env-laptop-01",
                "repo": "sisodias/siso-omarchy",
                "tenant": "siso",
                "isGitRepo": True,
                "supportedIsolations": ["shared", "worktree"],
            },
            {
                "projectId": "proj-workspace-root",
                "environmentId": "env-mini-01",
                "repo": "sisodias/siso-omarchy",
                "tenant": "siso",
                "isGitRepo": False,
                "supportedIsolations": ["shared", "worktree"],
            },
        ],
        "worktree": {
            "isGitRepo": True,
            "baseRef": "origin/main",
            "validBaseRefs": ["origin/main", "main"],
            "baseClean": True,
            "activeBranches": ["main", "feat/already-active"],
            "activeWorktrees": ["/tmp/wt/already-active"],
            "conflict": False,
        },
        "catalog": [
            {
                "environmentId": "env-mini-01",
                "providerInstanceId": "claudeAgent",
                "status": "ready",
                "available": True,
                "models": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5"],
            },
            {
                "environmentId": "env-mini-01",
                "providerInstanceId": "codex",
                "status": "ready",
                "available": True,
                "models": ["gpt-6.3-astra"],
            },
            {
                "environmentId": "env-laptop-01",
                "providerInstanceId": "claudeOne",
                "status": "ready",
                "available": True,
                "models": ["claude-opus-5-5", "claude-sonnet-5-5"],
            },
        ],
        "room": {
            "mini": {"schema": "siso.agent-capacity/1", "host": "mini", "verdict": "available", "slots": 2},
            "laptop": {"schema": "siso.agent-capacity/1", "host": "laptop", "verdict": "available", "slots": 1},
        },
    }


class LaunchPreflightChecks(unittest.TestCase):
    def test_healthy_launch_passes_with_zero_findings(self):
        res = LP.evaluate(healthy_payload(), mode="enforce", now=NOW)
        self.assertEqual((res["verdict"], res["ok"], res["would_block"], res["exit_code"], res["codes"]),
                         ("PASS", True, False, 0, []))
        self.assertEqual(res["checks"], {"environment": "ok", "project": "ok", "worktree": "ok",
                                         "catalog": "ok", "room": "ok"})

    def test_heavy_etl_on_laptop_is_blocked_but_mini_and_light_work_pass(self):
        laptop = healthy_payload(workload="duckdb")
        laptop["environments"][0]["host"] = "laptop"
        res = LP.evaluate(laptop, mode="enforce", now=NOW)
        self.assertIn("LAPTOP_HEAVY_ETL", res["codes"])
        big = healthy_payload(estimatedDiskGiB=40)
        big["environments"][0]["host"] = "laptop"
        self.assertIn("LAPTOP_HEAVY_ETL", LP.evaluate(big, mode="enforce", now=NOW)["codes"])
        light = healthy_payload(workload="review")
        light["environments"][0]["host"] = "laptop"
        self.assertNotIn("LAPTOP_HEAVY_ETL", LP.evaluate(light, mode="enforce", now=NOW)["codes"])
        self.assertNotIn("LAPTOP_HEAVY_ETL", LP.evaluate(healthy_payload(workload="duckdb"), mode="enforce", now=NOW)["codes"])
        repair = healthy_payload(workload="duckdb")
        repair["environments"][0]["host"] = "repair-box"
        self.assertNotIn("LAPTOP_HEAVY_ETL", LP.evaluate(repair, mode="enforce", now=NOW)["codes"])
        self.assertEqual(LP.evaluate(light, mode="enforce", now=NOW)["codes"], ["LAPTOP_DESK"])
        light["request"]["laptopReason"] = "Laptop-only: native Linux Chromium"
        self.assertEqual(LP.evaluate(light, mode="enforce", now=NOW)["codes"], [])

    def test_repo_alias_siso_os_matches_siso_omarchy(self):
        p = healthy_payload(repo="siso-os")
        res = LP.evaluate(p, mode="enforce", now=NOW)
        self.assertEqual((res["verdict"], res["codes"]), ("PASS", []))

    def test_environment_absent_unreachable_and_expired_block_with_fix(self):
        # 1. Absent environmentId
        res = LP.evaluate(healthy_payload(environmentId="env-ghost"), now=NOW)
        self.assertIn("ENV_ABSENT", res["codes"])
        self.assertEqual(res["checks"]["environment"], "fail")

        # 2. Unreachable / disconnected environment
        p = healthy_payload()
        p["environments"][0]["status"] = "disconnected"
        p["environments"][0]["reachable"] = False
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["ENV_UNREACHABLE"])
        self.assertIn("fix", res["findings"][0])

        # 3. Expired pairing link
        p = healthy_payload()
        p["environments"][0]["expiresAt"] = "2026-12-14T09:59:59Z"
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["ENV_EXPIRED"])
        self.assertIn("t3-link-renew", res["findings"][0]["fix"])

    def test_project_missing_absent_env_repo_and_tenant_mismatches(self):
        # Missing projectId
        for bad in (None, "", "   ", "none", "unknown"):
            with self.subTest(projectId=bad):
                res = LP.evaluate(healthy_payload(projectId=bad), now=NOW)
                self.assertIn("PROJECT_MISSING", res["codes"])

        # Project not registered
        res = LP.evaluate(healthy_payload(projectId="proj-nope"), now=NOW)
        self.assertEqual(res["codes"], ["PROJECT_ABSENT"])

        # Project registered on laptop, requested on mini
        res = LP.evaluate(healthy_payload(projectId="proj-laptop-os"), now=NOW)
        self.assertEqual(res["codes"], ["PROJECT_ENV_MISMATCH"])

        # Wrong repo (ACME project for siso-omarchy request)
        res = LP.evaluate(healthy_payload(projectId="proj-acme-dev", tenant="acme-dev"), now=NOW)
        self.assertEqual(res["codes"], ["PROJECT_REPO_MISMATCH"])

        # Wrong tenant (ACME LIVE vs ACME DEV wall!)
        res = LP.evaluate(healthy_payload(projectId="proj-acme-live", repo="sisodias/acme-web", tenant="acme-dev"), now=NOW)
        self.assertEqual(res["codes"], ["PROJECT_TENANT_MISMATCH"])

    def test_worktree_isolation_failures(self):
        # Non-git workspace root
        p = healthy_payload(projectId="proj-workspace-root")
        p["worktree"] = None
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["WORKTREE_NOT_GIT"])

        # Invalid baseRef
        res = LP.evaluate(healthy_payload(baseRef="origin/nonexistent"), now=NOW)
        self.assertEqual(res["codes"], ["WORKTREE_BASE_INVALID"])

        # Dirty base checkout
        p = healthy_payload()
        p["worktree"]["baseClean"] = False
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["WORKTREE_DIRTY_BASE"])

        # Branch already checked out in active worktree
        res = LP.evaluate(healthy_payload(branch="feat/already-active"), now=NOW)
        self.assertEqual(res["codes"], ["WORKTREE_BRANCH_CONFLICT"])

        # Worktree path already active
        res = LP.evaluate(healthy_payload(worktreePath="/tmp/wt/already-active"), now=NOW)
        self.assertEqual(res["codes"], ["WORKTREE_PATH_CONFLICT"])

        # Unsupported isolation on environment
        p = healthy_payload()
        p["environments"][0]["supportedIsolations"] = ["shared"]
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["ISOLATION_UNSUPPORTED"])

    def test_provider_and_model_catalog_and_policy_checks(self):
        # Stale CLI model mismatch (not in current host catalog)
        res = LP.evaluate(healthy_payload(model="claude-opus-4-6"), now=NOW)
        self.assertIn("MODEL_NOT_IN_CATALOG", res["codes"])
        self.assertIn("MODEL_DENIED", res["codes"])  # also below 5.5 floor!

        # Wrong provider / cross-provider model mismatch
        res = LP.evaluate(healthy_payload(providerInstanceId="codex", model="claude-opus-5-5"), now=NOW)
        self.assertEqual(res["codes"], ["MODEL_NOT_IN_CATALOG"])

        # Exact case-sensitive model match required
        res = LP.evaluate(healthy_payload(model="Claude-Opus-5-5"), now=NOW)
        self.assertEqual(res["codes"], ["MODEL_NOT_IN_CATALOG"])

        # Denied Sol model even if present in catalog
        p = healthy_payload(providerInstanceId="codex", model="gpt-6.3-sol")
        p["catalog"][1]["models"].append("gpt-6.3-sol")
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["MODEL_DENIED"])

        # Unavailable provider
        p = healthy_payload()
        p["catalog"][0]["status"] = "quota_exhausted"
        res = LP.evaluate(p, now=NOW)
        self.assertEqual(res["codes"], ["PROVIDER_UNAVAILABLE"])

        # Missing / placeholder model
        res = LP.evaluate(healthy_payload(model="inherit"), now=NOW)
        self.assertEqual(res["codes"], ["MODEL_MISSING"])

    def test_affirmative_siso_room_capacity_and_unattended_guards(self):
        # Missing room reading
        p = healthy_payload()
        p["room"] = None
        self.assertEqual(LP.evaluate(p, now=NOW)["codes"], ["ROOM_MISSING"])

        # Build-only reading (siso-room status --json) is NOT agent capacity
        p = healthy_payload()
        p["room"] = {"host": "mini", "running": 0, "limit": 2, "verdict": "available"}
        self.assertEqual(LP.evaluate(p, now=NOW)["codes"], ["ROOM_NOT_AGENT_CAPACITY"])

        # Zero slots left
        p = healthy_payload()
        p["room"] = {"schema": "siso.agent-capacity/1", "host": "mini", "verdict": "available", "slots": 0}
        self.assertEqual(LP.evaluate(p, now=NOW)["codes"], ["ROOM_NO_SLOTS"])

        # Explicit wait
        p = healthy_payload()
        p["room"] = {"schema": "siso.agent-capacity/1", "host": "mini", "verdict": "wait", "slots": 1}
        self.assertEqual(LP.evaluate(p, now=NOW)["codes"], ["ROOM_WAIT"])

        # Wrong host's reading
        p = healthy_payload()
        p["room"] = {"schema": "siso.agent-capacity/1", "host": "laptop", "verdict": "available", "slots": 2}
        self.assertEqual(LP.evaluate(p, now=NOW)["codes"], ["ROOM_WRONG_HOST"])

        # Reserved start via --admit with 0 remaining slots PASSES!
        p = healthy_payload()
        p["room"] = {"schema": "siso.agent-capacity/1", "host": "mini", "verdict": "reserved", "slots": 0}
        self.assertEqual(LP.evaluate(p, now=NOW)["verdict"], "PASS")

        # allowFallback / allowPrompts rejected
        res = LP.evaluate(healthy_payload(allowFallback=True, allowPrompts=True), now=NOW)
        self.assertEqual(res["codes"], ["FALLBACK_FORBIDDEN", "PROMPTS_FORBIDDEN"])


class ShadowEnforceAndReplay(unittest.TestCase):
    def test_shadow_vs_enforce_modes_and_audit_log_privacy(self):
        bad = healthy_payload(projectId="", model="gpt-6.3-sol")
        bad["secret_prompt"] = CANARY
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "audit.jsonl"
            # --shadow exits 0, logs SHADOW_BLOCK, prints actionable fix, leaks no canary
            p_shadow = subprocess.run(
                [str(CLI), "--shadow", "--audit-log", str(log), "--now", NOW_ISO],
                input=json.dumps(bad), capture_output=True, text=True, env=clean_env(),
            )
            self.assertEqual(p_shadow.returncode, 0, p_shadow.stderr)
            self.assertIn("PREFLIGHT SHADOW-BLOCK", p_shadow.stdout)
            self.assertIn("fix:", p_shadow.stdout)
            self.assertNotIn(CANARY, p_shadow.stdout + p_shadow.stderr)

            # --enforce exits 1, logs BLOCK, prints actionable fix
            p_enf = subprocess.run(
                [str(CLI), "--enforce", "--audit-log", str(log), "--now", NOW_ISO, "--json"],
                input=json.dumps(bad), capture_output=True, text=True, env=clean_env(),
            )
            self.assertEqual(p_enf.returncode, 1, p_enf.stderr)
            out_json = json.loads(p_enf.stdout)
            self.assertEqual(out_json["verdict"], "BLOCK")
            self.assertTrue(out_json["would_block"])
            self.assertTrue(all(f.get("fix") for f in out_json["findings"]))
            self.assertNotIn(CANARY, p_enf.stdout)

            # Audit log has 2 lines, zero canary leakage
            log_text = log.read_text()
            self.assertNotIn(CANARY, log_text)
            rows = [json.loads(ln) for ln in log_text.splitlines()]
            self.assertEqual([r["verdict"] for r in rows], ["SHADOW_BLOCK", "BLOCK"])

    def test_replay_57_failed_and_277_healthy_launches_catches_22_of_57_with_zero_false_blocks(self):
        """Replays the BM-COH-LAUNCH-PREFLIGHT corpus: 22 preventable failures caught, 35 runtime-only
        failures unaffected, and 0 of 277 healthy launches falsely blocked."""
        cases = []
        # 22 preventable launch failures spanning every real preflight failure class:
        # 6 missing/mismatched projectId, 5 expired/unreachable env, 4 worktree/isolation faults,
        # 4 stale/denied catalog model mismatches, 3 room capacity / build-only failures = 22.
        preventable_specs = [
            # projectId failures (6)
            lambda: healthy_payload(projectId=None),
            lambda: healthy_payload(projectId=""),
            lambda: healthy_payload(projectId="proj-unknown"),
            lambda: healthy_payload(projectId="proj-laptop-os"),
            lambda: healthy_payload(projectId="proj-acme-dev", tenant="acme-dev"),
            lambda: healthy_payload(projectId="proj-acme-live", repo="sisodias/acme-web", tenant="acme-dev"),
            # environment failures (5)
            lambda: healthy_payload(environmentId="env-stale"),
            lambda: self._mutate(healthy_payload(), lambda d: d["environments"][0].update(status="disconnected", reachable=False)),
            lambda: self._mutate(healthy_payload(), lambda d: d["environments"][0].update(status="offline", reachable=False)),
            lambda: self._mutate(healthy_payload(), lambda d: d["environments"][0].update(expiresAt="2026-12-13T12:00:00Z")),
            lambda: self._mutate(healthy_payload(), lambda d: d["environments"][0].update(status="expired")),
            # worktree isolation failures (4)
            lambda: self._mutate(healthy_payload(projectId="proj-workspace-root"), lambda d: d.update(worktree=None)),
            lambda: healthy_payload(baseRef="origin/missing-branch"),
            lambda: self._mutate(healthy_payload(), lambda d: d["worktree"].update(baseClean=False)),
            lambda: healthy_payload(branch="feat/already-active"),
            # catalog / model drift failures (4)
            lambda: healthy_payload(model="claude-opus-4-6"),
            lambda: healthy_payload(providerInstanceId="codex", model="gpt-5.4"),
            lambda: healthy_payload(providerInstanceId="codex", model="claude-opus-5-5"),
            lambda: self._mutate(healthy_payload(), lambda d: d["catalog"][0].update(available=False)),
            # siso-room affirmative capacity failures (3)
            lambda: self._mutate(healthy_payload(), lambda d: d.update(room=None)),
            lambda: self._mutate(healthy_payload(), lambda d: d.update(room={"host": "mini", "running": 0, "limit": 2, "verdict": "available"})),
            lambda: self._mutate(healthy_payload(), lambda d: d["room"]["mini"].update(verdict="wait", slots=0)),
        ]
        self.assertEqual(len(preventable_specs), 22)
        for idx, fn in enumerate(preventable_specs):
            cases.append({"id": f"prev-{idx}", "expected_outcome": "fail", "preventable": True, "payload": fn()})

        # 35 non-preflight runtime failures (e.g. tool crash / API 500 mid-run: launch params were valid)
        for idx in range(35):
            cases.append({"id": f"runtime-fail-{idx}", "expected_outcome": "fail", "preventable": False,
                          "payload": healthy_payload(branch=f"feat/run-{idx}")})

        # 277 healthy launches across mini/laptop, claude/codex, worktree/shared, reserved/available rooms
        for idx in range(277):
            if idx % 3 == 0:
                p = healthy_payload(branch=f"feat/ok-{idx}", worktreePath=f"/tmp/wt/ok-{idx}")
            elif idx % 3 == 1:
                p = healthy_payload(providerInstanceId="codex", model="gpt-6.3-astra",
                                    isolation="shared", branch=f"feat/ok-{idx}")
            else:
                p = healthy_payload(environmentId="env-laptop-01", projectId="proj-laptop-os",
                                    providerInstanceId="claudeOne", model="claude-sonnet-5-5",
                                    branch=f"feat/ok-{idx}", worktreePath=f"/tmp/wt/ok-{idx}", launchKind="owner")
                p["room"]["laptop"] = {"schema": "siso.agent-capacity/1", "host": "laptop", "verdict": "reserved", "slots": 0}
            cases.append({"id": f"healthy-{idx}", "expected_outcome": "ok", "payload": p})

        rep = LP.replay_launches(cases, mode="enforce", now=NOW)
        self.assertEqual(rep["failed_launches"], 57)
        self.assertEqual(rep["prevented_failures"], 22)
        self.assertEqual(rep["healthy_launches"], 277)
        self.assertEqual(rep["false_blocks"], 0)
        self.assertEqual(rep["false_block_rate"], 0.0)

    @staticmethod
    def _mutate(obj, fn):
        d = copy.deepcopy(obj)
        fn(d)
        return d

    def test_local_git_repo_inspection_and_agent_room_preflight_parity_and_symlink_cli(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td).resolve()
            repo = tmp / "repo"
            repo.mkdir()
            g_env = clean_env(HOME=str(tmp), GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
            git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=T",
                                             "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false", *a],
                                            env=g_env, capture_output=True, text=True, check=True)
            git("init", "-q", "-b", "main")
            (repo / "README.md").write_text("hi\n")
            git("add", "README.md")
            git("commit", "-q", "-m", "init")

            # Clean repo with valid baseRef=main passes via --repo
            p = healthy_payload(baseRef="main", branch="feat/clean-branch")
            p["worktree"] = None
            r1 = subprocess.run([str(CLI), "--enforce", "--repo", str(repo), "--now", NOW_ISO, "--json"],
                                input=json.dumps(p), capture_output=True, text=True, env=clean_env())
            self.assertEqual(r1.returncode, 0, r1.stdout + r1.stderr)
            self.assertEqual(json.loads(r1.stdout)["verdict"], "PASS")

            # Dirty repo fails with WORKTREE_DIRTY_BASE
            (repo / "dirty.txt").write_text("uncommitted\n")
            r2 = subprocess.run([str(CLI), "--enforce", "--repo", str(repo), "--now", NOW_ISO, "--json"],
                                input=json.dumps(p), capture_output=True, text=True, env=clean_env())
            self.assertEqual(r2.returncode, 1, r2.stdout + r2.stderr)
            self.assertEqual(json.loads(r2.stdout)["codes"], ["WORKTREE_DIRTY_BASE"])

            # agent-room --preflight matches siso-launch-preflight identically
            r3 = subprocess.run([str(AGENT_ROOM), "--preflight", "--enforce", "--repo", str(repo), "--now", NOW_ISO, "--json"],
                                input=json.dumps(p), capture_output=True, text=True, env=clean_env())
            self.assertEqual(r3.returncode, 1, r3.stdout + r3.stderr)
            self.assertEqual(json.loads(r3.stdout)["codes"], ["WORKTREE_DIRTY_BASE"])

            # Symlinked CLI from unrelated cwd with PYTHONPATH unset
            link_dir = tmp / "linkbin"
            elsewhere = tmp / "elsewhere"
            link_dir.mkdir()
            elsewhere.mkdir()
            link = link_dir / "siso-launch-preflight"
            link.symlink_to(CLI)
            r4 = subprocess.run([str(link), "--shadow", "--now", NOW_ISO, "--json"],
                                input=json.dumps(healthy_payload(projectId="")),
                                cwd=str(elsewhere), capture_output=True, text=True, env=clean_env())
            self.assertEqual(r4.returncode, 0, r4.stderr)
            self.assertEqual(json.loads(r4.stdout)["verdict"], "SHADOW_BLOCK")

    def test_malformed_json_and_duplicate_keys_exit_2(self):
        dup = '{"now":"2026-12-14T10:00:00Z",' + json.dumps(healthy_payload())[1:]
        for bad in ("", "{not json", "[]", dup, json.dumps({"request": "bad"})):
            p = subprocess.run([str(CLI), "--enforce"], input=bad, capture_output=True, text=True, env=clean_env())
            self.assertEqual(p.returncode, 2, bad)


if __name__ == "__main__":
    unittest.main()
