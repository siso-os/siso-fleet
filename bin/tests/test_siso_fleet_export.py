"""Tests for bin/siso-fleet-export: fail-closed leak gate, workflow safety, and zero-history export."""
from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unicodedata
import unittest
import uuid

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin" / "siso-fleet-export"


def _git(repo: pathlib.Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, env=env)
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


class TestSisoFleetExport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "src"
        self.repo.mkdir()
        self.out = self.tmp / "out"
        self.terms = self.tmp / "private-terms.txt"
        self.terms.write_text("# test terms\n\\bsecretclient\\b\npartner-corp\n", encoding="utf-8")

        _git(self.repo, "init", "-b", "main")
        self._write(
            "factory/fleet-export.json",
            json.dumps(
                {
                    "schema": "siso.fleet-export/1",
                    "source": "example/private-ops",
                    "target": "example/public-fleet",
                    "history": "none",
                    "include": ["bin", "tools"],
                    "exclude_globs": ["**/private-*", "bin/local-*"],
                    "workflow_template": "factory/fleet-ci.yml",
                    "workflow_target": ".github/workflows/ci.yml",
                    "forbid_semantic": {r"\bblue[-_ ]heron\b": "the Blue Heron rollout", r"żław\s*x": "Żław X builder"},
                    "forbid_letters": "[ŁłŻż]",
                }
            ),
        )
        self._write(
            "factory/fleet-ci.yml",
            "name: ci\non: [pull_request]\npermissions:\n  contents: read\njobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
        )
        self._write("bin/hello", "#!/bin/sh\necho hello\n", mode=0o755)
        self._write("bin/local-only", "secretclient should never be exported\n")
        self._write("tools/private-note.txt", "partner-corp stays excluded\n")
        self._write("tools/util.py", "CIDR = '100.64.0.0/10'\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-m", "initial clean tree")
        # Add a second commit to verify zero-history flattening.
        self._write("tools/extra.py", "VALUE = 42\n")
        _git(self.repo, "add", "tools/extra.py")
        _git(self.repo, "commit", "-m", "second private commit")

    def tearDown(self):
        self._tmp.cleanup()

    def _write(self, rel: str, content: str, mode: int | None = None):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        if mode is not None:
            p.chmod(mode)

    def _run(self, *extra: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repo",
                str(self.repo),
                "--terms",
                str(self.terms),
                "--no-gitleaks",
                "--out",
                str(self.out),
                "--json",
                *extra,
            ],
            capture_output=True,
            text=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")} | env,
        )

    def test_clean_export_creates_single_zero_history_commit(self):
        # Untracked dirty file with private term must NOT leak into export.
        self._write("bin/untracked.py", "secretclient\n")
        proc = self._run("--stage-repo")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["finding_count"], 0)
        self.assertEqual(data["exported_count"], 4)  # hello, util.py, extra.py, ci.yml
        self.assertTrue((self.out / "bin/hello").is_file())
        self.assertTrue((self.out / ".github/workflows/ci.yml").is_file())
        self.assertFalse((self.out / "bin/local-only").exists())
        self.assertFalse((self.out / "tools/private-note.txt").exists())
        self.assertFalse((self.out / "bin/untracked.py").exists())
        self.assertEqual(_git(self.out, "rev-list", "--count", "HEAD"), "1")
        self.assertEqual(_git(self.out, "log", "-1", "--format=%ae %ce"), "noreply@sisolabs.space noreply@sisolabs.space")
        self.assertTrue(os.access(self.out / "bin/hello", os.X_OK))

    def test_refuses_planted_private_term_and_does_not_init_repo(self):
        self._write("tools/util.py", "name = 'SecretClient'\n")
        _git(self.repo, "add", "tools/util.py")
        _git(self.repo, "commit", "-m", "plant private term")
        proc = self._run("--stage-repo")
        self.assertEqual(proc.returncode, 1)
        data = json.loads(proc.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["finding_count"], 1)
        self.assertEqual(data["findings"][0]["path"], "tools/util.py")
        self.assertFalse((self.out / ".git").exists())

    def _oss(self, script: str) -> dict[str, str]:
        """A stand-in for siso-oss-check.ts, and a private list for it to read."""
        tool, deny = self.tmp / "oss-check.mjs", self.tmp / "deny.txt"
        tool.write_text(script, encoding="utf-8")
        deny.write_text("someterm\n", encoding="utf-8")
        return {"SISO_OSS_CHECK": str(tool), "SISO_OSS_DENY_FILE": str(deny)}

    def test_oss_check_runs_the_push_gate_on_the_staged_tree_and_its_findings_refuse(self):
        env = self._oss("""
            import { existsSync, writeFileSync } from "node:fs";
            const [root, ...flags] = process.argv.slice(2);
            writeFileSync(new URL("flags.json", import.meta.url), JSON.stringify(flags));
            const findings = existsSync(`${root}/tools/extra.py`) && !existsSync(`${root}/bin/local-only`)
              ? [{ rule: "private-term", where: "tools/extra.py", line: 1, hint: "term#1" }, { rule: "email", where: "tools/util.py", line: 2, hint: "a***@b***.c" }] : [];
            console.log(JSON.stringify({ findings, ok: findings.length === 0 }));
            process.exitCode = findings.length ? 1 : 0;
        """)
        proc = self._run("--stage-repo", "--oss-check", **env)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        data = json.loads(proc.stdout)
        self.assertTrue(data["oss_check"])
        self.assertEqual([(f["path"], f["line"], f["rule"]) for f in data["findings"]],
                         [("tools/extra.py", 1, "oss:private-term:term#1"), ("tools/util.py", 2, "oss:email")])
        self.assertFalse((self.out / ".git").exists())
        flags = json.loads((self.tmp / "flags.json").read_text(encoding="utf-8"))
        self.assertIn("--require-deny", flags)
        self.assertEqual(flags[flags.index("--deny-file") + 1], env["SISO_OSS_DENY_FILE"])
        self.assertFalse(json.loads(self._run(**env).stdout)["oss_check"])   # only when asked

    def test_oss_check_that_cannot_run_is_an_error_not_a_pass(self):
        clean = 'console.log(JSON.stringify({ findings: [], ok: true }))'
        self.assertEqual(self._run("--oss-check", **self._oss(clean)).returncode, 0)
        for script in ('console.log("")', "process.exit(2)", clean + "; process.exitCode = 1", 'console.log("{}")',
                       'console.log(JSON.stringify({ findings: [], ok: false })); process.exitCode = 1'):
            with self.subTest(script):
                proc = self._run("--stage-repo", "--oss-check", **self._oss(script))
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertFalse((self.out / ".git").exists())
        for gone in ("SISO_OSS_CHECK", "SISO_OSS_DENY_FILE"):
            env = {**self._oss(clean), gone: str(self.tmp / "nowhere")}
            self.assertEqual(self._run("--oss-check", **env).returncode, 2, gone)

    def test_refuses_planted_tailnet_host_ip_while_allowing_cidr(self):
        host_ip = str(ipaddress.ip_network("100.64.0.0/10")[513])
        self._write("tools/util.py", f"URL = 'http://{host_ip}:8080'\n")
        _git(self.repo, "add", "tools/util.py")
        _git(self.repo, "commit", "-m", "plant host ip")
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        data = json.loads(proc.stdout)
        self.assertTrue(any(f["rule"] == "tailnet-host-ip" for f in data["findings"]))

    def test_refuses_planted_forbid_regex_and_path_hit(self):
        self._write("tools/partner-corp-helper.py", "ok = True\n")
        _git(self.repo, "add", "tools/partner-corp-helper.py")
        _git(self.repo, "commit", "-m", "plant path hit")
        proc = self._run("--forbid-regex", "forbidden-token")
        self.assertEqual(proc.returncode, 1)
        data = json.loads(proc.stdout)
        self.assertTrue(any(f["rule"].startswith("path:") for f in data["findings"]))

    def test_refuses_self_hosted_runner_or_pr_target_in_public_workflow(self):
        self._write(
            "factory/fleet-ci.yml",
            "name: ci\non: [pull_request_target]\njobs:\n  test:\n    runs-on: [self-hosted, linux]\n    steps:\n      - run: echo bad\n",
        )
        _git(self.repo, "add", "factory/fleet-ci.yml")
        _git(self.repo, "commit", "-m", "plant unsafe workflow")
        proc = self._run()
        self.assertEqual(proc.returncode, 1)
        data = json.loads(proc.stdout)
        rules = {f["rule"] for f in data["findings"]}
        self.assertIn("workflow-self-hosted", rules)
        self.assertIn("workflow-pr-target", rules)

    def _map_static(self, static_files, **files):
        manifest = json.loads((self.repo / "factory/fleet-export.json").read_text(encoding="utf-8"))
        manifest["static_files"] = static_files
        self._write("factory/fleet-export.json", json.dumps(manifest))
        for rel, text in files.items():
            self._write(f"factory/{rel.replace('__', '-')}.md", text)
        _git(self.repo, "add", "factory")
        _git(self.repo, "commit", "-m", "map static files")

    def _refused(self, static_files, message, **files):
        self._map_static(static_files, **files)
        proc = self._run("--stage-repo")
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn(message, json.loads(proc.stdout)["error"])
        self.assertFalse((self.out / ".git").exists())

    def _edit_manifest(self, **values):
        manifest = json.loads((self.repo / "factory/fleet-export.json").read_text(encoding="utf-8"))
        manifest.update(values)
        self._write("factory/fleet-export.json", json.dumps({k: v for k, v in manifest.items() if v is not None}))

    def _scan(self, text, rel="tools/util.py"):
        """The rules that a committed line breaks."""
        self._write(rel, text + "\n")
        _git(self.repo, "add", rel)
        _git(self.repo, "commit", "--allow-empty", "-m", "plant a line")
        proc = self._run("--stage-repo")
        data = json.loads(proc.stdout)
        self.assertEqual((proc.returncode, (self.out / ".git").exists()), (1, False) if data["findings"] else (0, True), proc.stdout)
        return [(f["path"], f["line"], f["rule"]) for f in data["findings"]]

    def test_refuses_the_manifests_phrases_in_any_case_or_unicode_form(self):
        self.assertEqual(self._scan("ok = 1\n# as in BLUE_HERON"), [("tools/util.py", 2, "semantic#01")])
        for form in ("NFC", "NFD"):
            with self.subTest(form):
                self.assertEqual(self._scan(unicodedata.normalize(form, "# Żław X")),
                                 [("tools/util.py", 1, "semantic#02"), ("tools/util.py", 1, "accented-letter")])
        self.assertEqual(self._scan("# blue herons, Ørn B, Orṅ B, naïve"), [])
        self.assertEqual(self._scan("ok = 1", "tools/blue-heron.py"), [("tools/blue-heron.py", 0, "path:semantic#01")])

    def test_identifier_boundaries_include_underscores_but_not_letters(self):
        self._edit_manifest(forbid_semantic={
            r"(?<![a-z])foo(?![a-z])": "foo_bar",
            r"(?<![a-z])ric(?![a-z])": "ric_1",
        })
        lines = ["foo_bar", "bar_FOO", "seafood", "generic", "numeric", "ric_1"]
        self.assertEqual(self._scan("\n".join(lines)), [
            ("tools/util.py", 1, "semantic#01"),
            ("tools/util.py", 2, "semantic#01"),
            ("tools/util.py", 6, "semantic#02"),
        ])

    def test_forbidden_letters_pass_only_in_the_files_allowed_to_have_them(self):
        self.assertEqual(self._scan("# Łaz"), [("tools/util.py", 1, "accented-letter")])
        self._edit_manifest(allow_unicode_files=["tools/util.*"])
        self.assertEqual(self._scan("# Łaz"), [])
        self.assertEqual(self._scan("# Żław X"), [("tools/util.py", 1, "semantic#02")], "an allowed file still may not have a phrase")
        self.assertEqual(self._scan("# Łaz", "tools/other.py"), [("tools/other.py", 1, "accented-letter"), ("tools/util.py", 1, "semantic#02")])

    def test_refuses_a_real_uuid_and_lets_a_made_up_or_listed_one_out(self):
        made_up = [f"{c * 8}-0000-4000-8000-000000000001" for c in "0123456789abcdef"]
        made_up += ["aaaa1111-0000-4000-8000-000000000001", "deadbeef-0000-4000-8000-000000000001", "12345678-1234-4234-8234-123456789012"]
        self.assertEqual(self._scan("\n".join(made_up + [u.upper() for u in made_up])), [])
        real = str(uuid.UUID(bytes=hashlib.sha256(b"any").digest()[:16], version=4))   # looks like one, and is nobody's
        for text in (real, real.upper(), f"thread_{real}.json", f"mcp:{real}:x"):
            with self.subTest(text):
                self.assertEqual(self._scan(text), [("tools/util.py", 1, "real-uuid")])
        self._edit_manifest(allow_uuids=[real.upper()])
        self.assertEqual(self._scan(f"{real} {real.upper()}"), [])
        self.assertEqual(self._scan(real[:-1] + ("0" if real[-1] != "0" else "1")), [("tools/util.py", 1, "real-uuid")])

    def test_a_manifest_whose_semantic_rules_guard_nothing_is_an_error(self):
        for values, message in (
            ({"forbid_semantic": None}, "forbid_semantic must be"), ({"forbid_semantic": {}}, "forbid_semantic must be"),
            ({"forbid_semantic": ["x"]}, "forbid_semantic must be"), ({"forbid_semantic": {"(": "("}}, "invalid manifest forbid_semantic #1"),
            ({"forbid_semantic": {"heron": "a stork"}}, "does not catch its own line"),
            ({"forbid_letters": None}, "forbid_letters must be"), ({"forbid_letters": ""}, "forbid_letters must be"),
            ({"forbid_letters": "[z-a]"}, "invalid manifest forbid_letters"),
            ({"allow_unicode_files": "tools/util.py"}, "allow_unicode_files must be"), ({"allow_uuids": ["1234"]}, "whole UUIDs"),
        ):
            with self.subTest(values):
                before = (self.repo / "factory/fleet-export.json").read_text(encoding="utf-8")
                self._edit_manifest(**values)
                proc = self._run("--stage-repo")
                self._write("factory/fleet-export.json", before)
                self.assertEqual(proc.returncode, 2, proc.stdout)
                self.assertIn(message, json.loads(proc.stdout)["error"])
                self.assertFalse((self.out / ".git").exists())

    def test_static_files_land_on_their_public_path_in_the_commit(self):
        self._map_static({"README.md": "factory/fleet-README.md"}, fleet__README="# Fleet\n")
        self._write("factory/fleet-README.md", "secretclient, not committed\n")
        proc = self._run("--stage-repo")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["exported_count"], 5)
        self.assertEqual((self.out / "README.md").read_text(encoding="utf-8"), "# Fleet\n")
        self.assertFalse((self.out / "factory").exists())
        self.assertIn("README.md", _git(self.out, "ls-tree", "-r", "--name-only", "HEAD").splitlines())

    def test_static_files_are_scanned_like_every_other_file(self):
        self._map_static({"README.md": "factory/fleet-README.md"}, fleet__README="# Fleet\nMade for SecretClient\n")
        proc = self._run("--stage-repo")
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertEqual([(f["path"], f["line"]) for f in json.loads(proc.stdout)["findings"]], [("README.md", 2)])
        self.assertFalse((self.out / ".git").exists())

    def test_static_files_refuse_a_source_that_is_missing_or_not_a_file(self):
        self._refused({"README.md": "factory/nope.md"}, "source missing")
        self._refused({"README.md": "factory"}, "not a regular file")
        (self.repo / "factory/link.md").symlink_to("fleet-ci.yml")
        self._refused({"README.md": "factory/link.md"}, "not a regular file")

    def test_static_files_refuse_paths_that_leave_the_tree(self):
        for bad in ("../README.md", "docs/../../README.md", "/tmp/README.md", "./README.md", ".git/hooks/pre-commit", "docs//x", ""):
            with self.subTest(path=bad):
                self._refused({bad: "factory/fleet-ci.yml"}, "static_files destination")
                self._refused({"README.md": bad}, "static_files source")
        self.assertFalse((self.tmp / "README.md").exists())

    def test_static_files_refuse_a_wrong_shape(self):
        self._refused(["README.md"], "must be an object")
        self._refused(None, "must be an object")
        self._refused({"README.md": 7}, "must be a non-empty string")

    def test_static_files_never_replace_an_exported_file(self):
        self._refused({"bin/hello": "factory/fleet-ci.yml"}, "already exported")
        self._refused({".github/workflows/ci.yml": "factory/fleet-ci.yml"}, "already exported")

    def test_this_repos_own_manifest_loads_and_its_workflow_passes_the_gate(self):
        # Only where the private factory/ is: the public copy has the exporter but not the manifest.
        if not (ROOT / "factory/fleet-export.json").is_file():
            self.skipTest("no factory/fleet-export.json in a public copy")
        loader = importlib.machinery.SourceFileLoader("siso_fleet_export", str(SCRIPT))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[loader.name] = mod
        self.addCleanup(sys.modules.pop, loader.name, None)
        loader.exec_module(mod)
        manifest = mod.load_manifest(ROOT / "factory/fleet-export.json")
        self.assertLessEqual(set(manifest["exclude_why"]), set(manifest["exclude_globs"]))
        self.assertGreaterEqual(len(manifest["forbid_semantic"]), 12)   # each catches its own example, or the load above fails
        rules = mod.semantic_rules(manifest)
        for own in (SCRIPT, pathlib.Path(__file__)):   # both are published: neither may give a phrase away
            text = own.read_text(encoding="utf-8")
            self.assertEqual([name for name, pat in rules if pat.search(text)], [], own.name)
        self.assertEqual([name for name, pat in rules if pat.search("Ørn B / ORN B / Orn-B-Co")], [])
        for src_rel in manifest["static_files"].values():
            self.assertTrue((ROOT / src_rel).is_file(), src_rel)
        workflow = (ROOT / manifest["workflow_template"]).read_text(encoding="utf-8")
        self.assertEqual([name for name, pat in mod.WORKFLOW_FORBIDDEN if pat.search(workflow)], [])

    def test_fails_closed_on_missing_or_invalid_terms_file(self):
        bad_terms = self.tmp / "bad.txt"
        bad_terms.write_text("[unclosed\n", encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), "--terms", str(bad_terms), "--out", str(self.out), "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 2)
        missing = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo), "--out", str(self.out), "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(missing.returncode, 2)


if __name__ == "__main__":
    unittest.main()
