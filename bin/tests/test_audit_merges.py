"""factory audit-merges: red merges are flagged, green merges never are (mocked gh fixtures, no network)."""
import contextlib, importlib.util, io, json, os, unittest
from unittest.mock import patch

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("audit_merges", os.path.join(BIN, "audit-merges.py"))
AM = importlib.util.module_from_spec(spec)
spec.loader.exec_module(AM)

R = "o/r"


def rollup(*pairs, at="2026-12-14T12:20:00Z"):
    return {"statusCheckRollup": {"contexts": {"nodes": [
        {"databaseId": i, "name": n, "status": "COMPLETED", "conclusion": c.upper(), "completedAt": at} for i, (n, c) in enumerate(pairs)]}}}


def pr(n, head, landed=None):
    return {"number": n, "mergedAt": "2026-12-14T12:25:26Z", "baseRefName": "main", "headRefOid": f"head{n}", "url": f"https://github.com/{R}/pull/{n}",
            "mergeCommit": {"oid": f"landed{n}", **(landed or {"statusCheckRollup": None})}, "commits": {"nodes": [{"commit": head}]}}


STATUS = {"statusCheckRollup": {"contexts": {"nodes": [{"context": "fast", "state": "SUCCESS", "createdAt": "2026-12-14T12:20:00Z"}]}}}
PULLS = [pr(63, rollup(("fast", "failure"), ("heavy", "skipped"))), pr(64, rollup(("fast", "success"), ("heavy", "skipped"))),
         pr(65, rollup(("heavy", "success"))), pr(66, rollup(("fast", "failure"), ("fast", "success"))), pr(67, STATUS)]


def fixtures(required=None, rules=None):
    return {f"repos/{R}/branches/main/protection/required_status_checks": required, f"repos/{R}/rules/branches/main": rules}


@contextlib.contextmanager
def github(rest, pulls=PULLS):
    with patch.object(AM, "gh_api", side_effect=rest.get), patch.object(AM, "merged_pulls", side_effect=lambda repo, n: ("main", pulls)):
        yield


def run_audit(rest, pulls=PULLS, **how):
    with github(rest, pulls):
        return {r["number"]: r for r in AM.audit(R, **how)["merges"]}


class AuditMerges(unittest.TestCase):
    def test_required_from_protection_flags_red_and_missing_only(self):
        rows = run_audit(fixtures(required={"contexts": ["fast"]}))
        self.assertEqual(sorted(rows), [63, 64, 65, 66, 67])
        self.assertEqual((rows[63]["red"], rows[63]["failing"]), (True, ["fast"]))
        self.assertEqual((rows[65]["red"], rows[65]["missing"]), (True, ["fast"]))
        for green in (64, 66, 67):  # green, a passing rerun, a passing commit status: zero false positives
            self.assertFalse(rows[green]["red"], rows[green])

    def test_ruleset_required_checks_count(self):
        rules = [{"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "fast"}]}}]
        rows = run_audit(fixtures(rules=rules))
        self.assertEqual({n for n, r in rows.items() if r["red"]}, {63, 65})

    def test_no_protection_counts_every_reported_check(self):
        rows = run_audit(fixtures())  # private repo on a free plan: protection and rulesets read as None
        self.assertEqual({n for n, r in rows.items() if r["red"]}, {63})

    def test_a_batch_counts_when_it_passed_before_the_merge(self):
        head = rollup(("heavy", "success"))
        rows = run_audit(fixtures(required={"contexts": ["fast"]}), [
            pr(1, head, landed=rollup(("fast", "success"), at="2026-12-14T12:25:00Z")),
            pr(2, head, landed=rollup(("fast", "success"), at="2026-12-14T12:30:00Z"))])
        self.assertFalse(rows[1]["red"], "its batch had passed")
        self.assertTrue(rows[2]["red"], "it went in unchecked, whatever main said later")

    def test_since_leaves_older_merges_out(self):
        self.assertEqual(run_audit(fixtures(), since="2026-12-15T00:00:00Z"), {})

    def test_a_merge_into_a_side_branch_is_not_a_landing(self):
        side = [{**pr(1, rollup(("fast", "failure"))), "baseRefName": "fix/a"}]
        self.assertEqual(run_audit(fixtures(), side), {})
        self.assertTrue(run_audit(fixtures(), side, base="fix/a")[1]["red"])

    def test_json_cli_and_exit_codes(self):
        out = io.StringIO()
        with github(fixtures(required={"contexts": ["fast"]})), contextlib.redirect_stdout(out):
            self.assertEqual(AM.main([R, "--json"]), 1)
        self.assertEqual(json.loads(out.getvalue())["red"], 2)
        with patch.object(AM, "merged_pulls", side_effect=RuntimeError("down")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(AM.main([R]), 2)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(AM.main([]), 2)


if __name__ == "__main__":
    unittest.main()
