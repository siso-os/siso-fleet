"""Offline harness-agnostic freshness, withdrawal, and non-T3 pin tests for bin/siso-brief."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

BRIEF = Path(__file__).resolve().parents[1] / "siso-brief"
NOW = "2026-12-13T01:00:00Z"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_repo(root: Path, *, harness_targets, skills_map, kit_version="2.11.39", bad_meta=()):
    """Write pinned skills, an optional T3 manifest and a matching lock. `bad_meta` skills get a wrong eval pin."""
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    roots = {"codex": ".codex/skills", "claude": ".claude/skills", "antigravity": ".agents/skills"}
    pins, manifest_rows = {}, []

    def put(rel, data):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
        pins[rel] = sha(data)

    for name, (body, vin) in sorted(skills_map.items()):
        md_sha = sha(body.encode())
        meta = {"skillSha256": "0" * 64 if name in bad_meta else md_sha}
        if vin is not None:
            meta["validatorInputSha256"] = vin
        manifest_rows.append({"name": name, "sha256": md_sha})
        for target in harness_targets:
            if target in roots:
                put(f"{roots[target]}/{name}/SKILL.md", body.encode())
                put(f"{roots[target]}/{name}/skill.json", (json.dumps(meta, indent=2) + "\n").encode())
    shared = {"kitVersion": kit_version, "harnessTargets": harness_targets}
    if "t3" in harness_targets:
        put(".siso/agent-kit-manifest.json", (json.dumps({
            "schema": "siso.agent-kit-manifest/1", **shared, "globalSkills": manifest_rows}, indent=2) + "\n").encode())
    ref = "sha256:" + sha("\n".join(f"{k} {v}" for k, v in sorted(pins.items())).encode())
    lock = {"schema": "siso.agent-kit-lock/1", **shared, "ref": ref, "files": pins}
    (root / "agent-kit.lock").write_text(json.dumps(lock, indent=2) + "\n")
    return {name: sha(body.encode()) for name, (body, _) in skills_map.items()}


def run_brief(repo: Path, *extra):
    proc = subprocess.run([sys.executable, str(BRIEF), "--repo", str(repo), "--json", *extra],
                          capture_output=True, text=True, check=False)
    return proc.returncode, json.loads(proc.stdout or proc.stderr)


class TestBriefOfflineFreshness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name, targets, **skills):
        repo = self.base / name
        repo.mkdir()
        return repo, make_repo(repo, harness_targets=targets, skills_map={"global-siso-" + k: (
            f"---\ndescription: {desc}\n---\n{body}\n", vin) for k, (desc, body, vin) in skills.items()})

    def check(self, repo, skills, *extra, name="agent-gen.json", kit="2.11.39", gone=(), at="2026-12-13T00:00:00Z",
              exp="2026-12-20T00:00:00Z"):
        gen = self.base / name
        gen.write_text(json.dumps({"schema": "siso.agent-gen/1", "kit": kit, "skills": skills, "gone": list(gone),
                                   "at": at, "exp": exp}, indent=2) + "\n")
        return run_brief(repo, *(extra or ["--check"]), "--gen", str(gen), "--now", NOW)

    def test_claude_only_install_verifies_without_t3_manifest(self):
        repo, hashes = self.repo("claude-only", ["claude"], alpha=("release rehearsal guide", "alpha", "vin-a1"),
                                 beta=("benchmark runner guide", "beta", "vin-b1"))
        code, data = self.check(repo, {
            "global-siso-alpha": {"sha256": hashes["global-siso-alpha"], "vin": "vin-a1"},
            "global-siso-beta": {"sha256": hashes["global-siso-beta"], "vin": "vin-b1"},
            "global-siso-extra": {"sha256": sha(b"only-in-other-repo"), "vin": "vin-x"},
        })
        self.assertEqual(code, 0, data)
        self.assertEqual(data["matched_pins"], 2)
        self.assertEqual(data["freshness"]["status"], "OK")

    def test_same_version_content_and_validator_drift_detected_offline(self):
        repo, hashes = self.repo("drift", ["claude"], alpha=("alpha", "v1", "vin-1"))
        # Same kitVersion 2.11.39: first the content hash drifts, then only the validator input digest.
        for skill, reason in (({"sha256": sha(b"updated-same-version"), "vin": "vin-1"}, "SKILL_CONTENT_DRIFT"),
                              ({"sha256": hashes["global-siso-alpha"], "vin": "vin-2"}, "VALIDATOR_INPUT_DRIFT")):
            code, data = self.check(repo, {"global-siso-alpha": skill}, name=reason + ".json")
            self.assertEqual(code, 1)
            self.assertEqual(data["freshness"]["status"], "STALE")
            self.assertEqual(data["freshness"]["stale"][0]["reason"], reason)

    def test_withdrawn_skill_dropped_from_ranking_and_user_edit_preserved(self):
        repo, hashes = self.repo("withdrawn", ["claude", "t3"], old=("zebra lookup guide", "old", None),
                                 keep=("audit helper", "keep", None))
        kept = {"global-siso-keep": {"sha256": hashes["global-siso-keep"]}}
        gone = [{"n": "global-siso-old", "kit": "2.11.39"}]
        code, data = self.check(repo, kept, "zebra", "lookup", gone=gone)
        self.assertEqual(code, 1)
        self.assertEqual(data["freshness"]["status"], "WITHDRAWN")
        self.assertEqual(data["freshness"]["withdrawn"][0]["status"], "withdrawn")
        self.assertEqual(data["skills"], [])

        # Simulate user editing the installed file locally: must report edited-withdrawn and never modify bytes
        edited_path = repo / ".claude/skills/global-siso-old/SKILL.md"
        edited_path.write_text("---\ndescription: custom user edit\n---\nkeep me\n")
        _, data2 = self.check(repo, kept, gone=gone)
        self.assertIn("edited-withdrawn", [w["status"] for w in data2["freshness"]["withdrawn"]])
        self.assertEqual(edited_path.read_text(), "---\ndescription: custom user edit\n---\nkeep me\n")

    def test_expired_returns_unknown_and_older_replay_is_ignored(self):
        repo, hashes = self.repo("exp", ["codex"], alpha=("alpha", "v1", None))
        code, data = self.check(repo, {"global-siso-alpha": {"sha256": hashes["global-siso-alpha"]}},
                                at="2026-12-01T00:00:00Z", exp="2026-12-08T00:00:00Z")
        self.assertEqual(code, 1)
        self.assertEqual(data["freshness"]["status"], "UNKNOWN")
        code2, data2 = self.check(repo, {"global-siso-alpha": {"sha256": sha(b"stale-old-replay")}}, kit="2.11.36")
        self.assertEqual(code2, 0)
        self.assertEqual(data2["freshness"]["status"], "IGNORED_REPLAY")


if __name__ == "__main__":
    unittest.main()
