"""Honest Atlas ingest of scout waves: unmeasured benchmark values, the narrowed e-mail check, and the mechanical
wave normalizer. Known-bad controls first: direction "down" still fails, the normalizer cannot produce a number the
wave did not give, and a real e-mail address still fails the privacy firewall."""
import copy
import datetime as dt
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.control_plane import leverage as LV  # noqa: E402
from tools.control_plane import leverage_ingest as LI  # noqa: E402

NOW = dt.datetime(2026, 12, 13, 6, 0, tzinfo=dt.timezone.utc)
CLI = REPO / "bin" / "siso-leverage-ingest"
LEV_CLI = REPO / "bin" / "siso-leverage"


def _seed(root: Path) -> None:
    (root / "benchmarks.jsonl").write_text(json.dumps({
        "id": "BM-SEED", "title": "seed", "domain": "token-burn", "unit": "%", "direction": "lower_is_better",
        "baseline": 10.0, "current": 10.0, "physics_ceiling": 1.0, "evidence": "[MEASURED] seed"}) + "\n")
    (root / "ideas.jsonl").write_text(json.dumps({
        "id": "IDEA-001", "title": "seed idea about warm caches", "domain": "token-burn", "target_benchmark": "BM-SEED",
        "status": "queued", "est_multiplier_x": 2.0, "effort": "S", "stacks_on": [],
        "evidence": "[MEASURED] seed", "proof_at": "2026-12-12"}) + "\n")
    (root / "scouts.jsonl").write_text("")


def _bm(**over):
    b = {"id": "BM-WAVE-ONE", "title": "share of input re-read", "unit": "%", "direction": "lower_is_better",
         "baseline": 29.1, "current": 29.1, "physics_ceiling": 11.9, "evidence": "[MEASURED] meter on Mini"}
    b.update(over)
    return b


def _payload(bms=None, ideas=None, graveyard=None, **over):
    p = {"schema": LI.PAYLOAD_SCHEMA, "scout": "wave-test", "domain": "token-burn", "at": "2026-12-13",
         "summary": "wave fixture", "benchmarks": bms if bms is not None else [_bm()],
         "ideas": ideas or [], "graveyard": graveyard or []}
    p.update(over)
    return p


def _wave():
    """A wave return.json in the loose shape the 13 Dec Opus waves used."""
    return {
        "schema": "scout/1", "slice": "fixture-slice", "at": "2026-12-13", "domain": "token-burn",
        "model": "claude-opus-5-5", "summary": ["first finding", "second finding"],
        "data_scope": {"measured": "fixture"},
        "new_benchmarks": [
            {"id": "BM-WV-DOWN", "domain": "token-burn", "title": "poll burn share", "unit": "%",
             "baseline": 8.9, "target": 1.0, "direction": "down", "evidence": "[MEASURED] meter: 112 of 1,260"},
            {"id": "BM-WV-UP", "domain": "token-burn", "title": "adoption share", "unit": "%",
             "baseline": 0.9, "target": 20.0, "direction": "up", "evidence": "[MEASURED] 5 of 559 calls"},
            {"id": "BM-WV-NODIR", "domain": "token-burn", "unit": "% of calls", "baseline": 14.9, "current": 14.9,
             "target": 5.0, "physics_ceiling": 0.0, "evidence": "[MEASURED] 1,764 of 11,865 calls"},
        ],
        "new_ideas": [
            {"id": "IDEA-WV-1", "title": "gate poll-only requests at fat context", "domain": "token-burn",
             "target_benchmark": "BM-WV-DOWN", "effort": "S", "est_multiplier_x": 1.1, "estimate_status": "estimated",
             "stacks_on": ["IDEA-001", "siso-omarchy#159"], "evidence": "[DERIVED] 1/(1-0.089)",
             "mechanism": "warn when a poll-only request rides a context over 100k", "falsifier": "share stays",
             "proof_date": "2026-12-20"},
            {"id": "IDEA-WV-2", "title": "symbol slices instead of whole reads", "domain": "token-burn",
             "target_benchmark": "BM-WV-UP", "effort": "S", "est_multiplier_x": None, "estimate_status": "unmeasured",
             "stacks_on": ["IDEA-WV-1"], "evidence": "[MEASURED] 23 whole-file reads", "boundary": "low"},
        ],
        "graveyard_additions": [
            {"title": "always-on repo map in every request", "domain": "token-burn", "target_benchmark": "BM-WV-UP",
             "killed": "[MEASURED] map costs more than it saves", "resurrect_if": "a map under 1k tokens"},
            {"title": "rewording tool descriptions", "domain": "token-burn",
             "killed": "[MEASURED] fixture already carried the hint"},
        ],
    }


class KnownBadControls(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _seed(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_direction_down_still_fails_at_ingest(self):
        res = LI.ingest_scout(_payload([_bm(direction="down")]), root=self.root, dry_run=True, now=NOW)
        it = res["items"][0]
        self.assertEqual(it["outcome"], "rejected_invalid_benchmark")
        self.assertIn("direction 'down'", it["reason"])

    def test_normalizer_never_synthesizes_a_number(self):
        raw = _wave()
        payload, _ = LI.normalize_wave(copy.deepcopy(raw))
        for kind_in, kind_out in (("new_benchmarks", "benchmarks"), ("new_ideas", "ideas"),
                                  ("graveyard_additions", "graveyard")):
            for src, out in zip(raw[kind_in], payload[kind_out]):
                allowed = set(LI.numbers_in(src))
                for n in LI.numbers_in(out):
                    self.assertIn(n, allowed, f"{kind_out} row produced {n} not present in its input row")
        # the missing current / ceiling are unknown, not copied from baseline or target
        down = payload["benchmarks"][0]
        self.assertIsNone(down["current"])
        self.assertIsNone(down["physics_ceiling"])
        self.assertEqual(down["estimate_status"], "unmeasured")
        # numbers the wave did give are copied unchanged
        nodir = payload["benchmarks"][2]
        self.assertEqual((nodir["baseline"], nodir["current"], nodir["physics_ceiling"], nodir["target"]),
                         (14.9, 14.9, 0.0, 5.0))
        self.assertNotIn("estimate_status", nodir)

    def test_normalizer_never_synthesizes_under_random_field_loss(self):
        rng = random.Random(1213)
        numeric = ("baseline", "current", "physics_ceiling", "target")
        for _ in range(300):
            row = {"id": "BM-R", "unit": "%", "evidence": "[MEASURED] r"}
            for f in numeric:
                if rng.random() < 0.6:
                    row[f] = rng.choice([None, 0, 0.0, 1, rng.uniform(-50, 5000), rng.randint(0, 10**6)])
            if rng.random() < 0.5:
                row["direction"] = rng.choice(["up", "down", None, "sideways", "lower_is_better"])
            payload, _ = LI.normalize_wave({"slice": "r", "domain": "token-burn", "new_benchmarks": [row]})
            out = payload["benchmarks"][0]
            allowed = set(LI.numbers_in(row))
            for n in LI.numbers_in(out):
                self.assertIn(n, allowed)
            for f in ("current", "physics_ceiling"):
                self.assertEqual(out[f], row.get(f))

    def test_real_email_still_fails_privacy(self):
        for addr in ("ping alice@example.com today", "a.b+tag@mail.example.org", "ops@two-words.test"):
            res = LI.ingest_scout(_payload([_bm(evidence=f"[MEASURED] {addr}")]), root=self.root, now=NOW)
            self.assertEqual(res["status"], "rejected", addr)
            self.assertEqual(res["rejection_reason"], "privacy_violation")
            self.assertNotIn(addr, json.dumps(res))

    def test_code_reference_name_at_line_passes_privacy(self):
        for text in ("context 'N lines; symbols: name@line...; continue", "slice foo@12 and bar@340",
                     "decorator @property", "see run@v2"):
            self.assertEqual(LI.privacy_scan({"evidence": text}), [], text)


class UnmeasuredBenchmarks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _seed(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def _one(self, **over):
        return LI.ingest_scout(_payload([_bm(**over)]), root=self.root, dry_run=True, now=NOW)["items"][0]

    def test_null_current_and_ceiling_accepted_only_as_explicit_unknown(self):
        ok = self._one(current=None, physics_ceiling=None, estimate_status="unmeasured")
        self.assertEqual(ok["outcome"], "accepted", ok["reason"])
        self.assertEqual(self._one(physics_ceiling=None, estimate_status="unmeasured")["outcome"], "accepted")

    def test_strict_about_everything_else(self):
        cases = {
            "null without status": dict(current=None),
            "unmeasured on a fully numeric row": dict(estimate_status="unmeasured"),
            "string current": dict(current="~5", estimate_status="unmeasured"),
            "empty ceiling": dict(physics_ceiling="", estimate_status="unmeasured"),
            "bool current": dict(current=True),
            "null baseline": dict(baseline=None, estimate_status="unmeasured", current=None),
            "other status": dict(current=None, estimate_status="estimated"),
            "non-numeric target": dict(target="soon"),
            "untagged evidence": dict(current=None, estimate_status="unmeasured", evidence="meter says so"),
        }
        for name, over in cases.items():
            self.assertNotEqual(self._one(**over)["outcome"], "accepted", name)

    def test_unmeasured_benchmark_renders_checks_and_hands_off(self):
        idea = {"title": "slice instead of whole read", "target_benchmark": "BM-WAVE-ONE", "effort": "S",
                "est_multiplier_x": None, "estimate_status": "unmeasured", "evidence": "[MEASURED] 23 reads",
                "proof_at": "2026-12-13", "falsifier": "f", "consumer_check_cmd": "true"}
        res = LI.ingest_scout(_payload([_bm(current=None, physics_ceiling=None, estimate_status="unmeasured",
                                            target=24.0)], ideas=[idea]), root=self.root, now=NOW)
        self.assertEqual(res["added"], 2, res["items"])
        bm = next(b for b in LV.load_atlas(self.root)["benchmarks"] if b["id"] == "BM-WAVE-ONE")
        self.assertEqual((bm["current"], bm["physics_ceiling"], bm["target"], bm["estimate_status"]),
                         (None, None, 24.0, "unmeasured"))
        m = LV.benchmark_metrics(bm)
        self.assertEqual((m["band"], m["headroom_x"], m["achieved_x"]), ("unmeasured", None, None))
        bmap = LV.benchmark_map(root=self.root)
        self.assertEqual(bmap["summary"]["unmeasured"], 1)
        self.assertEqual(bmap["benchmarks"][-1]["id"], "BM-WAVE-ONE")  # never ranked as untapped headroom
        nxt = LV.next_actions(root=self.root)
        self.assertNotIn("BM-WAVE-ONE", [b["id"] for b in nxt["untapped_benchmarks"]])
        self.assertEqual([b["id"] for b in nxt["unmeasured_benchmarks"]], ["BM-WAVE-ONE"])
        md = LV.render_atlas(self.root)
        self.assertIn("1 unmeasured", md)
        self.assertNotIn("None %", md)
        (self.root / "ATLAS.md").write_text(md)
        self.assertEqual(LV.validate_atlas(self.root)["errors"], [])
        pkt = LI.build_handoff(res["items"][1]["assigned_id"], "owner", root=self.root, now=NOW)
        self.assertIn("unmeasured", pkt["baseline_to_target"])

    def test_validate_flags_hand_edited_bad_benchmark(self):
        rows = [json.loads(x) for x in (self.root / "benchmarks.jsonl").read_text().splitlines()]
        rows[0]["current"] = None
        (self.root / "benchmarks.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        errs = LV.validate_atlas(self.root, check_rendered=False)["errors"]
        self.assertTrue(any("BM-SEED" in e and "non-numeric current" in e for e in errs), errs)

    def test_promote_fills_unknown_current_with_the_measurement(self):
        idea = {"title": "slice instead of whole read", "target_benchmark": "BM-WAVE-ONE", "effort": "S",
                "est_multiplier_x": 3.0, "evidence": "[MEASURED] 23 reads", "proof_at": "2026-12-13"}
        res = LI.ingest_scout(_payload([_bm(current=None, estimate_status="unmeasured", physics_ceiling=None)],
                                       ideas=[idea]), root=self.root, now=NOW)
        iid = res["items"][1]["assigned_id"]
        LV.promote_idea(idea_id=iid, measured_before=29.1, measured_after=12.0, receipt="PR #1", root=self.root)
        bm = next(b for b in LV.load_atlas(self.root)["benchmarks"] if b["id"] == "BM-WAVE-ONE")
        self.assertEqual(bm["current"], 12.0)
        self.assertEqual(LV.benchmark_metrics(bm)["band"], "unmeasured")  # ceiling is still unknown
        self.assertIsNone(LV.benchmark_problem(bm))


class WaveNormalizer(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        _seed(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def test_mechanical_rules(self):
        payload, report = LI.normalize_wave(_wave())
        self.assertEqual(payload["scout"], "claude-opus-5-5:fixture-slice")
        self.assertEqual(payload["summary"], "first finding; second finding")
        b = {x["id"]: x for x in payload["benchmarks"]}
        self.assertEqual(b["BM-WV-DOWN"]["direction"], "lower_is_better")
        self.assertEqual(b["BM-WV-UP"]["direction"], "higher_is_better")
        self.assertEqual(b["BM-WV-NODIR"]["direction"], "lower_is_better")  # target 5 below baseline 14.9
        self.assertEqual(b["BM-WV-NODIR"]["title"], "% of calls")
        i1, i2 = payload["ideas"]
        self.assertNotIn("estimate_status", i1)            # "estimated" restates a numeric forecast
        self.assertEqual(i1["est_multiplier_x"], 1.1)
        self.assertEqual(i1["stacks_on"], ["IDEA-001"])
        self.assertEqual(i1["prereqs"], ["siso-omarchy#159"])
        self.assertEqual(i1["proof_at"], "2026-12-13")      # wave date, never the future proof_date
        self.assertEqual(i2["estimate_status"], "unmeasured")
        self.assertEqual(i2["boundary_risk"], "low")
        g1, g2 = payload["graveyard"]
        self.assertEqual(g1["killed_reason"], "[MEASURED] map costs more than it saves")
        self.assertNotIn("resurrect_if", g2)                # missing stays missing; the ingest rejects it
        self.assertIn("direction_label_down", report["rules"]["benchmark:BM-WV-DOWN"])

    def test_unknown_direction_label_passes_through_and_fails(self):
        raw = {"slice": "x", "domain": "token-burn",
               "new_benchmarks": [{"id": "BM-XX", "unit": "%", "baseline": 1, "current": 1, "physics_ceiling": 0,
                                   "direction": "sideways", "evidence": "[MEASURED] x"}]}
        payload, _ = LI.normalize_wave(raw)
        res = LI.ingest_scout(payload, root=self.root, dry_run=True, now=NOW)
        self.assertIn("direction 'sideways'", res["items"][0]["reason"])

    def test_wave_ingest_end_to_end_with_local_ids(self):
        payload, _ = LI.normalize_wave(_wave())
        res = LI.ingest_scout(payload, root=self.root, now=NOW)
        out = {(i["kind"], i["title"][:20]): i for i in res["items"]}
        self.assertEqual(res["added"], 6, json.dumps(res["items"], indent=1))
        rej = [i for i in res["items"] if i["outcome"] != "accepted"]
        self.assertEqual(len(rej), 1)
        self.assertIn("killed_reason and resurrect_if", rej[0]["reason"])
        ideas = {i["title"]: i for i in LV.load_atlas(self.root)["ideas"]}
        first = ideas["gate poll-only requests at fat context"]
        second = ideas["symbol slices instead of whole reads"]
        self.assertEqual(first["scout_local_id"], "IDEA-WV-1")
        self.assertEqual(second["stacks_on"], [first["id"]])   # local id resolved to the atlas id
        self.assertEqual(first["prereqs"], ["siso-omarchy#159"])
        self.assertTrue(out[("benchmark", "BM-WV-DOWN")]["outcome"] == "accepted")
        # a later payload may cite the earlier scout-local id
        later = _payload([], ideas=[{"title": "second-pass lever on adoption share", "target_benchmark": "BM-WV-UP",
                                     "effort": "S", "est_multiplier_x": 2.0, "stacks_on": ["IDEA-WV-2"],
                                     "evidence": "[MEASURED] x", "proof_at": "2026-12-13"}], scout="other")
        later["benchmarks"] = []
        r2 = LI.ingest_scout(later, root=self.root, now=NOW)
        self.assertEqual(r2["added"], 1, r2["items"])
        md = LV.render_atlas(self.root)
        (self.root / "ATLAS.md").write_text(md)
        self.assertEqual(LV.validate_atlas(self.root)["errors"], [])
        # safe retry
        again = LI.ingest_scout(LI.normalize_wave(_wave())[0], root=self.root, now=NOW)
        self.assertEqual(again["added"], 0)

    def test_unresolvable_local_stack_is_rejected_not_dropped(self):
        payload = _payload(ideas=[{"title": "depends on a rejected wave idea", "target_benchmark": "BM-WAVE-ONE",
                                   "effort": "S", "est_multiplier_x": 2.0, "stacks_on": ["IDEA-MA-2"],
                                   "evidence": "[MEASURED] x", "proof_at": "2026-12-13"}])
        res = LI.ingest_scout(payload, root=self.root, dry_run=True, now=NOW)
        self.assertIn("stacks_on 'IDEA-MA-2'", res["items"][1]["reason"])


class CliFromElsewhere(unittest.TestCase):
    def test_clis_from_unrelated_cwd_without_pythonpath(self):
        with tempfile.TemporaryDirectory() as t:
            t = Path(t)
            root = t / "atlas"
            root.mkdir()
            _seed(root)
            (root / "ATLAS.md").write_text(LV.render_atlas(root))
            wave = t / "return.json"
            wave.write_text(json.dumps(_wave()))
            links = t / "bin"
            links.mkdir()
            os.symlink(CLI, links / "sli")
            os.symlink(LEV_CLI, links / "sl")
            cwd = t / "elsewhere"
            cwd.mkdir()
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "SISO_LEVERAGE_DIR")}

            def run(*a):
                return subprocess.run([str(a[0]), *a[1:]], capture_output=True, text=True, cwd=str(cwd), env=env,
                                      timeout=60)
            r = run(links / "sli", "normalize-wave", str(wave), "--report")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["payload"]["benchmarks"][0]["direction"], "lower_is_better")
            r = run(links / "sli", "ingest", str(wave), "--wave", "--root", str(root), "--dry-run", "--json")
            self.assertEqual(r.returncode, 1, r.stderr)  # one graveyard row lacks resurrect_if
            self.assertEqual(json.loads(r.stdout)["added"], 6)
            r = run(links / "sli", "ingest", str(wave), "--wave", "--root", str(root), "--json")
            self.assertEqual(json.loads(r.stdout)["added"], 6, r.stderr)
            r = run(links / "sl", "--dir", str(root), "check")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run(links / "sl", "--dir", str(root), "map")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("unmeasured", r.stdout)


if __name__ == "__main__":
    unittest.main()
