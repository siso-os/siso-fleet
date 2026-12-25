"""Offline checks for the optional World Graph owner feed. No project content enters a snapshot."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

BIN = Path(__file__).resolve().parents[1]
CLI = BIN / "siso-brief"
PUBLISH = BIN / "siso-publish-papers"
# Frozen inputs for the comparison with first-hit routing and no routing.
CASES = {
    "B01": ("typecheck wall time", "packages/lint/index.ts"),
    "B02": ("fix the five CI failures", ".github/workflows/verify.yml"),
    "B03": ("speed up Postgres integration tests", "packages/db/index.ts"),
    "B04": ("browser verification token budget", "packages/ui-verify/index.ts"),
    "B05": ("explain surviving mutants", "packages/truth/index.ts"),
    "B06": ("deterministic streaming replay", "packages/dst/index.ts"),
    "B07": ("capability checks", "packages/contract/index.ts"),
    "B08": ("agent context retrieval", "packages/atlas/index.ts"),
    "B09": ("documentation drift", "packages/docgc/index.ts"),
    "B10": ("time a rollback", "packages/deploy/index.ts"),
    "GQ-023": ("human review cost per accepted task", "packages/flywheel/cost-ledger.ts"),
    "general": ("collect white papers", "packages/papers/index.ts"),
}
CONTROLS = ("ambiguous", "review a recipe", "release the keyboard shortcut", "database of books",
            "agent context and rollback", "CI and surviving mutants", "docs", "B01 B02", "paper cuts")


def checksum(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def fixture():
    now = datetime.now(timezone.utc).isoformat()
    owners = []
    for area in CASES:
        note = dict(sha=hashlib.sha256(area.encode()).hexdigest(), decision="reject" if area == "B03" else "bench",
                    truth="source-asserted", locator="Table 2", claim="One controlled study.",
                    limitation="A small sample.", experiment="Compare identical inputs.", stop="Any lost verdict.",
                    areas=[area])
        item = dict(note, title="Évidence", url="https://arxiv.org/abs/2301.00001v1", publishedAt="2023-01",
                    reviewedAt=now, reviewSha=checksum(note))
        owners.append(dict(area=area, owner="Reviewed domain", reviewed=1, queued=5, readings=[item]))
    return dict(schema="siso.papers.owners/1", asOf=now, health="ok", owners=owners)


class OwnerBriefTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.env = dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM="1")
        self.root = self.home / "work"
        self.root.mkdir()
        subprocess.check_call(["git", "init", "-q"], cwd=self.root, env=self.env)
        self.file = self.home / ".local/share/siso-brief/owners.json"
        self.file.parent.mkdir(parents=True)
        self.data = fixture()

    def save(self):
        self.file.write_text(json.dumps(self.data))

    def cli(self, *args, status=0, outside=False, real=False):
        cmd, kw = [CLI, "--json", *args], dict(cwd=self.home if outside else self.root, env=self.env, text=True)
        proc = subprocess.run(cmd, capture_output=True, **kw) if real else inproc.run(cmd, **kw)
        self.assertEqual(proc.returncode, status, proc.stderr)
        return json.loads(proc.stdout or proc.stderr)

    def test_routing_and_abstention(self):
        route = runpy.run_path(str(CLI))["paper_area"]
        for area, (topic, path) in CASES.items():
            self.assertEqual(route(topic, ""), area)
            self.assertEqual(route("unrelated", path), area)
            self.assertEqual(route(area, ""), area)
        for query in CONTROLS:
            self.assertIsNone(route(query, ""), query)
        self.assertIsNone(route("CI", "packages/truth/index.ts"))

    def test_coverage_and_explicit_lookup_without_git(self):
        self.save()
        data = self.cli("--owners", outside=True, real=True)
        self.assertEqual([o["area"] for o in data["owners"]], list(CASES))
        self.assertNotIn("readings", json.dumps(data))
        item = self.cli("--owner", "B03", outside=True)["owners"][0]["readings"][0]
        self.assertEqual(item["decision"], "reject")
        self.assertEqual(item["truth"], "source-asserted")
        self.assertEqual(item["locator"], "Table 2")

    def test_paths_reach_owners_through_the_cli(self):
        self.save()
        for area, (_, path) in CASES.items():
            row = self.cli("--path", path)["research"]["owners"][0]
            self.assertEqual(row["area"], area)
        self.assertEqual(self.cli("--path", ".github/workflows/lint.yaml")["research"]["owners"][0]["area"], "B02")
        for path in (".github/other.yml", ".github/workflows/.hidden.yml", ".github/workflows/file.txt",
                     ".github/workflows/../other.yml", ".private/data.yml"):
            self.cli("--path", path, status=2)

    def test_normal_lookup_bounded_and_isolated(self):
        self.save()
        self.assertEqual(self.cli("fix CI")["research"]["owners"][0]["area"], "B02")
        self.assertNotIn("research", self.cli("CI and surviving mutants"))
        self.assertNotIn("research", self.cli("--list"))
        self.assertNotIn("research", self.cli("--check", status=1))
        self.assertEqual(self.cli("--path", "packages/db/index.ts")["research"]["owners"][0]["area"], "B03")
        row = self.data["owners"][1]
        row.update(reviewed=0, readings=[])
        self.save()
        self.assertFalse(self.cli("fix CI")["research"]["owners"][0]["readings"])

    def test_unavailable_stale_and_invalid_never_become_advice(self):
        self.assertNotIn("research", self.cli("fix CI"))
        self.cli("--owners", status=1)
        for change in ("age", "future", "health", "tamper", "misroute", "owner", "extra", "url", "truth", "duplicate"):
            self.data = fixture()
            item = self.data["owners"][1]["readings"][0]
            if change in ("age", "future"):
                d = timedelta(hours=-3 if change == "age" else 1)
                self.data["asOf"] = (datetime.now(timezone.utc) + d).isoformat()
            elif change == "health":
                self.data["health"] = "stale"
            elif change == "tamper":
                item["stop"] = "edited stop"
            elif change == "misroute":
                item["areas"] = ["B10"]
            elif change == "owner":
                self.data["owners"].pop()
            elif change == "extra":
                item["abstract"] = "Unreviewed text"
            elif change == "url":
                item["url"] = "https://example.org"
            elif change == "truth":
                item["truth"] = "measured"
            else:
                self.data["owners"][1]["area"] = "B03"
            self.save()
            self.assertNotIn("research", self.cli("fix CI"), change)
            self.assertNotIn("readings", json.dumps(self.cli("--owner", "B02", status=1)))
        self.file.unlink()
        self.file.symlink_to(self.root / "untrusted")
        self.data = fixture()
        self.save()
        self.assertNotIn("research", self.cli("fix CI"))

    def test_publication_preserves_last_good_and_limits_mini_to_checked_payload(self):
        self.file.parent.rmdir()
        installer, collector = BIN.parent / "agents/install-brief.sh", self.home / ".local/bin/siso-papers"
        if installer.exists():
            subprocess.run([installer], cwd=self.root, env=self.env, check=True, capture_output=True)
        else:  # a public copy has no installer: lay out the files the publisher looks for
            scripts = self.file.parent / "scripts"
            scripts.mkdir(parents=True)
            shutil.copy2(CLI, scripts / "siso-brief")
            (self.file.parent / ".installed-by-siso-os").touch()
            collector.parent.mkdir(parents=True)
        collector.write_text('#!/bin/sh\n[ "$*" = "owners --json" ] || exit 2\ncat "$HOME/fixture"\n')
        collector.chmod(0o700)
        ssh = collector.with_name("ssh")
        ssh.write_text('#!/bin/sh\ncat > "$HOME/sent"\n')
        ssh.chmod(0o700)
        env = dict(self.env, PATH=str(collector.parent) + os.pathsep + self.env["PATH"])
        source = self.home / "fixture"
        source.write_text(json.dumps(self.data))
        subprocess.run([PUBLISH], env=env, cwd=self.root, check=True, capture_output=True)
        self.assertFalse((self.home / "sent").exists())
        good = self.file.read_bytes()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(good), self.data)
        source.write_text(json.dumps(dict(self.data, queue=["raw paper"])))
        failed = subprocess.run([PUBLISH, "--mini"], env=env, cwd=self.root, capture_output=True)
        self.assertNotEqual(failed.returncode, 0)
        self.assertFalse((self.home / "sent").exists())
        self.assertEqual(self.file.read_bytes(), good)
        source.write_text(json.dumps(self.data))
        subprocess.run([PUBLISH, "--mini"], env=env, cwd=self.root, check=True, capture_output=True)
        self.assertEqual((self.home / "sent").read_bytes(), good)

    @unittest.skipUnless((BIN / "siso-owner-status").exists(), "private repo file absent in public export")
    def test_owner_status_shows_coverage_without_paper_text(self):
        self.save()
        brief = self.home / ".local/bin/siso-brief"
        brief.parent.mkdir(parents=True)
        brief.symlink_to(CLI)

        def status():
            return subprocess.check_output(["node", BIN / "siso-owner-status"], env=self.env,
                                           cwd=self.root, text=True)

        output = status()
        self.assertIn("12/12 owners with reviews", output)
        self.assertNotIn("Évidence", output)
        self.assertNotIn("One controlled study", output)
        self.file.unlink()
        self.assertIn("unavailable or stale", status())

    def test_partial_sources_and_one_relevant_reading(self):
        self.data["health"] = "partial"
        row = self.data["owners"][3]
        second = dict(row["readings"][0], sha="0" * 64, title="Browser verification cost")
        note = {k: v for k, v in second.items() if k not in ("title", "url", "reviewedAt", "publishedAt", "reviewSha")}
        second["reviewSha"] = checksum(note)
        row["readings"].append(second)
        row["reviewed"] = 2
        self.save()
        offered = self.cli("browser verification cost")["research"]
        self.assertEqual(offered["health"], "partial")
        self.assertEqual(offered["owners"][0]["readings"], [second])
        self.assertEqual(self.cli("--owner", "B04")["owners"][0]["readings"], row["readings"])


if __name__ == "__main__":
    unittest.main()
