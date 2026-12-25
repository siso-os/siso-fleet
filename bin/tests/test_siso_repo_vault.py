"""siso-repo-vault restore: a copy on this machine first, else the GitHub release, never a download that does not match."""
import hashlib, json, os, subprocess, sys, tempfile, unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "siso-repo-vault"
GITHUB = {"host": "github", "store": "github:D/a@bundles", "bundle": "o__r.bundle"}
ELSEWHERE = {"host": "mini", "store": "/v", "bundle": "/v/o/r.bundle"}


def git(*a):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)


class Restore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = t = Path(tmp.name)
        self.asset = t / "release" / "o__r.bundle"
        self.asset.parent.mkdir()
        git("init", "-q", str(t / "src"))
        git("-C", str(t / "src"), "commit", "-q", "--allow-empty", "-m", "one")
        git("-C", str(t / "src"), "bundle", "create", str(self.asset), "--all")
        self.sha = hashlib.sha256(self.asset.read_bytes()).hexdigest()
        gh = t / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(f'#!/bin/sh\necho "$@" >> {t}/gh.log\nwhile [ "$1" != -D ]; do shift; done\ncp {self.asset} "$2/"\n')
        gh.chmod(0o755)

    def restore(self, *rows):
        cat = self.tmp / "repo-vault.jsonl"
        cat.write_text("".join(json.dumps({"repo": "o/r", "verified": True, "sha256": self.sha, **r}) + "\n" for r in rows))
        env = dict(os.environ, PATH=f"{self.tmp / 'bin'}:{os.environ['PATH']}",
                   SISO_REPO_VAULT_CATALOGUE=str(cat), SISO_REPO_VAULT_HOST="here")
        return subprocess.run([sys.executable, str(TOOL), "restore", "o/r", str(self.tmp / "out")],
                              env=env, capture_output=True, text=True)

    def test_downloads_from_github_when_no_copy_is_here(self):
        p = self.restore(ELSEWHERE, GITHUB)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.tmp / "out/.git").is_dir())
        self.assertIn("release download bundles -R D/a -p o__r.bundle", (self.tmp / "gh.log").read_text())
        self.assertEqual(list(self.tmp.glob(".repo-vault-*")), [])

    def test_a_copy_on_this_machine_is_used_first(self):
        p = self.restore({"host": "here", "store": "/x", "bundle": str(self.asset)}, GITHUB)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue((self.tmp / "out/.git").is_dir())
        self.assertFalse((self.tmp / "gh.log").exists())

    def test_a_download_that_does_not_match_is_refused(self):
        p = self.restore({**GITHUB, "sha256": "0" * 64})
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("does not match", p.stderr)
        self.assertFalse((self.tmp / "out").exists())


if __name__ == "__main__":
    unittest.main()
