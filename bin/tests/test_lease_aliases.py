"""Proven repository aliases must agree across claims, legacy observations and releases."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from control_plane.leases import LeaseError, LeaseStore, paths_overlap  # noqa: E402

FULL = "sisodias/siso-omarchy"
SHORT = "siso-omarchy"
LEGACY = "siso-os"


class Aliases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = LeaseStore(str(Path(temp.name) / "leases.sqlite"))

    def test_short_and_qualified_names_conflict_both_ways(self):
        for src, dst in [(FULL, SHORT), (SHORT, LEGACY), (LEGACY, FULL)]:
            with self.subTest(src=src):
                first = self.store.claim("a", "one", src, "bin/*", "own tools")["lease"]
                self.assertEqual(self.store.check(dst, "bin/tool", owner="b")["status"], "conflict")
                self.assertEqual(self.store.claim("b", "two", dst, "bin/tool", "other")["status"], "conflict")
                self.assertEqual(self.store.list(repo=dst)["leases"][0]["id"], first["id"])
                self.assertEqual(self.store.release(owner="a", repo=dst)["released"], 1)

    def test_old_rows_renew_without_copy_and_expire_normally(self):
        old = self.store.claim("a", "one", SHORT, "bin/tool", "own", now=100)["lease"]
        # Simulate a database written before alias support.
        with self.store._conn() as c:
            c.execute("UPDATE leases SET repo=? WHERE id=?", (LEGACY, old["id"]))
        self.assertEqual(self.store.claim("a", "one", FULL, "bin/tool", "own", now=110)["lease"]["id"], old["id"])
        self.assertEqual(self.store.list(repo=SHORT, include_expired=True, now=10000)["count"], 1)
        self.assertEqual(self.store.check(FULL, "bin/tool", owner="b", now=10000)["status"], "ok")

    def test_every_spelling_of_one_repo_clashes(self):
        """Different spellings of one repo (short name, org/name, HTTPS/SSH URL, local path) must clash and store normalized."""
        spellings = ["acme-app", "ACME/acme-app", "https://github.com/ACME/acme-app.git",
                     "git@github.com:ACME/acme-app.git", "/Users/user/Projects/acme-app/"]
        for src in spellings:
            for dst in spellings:
                with self.subTest(src=src, dst=dst):
                    mine = self.store.claim("a", "one", src, "pkg/", "own")["lease"]
                    self.assertIn(mine["repo"], ("acme/acme-app", "acme-app"))
                    self.assertEqual(self.store.claim("b", "two", dst, "pkg/x.ts", "other")["status"], "conflict")
                    self.assertEqual(self.store.claim("a", "one", dst, "pkg/", "own")["lease"]["id"], mine["id"])
                    self.store.claim("b", "two", dst, "pkg/x.ts", "other", force=True)
                    self.assertEqual(len(self.store.list()["overlaps"]), 1)
                    self.assertEqual(self.store.release(owner="b", repo=src)["released"], 1)
                    self.assertEqual(self.store.release(lease_id=mine["id"])["released"], 1)

    def test_stored_repo_is_normalized_on_insert(self):
        cases = [
            ("https://github.com/ACME/Demo.git", "acme/demo"),
            ("git@github.com:ACME/Demo.git", "acme/demo"),
            ("ACME/Demo/", "acme/demo"),
            ("siso-os", "sisodias/siso-omarchy"),
            ("siso-omarchy", "sisodias/siso-omarchy"),
            ("/tmp/work/demo-app/", "demo-app"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                lease = self.store.claim("a", "one", raw, "src/a.py", "norm test")["lease"]
                self.assertEqual(lease["repo"], expected)
                self.store.release(lease_id=lease["id"])

    def test_two_claims_that_share_a_path_clash_however_they_are_written(self):
        """On 24 Dec 2026 the first nine pairs were "no overlap", so two agents could hold the same file."""
        clash = [("**/x.ts", "src"), ("*/foo.ts", "src/f*"), ("a/../b/c.ts", "b/c.ts"), ("a//b.ts", "a/b.ts"), ("/repo/a.ts", "a.ts"),
                 ("A/b.ts", "a/b.ts"), ("src/./x", "src/x"), ("*.ts", "src"), ("**/test/**", "src/t*"),
                 ("app/[id]/page.tsx", "app/[id]"), ("app/[ab].ts", "app/b.ts"), ("src/a*z", "src/*yz"), ("src", "src/**"), ("x?z", "x*"), ("/work/repo", "a.ts"), (".", "a")]
        apart = [("a/b.ts", "a/b"), ("pkg", "pkgs/x"), ("agents/machine-profile*.md", "agents/x.md"), ("bin/siso-fleet-update*", "bin/siso-leverage"),
                 ("src/a?c", "src/ac"), ("/repo/a.ts", "/repo/b.ts"), ("a/../b", "a")]
        for want, pairs in ((True, clash), (False, apart)):
            for a, b in pairs:
                with self.subTest(a=a, b=b):
                    self.assertEqual((paths_overlap(a, b), paths_overlap(b, a)), (want, want))

    def test_a_claim_that_is_too_long_is_refused_and_never_cut(self):
        """Until 24 Dec 2026 the 65th path was dropped in silence, and another agent could claim it."""
        many = [f"src/{n}.ts" for n in range(65)]
        self.assertEqual(len(self.store.claim("a", "one", FULL, many[:64], "own")["lease"]["paths"]), 64)
        for ask in (lambda: self.store.claim("b", "two", FULL, many, "own"), lambda: self.store.check(FULL, many, owner="b")):
            with self.assertRaisesRegex(LeaseError, "65 paths in one claim, at most 64"):
                ask()

    def test_same_name_in_another_organisation_is_another_repo(self):
        self.store.claim("a", "one", "ACME/site", "pkg/", "own")
        self.assertEqual(self.store.claim("b", "two", "siso-os/site", "pkg/", "other")["status"], "ok")
        self.assertEqual(self.store.release(owner="a", repo="siso-os/site")["released"], 0)

    def test_other_organization_and_other_path_stay_independent(self):
        self.store.claim("a", "one", FULL, "bin/tool", "own")
        self.assertEqual(self.store.check(LEGACY, "src/foo", owner="b")["status"], "ok")
        other = self.store.claim("a", "one", "another/siso-omarchy", "bin/tool", "own")
        self.assertEqual(self.store.check("unrelated/siso-os", "bin/tool", owner="b")["status"], "ok")
        self.assertEqual(self.store.release(owner="a", repo=SHORT)["released"], 1)
        self.assertEqual(self.store.list()["leases"][0]["id"], other["lease"]["id"])


if __name__ == "__main__":
    unittest.main()
