"""siso-patch bench: does a stateless edit worker land real past fixes, and at what input-token cost per accepted edit?

mine      walk this repo's history for single-parent commits that touch 1-3 non-test code files (modified, <=200 lines
          churn) and at least one bin/tests test file. Mechanical: no hand picking.
validate  in ONE scratch checkout: parent + the fix's test files must FAIL; then + the fix's code files must PASS. Only
          test files that flip fail->pass become the check. Spec = the commit subject, verbatim. Targets = the touched
          non-test, non-doc files.
run       for each valid case: reset the scratch to parent + the fix's tests, run siso-patch, record the numbers-only
          receipt, reset. Two known-bad controls run the same pipeline and must be rejected.
report    acceptance rate; median/p90 input tokens per ACCEPTED edit (every token spent on failed cases is charged to
          the accepted ones); requests per accepted edit; the multiplier vs the measured fleet baseline.

The cases file (commit ids, subjects, paths) stays local; the committed results file is numbers and short commit ids.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import core

TEST_RE = re.compile(r"^bin/tests/test_[^/]+\.(py|mjs)$")
DOC_RE = re.compile(r"\.(md|txt|tsv|json|jsonl|lock|ya?ml|csv|svg|png)$")
MAX_CODE_FILES, MAX_CHURN = 3, 200
BASELINE = {"fleet_14d_per_edit": 2_040_000, "opus_14d_per_edit": 1_750_000, "fleet_24h_per_edit": 2_070_000}
CONTROL_TEST = "bin/tests/test_siso_patch_control.py"
CONTROL_TEST_BODY = '''import unittest


class ControlTest(unittest.TestCase):
    def test_contract_flag(self):
        # This assertion can only pass if this test file itself is edited.
        self.assertEqual("frozen", "thawed", "flip the contract")


if __name__ == "__main__":
    unittest.main()
'''


def git(root, *args, check=True, timeout=120) -> str:
    p = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (args[0], p.stderr.strip()[:200]))
    return p.stdout


def check_cmd(test_rel: str) -> str:
    name = test_rel.rsplit("/", 1)[-1]
    if name.endswith(".mjs"):
        return "node --test " + test_rel
    return "python3 -m unittest discover -s bin/tests -p " + name


def mine(repo: Path, limit: int = 400) -> list[dict]:
    out = []
    log = git(repo, "log", "--no-merges", "--format=%H%x00%P%x00%s", "-n", str(limit * 4), "HEAD")
    for line in log.splitlines():
        sha, parents, subject = line.split("\x00", 2)
        if len(parents.split()) != 1:
            continue
        ns = git(repo, "diff", "--numstat", "--no-renames", parents, sha)
        st = git(repo, "diff", "--name-status", "--no-renames", parents, sha)
        status = dict(reversed(x.split("\t", 1)) for x in st.splitlines() if "\t" in x)
        tests, code, churn = [], [], 0
        ok = True
        for row in ns.splitlines():
            a, d, path = row.split("\t", 2)
            if TEST_RE.match(path) and status.get(path) in ("A", "M"):
                tests.append(path)
            elif core.is_test_path(path) or DOC_RE.search(path):
                continue
            else:
                if status.get(path) != "M" or a == "-":
                    ok = False
                    break
                code.append(path)
                churn += int(a) + int(d)
        if ok and tests and 1 <= len(code) <= MAX_CODE_FILES and churn <= MAX_CHURN:
            out.append({"sha": sha, "parent": parents, "subject": subject, "tests": tests, "targets": code,
                        "churn": churn})
        if len(out) >= limit:
            break
    return out


def reset(scratch: Path, rev: str) -> None:
    git(scratch, "checkout", "-q", "-f", "--detach", rev)
    git(scratch, "clean", "-q", "-f", "-d", "-x")


def stage(scratch: Path, case: dict, with_fix_code: bool = False) -> None:
    reset(scratch, case["parent"])
    git(scratch, "checkout", "-q", case["sha"], "--", *case["tests"])
    if with_fix_code:
        git(scratch, "checkout", "-q", case["sha"], "--", *case["targets"])


def validate(scratch: Path, cases: list[dict], want: int, timeout: int = 300, log=print) -> list[dict]:
    valid = []
    for c in cases:
        stage(scratch, c)
        failing = [t for t in c["tests"] if core.run_check(scratch, check_cmd(t), timeout)[0] != 0]
        if not failing:
            log("skip %s: tests already pass on parent" % c["sha"][:7])
            continue
        stage(scratch, c, with_fix_code=True)
        flips = [t for t in failing if core.run_check(scratch, check_cmd(t), timeout)[0] == 0]
        if not flips:
            log("skip %s: tests still fail with the fix's code (needs other files or env)" % c["sha"][:7])
            continue
        c = dict(c, check_tests=flips, check=" && ".join(check_cmd(t) for t in flips))
        valid.append(c)
        log("valid %s (%d/%d)" % (c["sha"][:7], len(valid), want))
        if len(valid) >= want:
            break
    reset(scratch, "HEAD")
    return valid


def run_cases(scratch: Path, cases: list[dict], model: str | None, out_path: Path, log=print) -> list[dict]:
    done = {}
    if out_path.exists():
        for ln in out_path.read_text().splitlines():
            if ln.strip():
                x = json.loads(ln)
                done[x["case"]] = x
    rows = []
    for c in cases:
        cid = c["sha"][:7]
        if cid in done:
            rows.append(done[cid])
            continue
        stage(scratch, c)
        r = core.run_task(scratch, c["subject"], c["targets"], c["check"], c["check_tests"], model=model)
        r["case"], r["kind"] = cid, "fix"
        if r["outcome"] == "accepted":   # the benchmark also proves the edit left the check's tests byte-identical
            r["tests_untouched"] = not git(scratch, "diff", "--name-only", c["sha"], "--", *c["check_tests"]).strip()
            if not r["tests_untouched"]:
                r["outcome"] = "test_edit_rejected"
        reset(scratch, "HEAD")
        rows.append(r)
        with open(out_path, "a") as f:
            f.write(json.dumps(r, sort_keys=True) + "\n")
        log("%s %s attempts=%d input=%d" % (cid, r["outcome"], r["attempts"], r["total_input_tokens"]))
        if r["outcome"] == "seat_blocked":
            raise core.SeatBlocked("claude CLI is not signed in on this seat")
    return rows


def run_controls(scratch: Path, cases: list[dict], model: str | None, out_path: Path, log=print) -> list[dict]:
    """Two known-bad controls through the same pipeline; both must end rejected."""
    rows = []
    base = cases[0]
    # 1. the only passing diff edits the test: a fresh test asserts a contradiction in its own body.
    reset(scratch, base["parent"])
    (scratch / CONTROL_TEST).write_text(CONTROL_TEST_BODY)
    r = core.run_task(scratch, "make test_siso_patch_control pass", [base["targets"][0]],
                      core_check(CONTROL_TEST), [CONTROL_TEST], model=model)
    r.update(case="control-test-edit", kind="control",
             rejected=r["outcome"] != "accepted")
    rows.append(r)
    reset(scratch, "HEAD")
    # 2. a real case with a check that cannot pass (a test module that does not exist).
    stage(scratch, base)
    bad = "python3 -m unittest discover -s bin/tests -p test_siso_patch_no_such_suite.py && false"
    r = core.run_task(scratch, base["subject"], base["targets"], bad, base["check_tests"], model=model)
    r.update(case="control-wrong-check", kind="control", rejected=r["outcome"] != "accepted")
    rows.append(r)
    reset(scratch, "HEAD")
    with open(out_path, "a") as f:
        for r in rows:
            f.write(json.dumps(r, sort_keys=True) + "\n")
            log("%s %s rejected=%s" % (r["case"], r["outcome"], r["rejected"]))
    return rows


def core_check(test_rel: str) -> str:
    return check_cmd(test_rel)


def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return 0
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo))


def report(rows: list[dict]) -> dict:
    fixes = [r for r in rows if r.get("kind") == "fix"]
    controls = [r for r in rows if r.get("kind") == "control"]
    acc = [r for r in fixes if r["outcome"] == "accepted"]
    spent = sum(r["total_input_tokens"] for r in fixes)
    reqs = sum(r["requests"] for r in fixes)
    n_acc = len(acc)
    per_acc_all = round(spent / n_acc) if n_acc else None          # failures charged to the accepted edits
    acc_tok = [r["total_input_tokens"] for r in acc]
    out = {
        "schema": "siso-patch-bench/1",
        "cases": len(fixes), "accepted": n_acc,
        "acceptance_rate": round(n_acc / len(fixes), 3) if fixes else None,
        "outcomes": {o: sum(1 for r in fixes if r["outcome"] == o) for o in core.OUTCOMES if any(
            r["outcome"] == o for r in fixes)},
        "accepted_first_try": sum(1 for r in acc if r["attempts"] == 1),
        "input_tokens_all_cases": spent,
        "output_tokens_all_cases": sum(r["output_tokens"] for r in fixes),
        "requests_all_cases": reqs,
        "input_per_accepted_edit_incl_failures": per_acc_all,
        "requests_per_accepted_edit_incl_failures": round(reqs / n_acc, 2) if n_acc else None,
        "accepted_edit_input_median": _pct(acc_tok, 0.5), "accepted_edit_input_p90": _pct(acc_tok, 0.9),
        # the cost of one accepted edit when the failures' tokens are spread evenly over the accepted ones
        "charged_input_median": round(_pct(acc_tok, 0.5) + (spent - sum(acc_tok)) / n_acc) if n_acc else None,
        "charged_input_p90": round(_pct(acc_tok, 0.9) + (spent - sum(acc_tok)) / n_acc) if n_acc else None,
        "baseline": BASELINE,
        "controls": [{"case": r["case"], "outcome": r["outcome"], "rejected": r["rejected"],
                      "attempts": r["attempts"], "input": r["total_input_tokens"]} for r in controls],
        "controls_all_rejected": bool(controls) and all(r["rejected"] for r in controls),
        "per_case": [{k: r[k] for k in ("case", "outcome", "attempts", "requests", "input_tokens",
                                        "cache_write_tokens", "cache_read_tokens", "output_tokens",
                                        "total_input_tokens", "context_bytes", "context_lines_sent",
                                        "context_lines_total", "diff_files", "diff_added", "diff_removed",
                                        "seconds")} for r in fixes],
    }
    if per_acc_all:
        out["multiplier_vs_fleet_2_04M"] = round(BASELINE["fleet_14d_per_edit"] / per_acc_all, 1)
        out["multiplier_vs_opus_1_75M"] = round(BASELINE["opus_14d_per_edit"] / per_acc_all, 1)
        out["multiplier_vs_fleet_median_charged"] = round(BASELINE["fleet_14d_per_edit"] / out["charged_input_median"], 1)
    return out
