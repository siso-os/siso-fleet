#!/usr/bin/env python3
"""Focused tests for kit/score/score.py (prompt lock, batch resume, band, unknown group, plain page)."""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import score


def _rows(n: int, a: int, b: int, start_day: int = 1) -> list[dict]:
    out = []
    for i in range(n):
        bkt = "A" if i < a else ("B" if i < a + b else "none")
        grp = "asked_instead_of_acting" if bkt == "A" else ("stalled_slow_waiting" if bkt == "B" else None)
        day = f"2026-12-{(start_day + (i // 30)):02d}"
        summ = "Agent asked instead of acting" if bkt == "A" else ("Run stalled" if bkt == "B" else "")
        ts = f"{day}T00:{i % 60:02d}:{i // 60:02d}Z"
        row = {"ts": ts, "day": day, "bucket": bkt, "group": grp, "summary": summ}
        row["github_issue"] = "sisodias/siso#42" if i == 0 else ""
        out.append(row)
    return out


def _res(payload: list[dict]) -> types.SimpleNamespace:
    return types.SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")


class ScoreTests(unittest.TestCase):
    def test_prompt_hash_matches_recorded_calibration(self) -> None:
        self.assertEqual(score.prompt_sha256(), score.PROMPT_CALIBRATION["sha256"])
        sent = score.prompt_text()
        self.assertNotIn("{owner}", sent)
        if score.PRIVATE:  # what is sent is, to the byte, what the calibration was run on
            self.assertEqual(hashlib.sha256(sent.encode()).hexdigest(), score.PRIVATE["prompt_sha256"])
        self.assertGreaterEqual(score.PROMPT_CALIBRATION["self_agree_pct"], 90.0)
        self.assertGreaterEqual(score.PROMPT_CALIBRATION["shipped_path_agree_pct"], 93.0)

    def test_counting_plain_page_and_morning_line(self) -> None:
        rows = _rows(200, a=40, b=20)
        doc = score.summarize(rows)
        c = doc["last_250"]
        self.assertEqual((c["prompts"], c["corrections"], c["rate"]), (200, 60, 30.0))
        self.assertEqual((c["a_rate"], c["b_rate"]), (20.0, 10.0))
        page = score.render_html(doc)
        wants = ("30 in 100", "Agent got it wrong", "Our setup got in the way", "Time from merge to live")
        for want in (*wants, "sisodias/siso#42"):
            self.assertIn(want, page)
        for banned in ("Merge-to-live", "14d median", "unmeasured", "ACME", " pp", "n="):
            self.assertNotIn(banned, page)
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "labels.jsonl"
            lp.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
            line = score.morning_line(run=False, labels_path=lp)
        self.assertIn("30 of every 100 messages", line)
        self.assertIn("asked instead of just doing it", line)

    def test_band_thresholds(self) -> None:
        self.assertEqual(score.summarize(_rows(99, 20, 10))["verdict"], "not enough prompts")
        self.assertEqual(score.summarize(_rows(250, 50, 25, 1) + _rows(250, 48, 24, 10))["verdict"], "flat")
        self.assertEqual(score.summarize(_rows(250, 70, 30, 1) + _rows(250, 30, 15, 10))["verdict"], "better")
        self.assertEqual(score.summarize(_rows(250, 25, 15, 1) + _rows(250, 65, 35, 10))["verdict"], "worse")

    def test_batch_save_resume_and_unknown_group_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompts = root / "intent.jsonl"
            evs = [
                {"at": f"2026-12-22T01:{i // 60:02d}:{i % 60:02d}Z", "thread": "t1", "text": f"m {i}"}
                for i in range(42)
            ]
            prompts.write_text("\n".join(json.dumps(e) for e in evs) + "\n")
            labels, jout, hout = root / "labels.jsonl", root / "score.json", root / "index.html"
            b1 = [{"id": i, "bucket": "none", "group": None, "summary": ""} for i in range(1, 41)]
            b2_bad = [
                {"id": 1, "bucket": "A", "group": "invented", "summary": "x"},
                {"id": 2, "bucket": "none"},
            ]
            b2_ok = [
                {"id": 1, "bucket": "B", "group": "stalled_slow_waiting", "summary": "Stalled"},
                {"id": 2, "bucket": "none"},
            ]
            calls = [0]

            def fail_runner(*_a, **_kw):
                calls[0] += 1
                return _res(b1 if calls[0] == 1 else b2_bad)

            buf = io.StringIO()
            cli = ["--prompts", str(prompts), "--labels", str(labels), "--history-dir", str(root / "no")]
            cli += ["--json", str(jout), "--html", str(hout)]
            with redirect_stdout(buf):
                rc = score.main(cli, runner=fail_runner)
            self.assertEqual((rc, len(score.read_jsonl(labels))), (1, 40))
            self.assertIn("not counted today", buf.getvalue())
            self.assertFalse(jout.exists() or hout.exists())
            ok = score.label_new_prompts(prompts, labels, root / "no", lambda *_a, **_kw: _res(b2_ok))
            self.assertEqual((ok, len(score.read_jsonl(labels))), ((2, False), 42))

    def test_reads_both_machines_each_by_its_own_clock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            laptop = [{"at": "2026-12-22T09:00:00Z", "thread": "l", "text": t} for t in ("old", "/compact")]
            laptop.append({"at": "2026-12-22T10:00:00Z", "thread": "l", "text": "from the laptop"})
            (root / "intent.jsonl").write_text("\n".join(json.dumps(r) for r in laptop))
            (root / "index").mkdir()
            (root / "index/mini.jsonl").write_text(json.dumps({"thread": "mcp:launch:abc", "path": "chat"}))
            (root / "chat").mkdir()
            said = "## 08:0{}Z · {}\n\n<!-- prompt -->\n{}\n<!-- /prompt -->\n\n### 08:01Z · Agent · opus\n\nDone.\n\n"
            turns = ((1, score.CHAT_NAME, "two\nlines"), (2, "Message from another agent (Lead)", "not his"), (3, score.CHAT_NAME, "same words"),
                     (4, f"{score.CHAT_NAME} (sent twice)", "same words"))
            (root / "chat/2026-12-22.md").write_text("".join(said.format(*t) for t in turns))
            labels = [{"ts": "2026-12-22T09:00:00Z"}]
            got = score.read_new_prompts(root / "intent.jsonl", labels, root)
            self.assertEqual([r["text"] for r in got], ["two\nlines", "same words", "from the laptop"])
            labels += [{"ts": r["at"]} for r in got[:2]]  # stopped half way: the laptop's is still owed
            self.assertEqual([r["text"] for r in score.read_new_prompts(root / "intent.jsonl", labels, root)], ["from the laptop"])

    def test_github_issue_and_record_load(self) -> None:
        self.assertEqual(score.extract_github_issue("fix sisodias/siso#123"), "sisodias/siso#123")
        self.assertEqual(score.extract_github_issue("track cs-9912"), "")
        self.assertNotIn("cs-9912", score.clean_summary("broken cs-9912 hook"))
        self.assertNotIn("_data/scratch", str(score.DEFAULT_LABELS))
        with tempfile.TemporaryDirectory() as td:
            lp = Path(td) / "load.jsonl"
            self.assertGreaterEqual(score.record_load(lp)["cores"], 1)
            self.assertEqual(len(score.read_jsonl(lp)), 1)


if __name__ == "__main__":
    unittest.main()
