"""bin/pr-cost.py (Agent OS v2 step 2, INV-11): dollars per clean PR per house from fixture inputs, no network, no
ledger. An input that cannot be read shows UNKNOWN with its age or error and never a zero, and --check says FAIL."""
import contextlib, importlib.util, io, json, os, sqlite3, subprocess, tempfile, time, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("pr_cost", os.path.join(os.path.dirname(HERE), "pr-cost.py"))
pc = importlib.util.module_from_spec(spec)
with mock.patch.dict(os.environ, SISO_OVERLAY=os.path.join(HERE, "fixtures", "overlay")):   # its own houses, not the fleet's
    spec.loader.exec_module(pc)

SISO_REPO, OMARCHY_REPO = pc.HOUSES["SISO"]
HOME = "/home/user"
T1 = pc.iso("2026-12-05T03:00:00Z")
T0 = T1 - 7 * 86400
IN = "2026-12-02T10:00:00Z"      # inside the window
OUT = "2026-11-20T10:00:00Z"     # before it


def call(usd, session, cwd, login="plan-b+claude", priced=True):
    return {"total": usd, "session": session, "cwd": cwd, "login": login, "file": "", "priced": priced}


CLAUDE = [call(100.0, "s-acme", HOME + "/ACME_Workspace/worktrees/acme/main"),
          call(50.0, "s-old", HOME + "/ACME_Workspace/x"),                       # a retired thread's call
          call(30.0, "s-siso", HOME + "/SISO_Workspace/_data/worktrees/siso/main"),
          call(20.0, "s-none", HOME + "/Projects/siso-os"),                     # no T3 thread: active
          call(9.0, "s-sam", HOME + "/OrnB_Workspace/x")]                     # Ørn B: left out
CODEX = [call(10.0, "s-siso", HOME + "/SISO_Workspace/x", login="codex"),
         call(4.0, "s-acme", HOME + "/ACME_Workspace/x", login="codex")]
THREADS = {"s-acme": ("t-acme", ""), "s-old": ("t-old", ""), "s-siso": ("t-siso", ""), "s-sam": ("t-sam", "")}
FLEET = {"leads": [{"thread": "t-siso"}], "owners": [],
         "retired": [{"thread": "t-old"}, {"thread": "t-gone", "previous": ["t-siso"]}]}   # t-siso is a lead again
FIXED = {"measured_at": "2026-12-04T23:43Z", "houses": {
    "ACME": {"repo": "example-org/app", "fixes": [{"merged": IN, "refixes": [1]}, {"merged": IN, "refixes": []},
                                                    {"merged": OUT, "refixes": [2]}]},
    "SISO": {"repo": SISO_REPO, "fixes": [{"merged": IN, "refixes": [3]}]}}}


def prs(n, lines=10):
    return [{"number": i, "additions": lines, "deletions": i, "mergedAt": IN} for i in range(n)]


PRS = {"example-org/app": prs(5), SISO_REPO: prs(3, 40), OMARCHY_REPO: prs(2, 4)}


def build(ledger=None, fleet=FLEET, fixed=None, prs_in=None):
    ledger = ledger if ledger is not None else (CLAUDE, CODEX, THREADS, lambda login, f: "")
    return pc.build(T0, T1, 7, ledger, fleet, fixed if fixed is not None else (FIXED, 3.3),
                    prs_in if prs_in is not None else PRS, home=HOME)


def row(res, label):
    return next(r for r in res["rows"] if r["label"] == label)


class Arithmetic(unittest.TestCase):
    def test_acme_dollars_per_clean_pr_split_active_retired(self):
        res = build()
        h = res["houses"]["ACME"]
        self.assertEqual(h["claude_total"], {"v": 150.0, "tag": "MEASURED"})
        self.assertEqual(h["claude_active"], {"v": 100.0, "tag": "MEASURED"})
        self.assertEqual(h["claude_retired"], {"v": 50.0, "tag": "MEASURED"})
        self.assertEqual(h["codex_active"], {"v": 4.0, "tag": "PROXY"})
        r = row(res, "ACME")
        self.assertEqual((r["merged"]["v"], r["refixes"]["v"], r["clean"]["v"]), (5, 1, 4))   # the old re-fix is outside
        self.assertEqual(r["per_clean"], {"v": 25.0, "tag": "MEASURED"})
        self.assertEqual(r["per_clean_with_codex"], {"v": 26.0, "tag": "PROXY"})
        self.assertEqual(r["median_lines"]["v"], 12)                   # 10 + (0..4), median 12

    def test_siso_counts_a_live_lead_as_active_and_leaves_ornb_out(self):
        res = build()
        s = res["houses"]["SISO"]
        self.assertEqual((s["claude_active"]["v"], s["claude_retired"]["v"]), (50.0, 0.0))
        self.assertNotIn("Ørn B", res["houses"])
        r = row(res, "SISO: siso")
        self.assertEqual((r["merged"]["v"], r["clean"]["v"], r["per_clean"]["v"]), (3, 2, 25.0))
        both = row(res, "SISO: both")
        self.assertEqual(both["merged"]["v"], 5)
        self.assertIn("unknown", both["refixes"])                       # siso-omarchy is not in fixed-twice.json
        self.assertIn("unknown", both["per_clean"])
        self.assertEqual(row(res, "SISO: siso-omarchy")["per_clean"], {"na": "spend is per house, not per repo"})
        self.assertEqual(pc.check(res), (True, []))

    def test_missing_ledger_is_unknown_never_zero(self):
        res = build(ledger="ledger missing at /nowhere/ledger.py")
        for house in ("ACME", "SISO"):
            self.assertEqual(res["houses"][house]["claude_active"], {"unknown": "ledger missing at /nowhere/ledger.py"})
        self.assertIn("unknown", row(res, "ACME")["per_clean"])
        text = pc.render(res)
        self.assertIn("UNKNOWN (ledger missing at /nowhere/ledger.py)", text)
        self.assertNotIn("$0", text)
        ok, bad = pc.check(res)
        self.assertFalse(ok)
        self.assertTrue(any("claude_active" in b for b in bad))

    def test_gh_failing_is_unknown_with_its_error(self):
        res = build(prs_in={**PRS, "example-org/app": "gh failed: HTTP 502"})
        r = row(res, "ACME")
        self.assertEqual(r["merged"], {"unknown": "example-org/app: gh failed: HTTP 502"})
        self.assertIn("unknown", r["clean"])
        self.assertIn("UNKNOWN (example-org/app: gh failed: HTTP 502)", pc.render(res))
        self.assertFalse(pc.check(res)[0])

    def test_missing_fleet_leaves_the_split_unknown(self):
        res = build(fleet="fleet.json missing")
        h = res["houses"]["ACME"]
        self.assertEqual(h["claude_total"]["v"], 150.0)
        self.assertEqual(h["claude_active"], {"unknown": "fleet.json missing"})


class Inputs(unittest.TestCase):
    def test_house_by_cwd_then_seat(self):
        h = lambda cwd, login="x", seat="": pc.house_of({"cwd": cwd, "login": login}, lambda l, f: seat, HOME)
        self.assertEqual(h(HOME + "/ACME_Workspace/a"), "ACME")
        self.assertEqual(h(HOME + "/SISO_Workspace/a", seat="ACME"), "SISO")     # the shared ACME seat on SISO work
        self.assertEqual(h(HOME + "/.t3/scratch/x", seat="ACME"), "ACME")
        self.assertEqual(h("/tmp"), "SISO")
        self.assertEqual(h(HOME + "/OrnB_Workspace"), "Ørn B")

    def test_retired_threads_skip_a_thread_that_is_a_lead_now(self):
        self.assertEqual(pc.retired_threads(FLEET), {"t-old", "t-gone"})

    def test_stale_or_missing_or_symlink_file_is_unknown(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "fixed-twice.json")
            self.assertEqual(pc.read_json(p, T1), (None, "fixed-twice.json missing"))
            json.dump({"measured_at": "2026-12-03T11:00:00Z"}, open(p, "w"))
            self.assertEqual(pc.read_json(p, T1), (None, "fixed-twice.json is 40 h old (limit 36 h)"))
            json.dump({"measured_at": "2026-12-04T23:00:00Z"}, open(p, "w"))
            (d_, age), why = pc.read_json(p, T1)
            self.assertIsNone(why)
            self.assertAlmostEqual(age, 4.0)
            link = os.path.join(d, "linked.json")
            os.symlink(p, link)
            self.assertEqual(pc.read_json(link, T1), (None, "linked.json is a symlink (refused)"))

    def test_gh_merged_filters_the_window_and_raises_on_failure(self):
        out = json.dumps([{"number": 1, "additions": 1, "deletions": 1, "mergedAt": IN},
                          {"number": 2, "additions": 1, "deletions": 1, "mergedAt": "2026-11-28T01:00:00Z"}])
        ok = lambda *a, **k: subprocess.CompletedProcess(a, 0, out, "")
        self.assertEqual([x["number"] for x in pc.gh_merged("o/r", T0, run=ok)], [1])
        bad = lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "HTTP 502: Bad Gateway")
        with self.assertRaisesRegex(RuntimeError, "gh failed: HTTP 502"):
            pc.gh_merged("o/r", T0, run=bad)


class Attribution(unittest.TestCase):
    """CR-06: a call's house is its T3 project's first, so T3 worktrees and Sam-seat calls in a ACME thread are ACME's."""
    PROJ = {"sessions": {"s-acme-wt": (HOME + "/ACME_Workspace/worktrees/acme/main", "ACME"),
                         "s-sam-acme": (HOME + "/ACME_Workspace/worktrees/acme/main", "ACME"),
                         "s-sam-ornb": (HOME + "/OrnB_Workspace", "SAM · Ørn B Co"),
                         "s-scratch": (HOME + "/.t3/scratch", "No project")},
            "worktrees": {HOME + "/.t3/worktrees/main/t3-abc": (HOME + "/ACME_Workspace/worktrees/acme/main", "ACME")}}

    def h(self, session, cwd, login="plan-b+claude", seat=""):
        return pc.house_of({"session": session, "cwd": cwd, "login": login}, lambda l, f: seat, HOME, self.PROJ)

    def test_t3_worktree_session_is_its_projects_house_not_siso(self):
        wt = HOME + "/.t3/worktrees/main/t3-abc/sub"
        self.assertEqual(pc.house_of({"session": "x", "cwd": wt}, lambda l, f: "", HOME), "SISO")     # before: the seat fallback
        self.assertEqual(self.h("s-acme-wt", wt), "ACME")                                              # by session project
        self.assertEqual(self.h("unknown", HOME + "/.t3/worktrees/main/t3-abc/sub"), "ACME")           # by T3 worktree path

    def test_sam_seat_in_a_acme_thread_is_acme_and_in_ornb_is_ornb(self):
        self.assertEqual(self.h("s-sam-acme", HOME + "/.config/x", "sam", seat="Ørn B"), "ACME")
        self.assertEqual(self.h("s-sam-ornb", HOME + "/.config/x", "sam", seat="Ørn B"), "Ørn B")
        self.assertEqual(self.h("nothing", HOME + "/.config/x", "sam", seat="Ørn B"), "Ørn B")      # no thread: the seat decides

    def test_scratch_project_falls_through_to_cwd_then_seat(self):
        self.assertEqual(self.h("s-scratch", HOME + "/ACME_Workspace/a"), "ACME")
        self.assertEqual(self.h("s-scratch", "/tmp", seat="ACME"), "ACME")

    def test_read_projects_is_read_only_and_maps_sessions_worktrees_and_unpriced_threads(self):
        d = tempfile.mkdtemp()
        db = os.path.join(d, "t3.sqlite")
        c = sqlite3.connect(db)
        c.executescript("""create table projection_projects(project_id, title, workspace_root);
            create table orchestration_v2_projection_threads(thread_id, project_id, payload_json);
            create table orchestration_v2_projection_provider_threads(thread_id, payload_json, driver, updated_at);""")
        c.execute("insert into projection_projects values('p1','ACME',?)", (HOME + "/ACME_Workspace/worktrees/acme/main",))
        c.execute("insert into orchestration_v2_projection_threads values('t1','p1',?)", (json.dumps({"worktreePath": "/w/1"}),))
        c.execute("insert into orchestration_v2_projection_threads values('t2','p1','{}')")
        for tid, nid, drv in (("t1", "n-claude", "claudeAgent"), ("t2", "n-gem", "antigravity")):
            c.execute("insert into orchestration_v2_projection_provider_threads values(?,?,?,?)",
                      (tid, json.dumps({"nativeThreadRef": {"nativeId": nid}}), drv, "2999-01-01T00:00:00.000Z"))
        c.commit(); c.close()
        info, why = pc.read_projects(0, db)
        self.assertIsNone(why)
        self.assertEqual(info["sessions"]["n-claude"][1], "ACME")
        self.assertEqual(info["worktrees"]["/w/1"][1], "ACME")
        with self.assertRaises(sqlite3.OperationalError):          # the way pr-cost opens it cannot write
            ro = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            ro.execute("insert into projection_projects values('x','x','x')")
        share = pc.unpriced_share(info, {}, {}, HOME)["ACME"]
        self.assertEqual((share["threads"], share["unpriced_threads"], share["share"]), (2, 1, 50.0))
        self.assertEqual(pc.read_projects(0, os.path.join(d, "none.sqlite"))[0], None)

    def test_build_moves_the_dollars_and_prints_the_unpriced_share(self):
        calls = [call(100.0, "s-acme-wt", HOME + "/.t3/worktrees/main/t3-abc"), call(10.0, "s-siso", HOME + "/SISO_Workspace/x")]
        info = dict(self.PROJ, active=[(HOME + "/ACME_Workspace/x", "ACME", "claudeAgent"), (HOME + "/ACME_Workspace/x", "ACME", "antigravity")])
        res = pc.build(T0, T1, 7, (calls, [], {}, lambda l, f: "", info, None), FLEET, (FIXED, 1.0),
                       {"example-org/app": prs(2), SISO_REPO: prs(1), OMARCHY_REPO: prs(1)}, HOME)
        self.assertEqual(res["houses"]["ACME"]["claude_total"]["v"], 100.0)
        self.assertEqual(res["houses"]["SISO"]["claude_total"]["v"], 10.0)
        self.assertEqual(res["unpriced"]["ACME"]["share"], 50.0)
        self.assertIn("ACME unpriced share: 1 of 2 active T3 threads (50.0%)", pc.render(res))


class Cli(unittest.TestCase):
    def run_main(self, res, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = pc.main(list(argv), gather=lambda days: res)
        return code, buf.getvalue()

    def test_check_pass_and_fail_last_line(self):
        good, bad = build(), build(ledger="ledger missing at /nowhere")
        code, out = self.run_main(good, "--check")
        self.assertEqual((code, out.strip().splitlines()[-1]), (0, "PASS"))
        code, out = self.run_main(bad, "--check")
        self.assertEqual((code, out.strip().splitlines()[-1]), (1, "FAIL"))

    def test_json_carries_the_cells_and_the_check(self):
        res = build()
        code, out = self.run_main(res, "--json")
        d = json.loads(out)
        self.assertEqual(code, 0)
        self.assertEqual(d["check"], {"ok": True, "missing": []})
        self.assertEqual(row(d, "ACME")["per_clean"]["tag"], "MEASURED")

    def test_fixed_flag_is_forwarded_to_gather(self):
        seen = {}
        res = build()
        def fake_gather(days, fixed_path=None):
            seen["days"] = days
            seen["fixed_path"] = fixed_path
            return res
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = pc.main(["--json", "--fixed", "/isolated/factory/fixed-twice.json"], gather=fake_gather)
        self.assertEqual(code, 0)
        self.assertEqual(seen, {"days": 7, "fixed_path": "/isolated/factory/fixed-twice.json"})

    def test_no_model_call_in_the_file(self):
        src = open(os.path.join(os.path.dirname(HERE), "pr-cost.py")).read()
        for word in ("import anthropic", "import openai", "claude -p", "messages.create", "codex exec"):
            self.assertFalse(word in src, word)


if __name__ == "__main__":
    unittest.main()
