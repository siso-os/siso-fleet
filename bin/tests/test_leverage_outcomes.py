import datetime as dt
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from tools.control_plane import leverage as LV  # noqa: E402

CELL = {"value": 0, "evidence": "repo:path"}


def _row(product, month, **cells):
    return {"product": product, "month": month, **{f: cells.get(f, CELL) for f in LV.OUTCOME_FIELDS}}


class OutcomeRecordTest(unittest.TestCase):
    def _run(self, rows, month="2026-11"):
        with tempfile.TemporaryDirectory(prefix="siso-outcomes-test-") as td:
            Path(td, "outcomes.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
            return subprocess.run([sys.executable, str(REPO / "bin" / "siso-leverage"), "--dir", td, "outcomes",
                                   "--month", month], capture_output=True, text=True)

    def test_complete_month_exits_zero(self):
        r = self._run([_row("A", "2026-11"), _row("B", "2026-11")])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("2/2 products complete", r.stdout)

    def test_planted_stale_month_exits_nonzero(self):
        r = self._run([_row("A", "2026-11"), _row("B", "2026-10")])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("1/2 products complete", r.stdout)
        self.assertIn("MISSING B cash_in: no row for 2026-11", r.stdout)

    def test_unknown_cell_counts_as_incomplete(self):
        unknown = {"value": 5, "evidence": "unknown: needs the owner"}
        r = self._run([_row("A", "2026-11", cash_in=unknown), _row("B", "2026-11", users_reached={"value": None})])
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("0/2 products complete", r.stdout)
        self.assertIn("MISSING A cash_in: unknown: needs the owner", r.stdout)

    def test_latest_is_last_full_month(self):
        self.assertEqual(LV.last_full_month(dt.date(2026, 12, 17)), "2026-11")
        self.assertEqual(LV.last_full_month(dt.date(2027, 1, 1)), "2026-12")

    @unittest.skipUnless((REPO / "factory").is_dir(), "no leverage/ in a public copy")
    def test_outcome_benchmark_ranks_first(self):
        top = LV.next_actions(limit=1, root=REPO / "leverage")["untapped_benchmarks"][0]
        self.assertEqual((top["id"], top["domain"]), ("BM-OUTCOME-RECORD", "outcomes"))


if __name__ == "__main__":
    unittest.main()
