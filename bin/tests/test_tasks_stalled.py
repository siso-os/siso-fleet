"""bin/tasks.py's STALLED flag (DECISIONS 129) on a fixed clock and a stub database: no T3 needed."""
import os, sys, unittest
from datetime import datetime, timezone

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BIN)
import tasks  # noqa: E402

NOW = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)


class NoKids:
    """A database where no thread has a delegated child."""
    def execute(self, sql, args=()):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


def idle(quiet, run='completed'):
    return {'id': 'mcp:launch:x', 'title': 'SISO · T3 · Loom', 'run': run, 'quiet': quiet, 'last': ''}


class Stalled(unittest.TestCase):
    def setUp(self):
        self.real = tasks.now
        tasks.now = lambda: NOW

    def tearDown(self):
        tasks.now = self.real

    def flag(self, status, live):
        return tasks.stalled(NoKids(), status, live)

    def test_next_at(self):
        self.assertEqual(tasks.next_at('doing: next 17:16Z'), datetime(2026, 12, 4, 17, 16, tzinfo=timezone.utc))
        self.assertEqual(tasks.next_at('doing; next review 11 Dec 10:00Z'),
                         datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc))
        self.assertEqual(tasks.next_at('doing: next build Fri 11 December'),
                         datetime(2026, 12, 11, 23, 59, tzinfo=timezone.utc))
        self.assertEqual(tasks.next_at('doing: next run 2 Jan 06:00Z'), datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc))
        self.assertIsNone(tasks.next_at('doing: live since 05:38:58Z'))      # a past time with no "next"
        self.assertIsNone(tasks.next_at('doing: next build puts the lead on its card'))
        self.assertIsNone(tasks.next_at('doing: next 31 Feb'))
        # every 'next' counts, the latest time wins (row 8 on 4 Dec: the first 'next' had no time)
        self.assertEqual(tasks.next_at("doing: fix at the box's next restart; next row 3 14:00Z, rows 7-8 16:00Z"),
                         datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc))
        self.assertEqual(tasks.next_at('waiting; next re-check 8 Dec'), datetime(2026, 12, 8, 23, 59, tzinfo=timezone.utc))

    def test_idle_doing_row_with_no_next_time_is_stalled(self):
        self.assertTrue(self.flag('doing: build live', [idle(180)]).startswith('STALLED: idle 3 h, no next time'))

    def test_a_next_time_still_to_come_clears_it(self):
        self.assertEqual(self.flag('doing: next build 13:00Z', [idle(180)]), '')
        self.assertEqual(self.flag('doing: next build 09:45Z', [idle(180)]), '')   # inside the 30 min grace

    def test_a_passed_next_time_is_stalled(self):
        self.assertIn('its next 04 Dec 09:00Z has passed', self.flag('doing: next build 09:00Z', [idle(180)]))

    def test_overdue_next_time_stalls_even_without_live_thread(self):
        # Who is "me" (no resolved thread) but its explicit next deadline passed over 30 min ago.
        self.assertIn('no live thread, its next 04 Dec 09:00Z has passed',
                      self.flag('doing: next re-check 09:00Z', []))
        self.assertEqual(self.flag('doing: next re-check 13:00Z', []), '')
        self.assertEqual(self.flag('doing: next re-check 09:45Z', []), '')  # inside 30 min grace
        self.assertEqual(self.flag('waiting: next re-check 09:00Z', []), '')

    def test_archived_owner_thread_is_stalled(self):
        archived = [{'id': 'mcp:launch:dead', 'title': 'Old worker', 'archived': True, 'run': 'completed',
                     'quiet': 600, 'last': ''}]
        self.assertIn('owner thread archived (Old worker)',
                      tasks.stalled(NoKids(), 'doing: running', [], archived))
        # A live co-owner clears the archived stall.
        self.assertEqual(tasks.stalled(NoKids(), 'doing: running', [idle(10)], archived), '')

    def test_not_stalled(self):
        self.assertEqual(self.flag('doing', [idle(119)]), '')                  # quiet under 2 h
        self.assertEqual(self.flag('doing', [idle(300, run='running')]), '')  # mid-turn
        self.assertEqual(self.flag('doing', [idle(300), idle(10)]), '')       # one of its threads is active
        self.assertEqual(self.flag('doing', []), '')                          # Who is "me" or the owner: no thread
        for status in ('done', 'waiting on Owner', 'parked', 'todo'):
            self.assertEqual(self.flag(status, [idle(300)]), '')

    def test_year_boundary_picks_nearest_date_so_jan_sees_dec_overdue(self):
        orig = tasks.now
        tasks.now = lambda: datetime(2027, 1, 10, 12, 0, tzinfo=timezone.utc)
        try:
            self.assertEqual(tasks.at('20', 'Dec', '09', '00').year, 2026)
            self.assertIn('STALLED', self.flag('doing: next 20 Dec 09:00Z', []))
        finally:
            tasks.now = orig

    def test_this_machine_and_lead_machine_host_scoping(self):
        fleet = {
            'machines': [{'name': 'laptop', 'ssh': None}, {'name': 'mini', 'ssh': 'acme-mac-mini'}],
            'owners': [{'house': 'ACME', 'thread': 't-acme', 'machine': 'laptop'}],
        }
        self.assertEqual(tasks.this_machine(fleet, env={'SISO_MACHINE': 'mini'}), 'mini')
        self.assertEqual(tasks.this_machine(fleet, env={}, hostname='Acme-Mac-mini.local'), 'mini')
        self.assertIsNone(tasks.this_machine(fleet, env={}, hostname='unknown-box'))
        self.assertEqual(tasks.lead_machine({'thread': 't-acme'}, fleet), 'laptop')
        self.assertEqual(tasks.lead_machine({'thread': 't-x', 'machine': 'mini'}, fleet), 'mini')

    def test_linked_tables_finds_same_workspace_table_and_blocks_escape(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ws = os.path.join(td, 'ACME_Workspace')
            os.makedirs(os.path.join(ws, 'sub'))
            rec = os.path.join(ws, 'lead.md')
            tbl = os.path.join(ws, 'sub', 'TASKS.md')
            outside = os.path.join(td, 'outside.md')
            open(tbl, 'w').write('| Task | Who | Status |\n|---|---|---|\n| Ship | me | doing |\n')
            open(outside, 'w').write('| Task | Who | Status |\n|---|---|---|\n| Leak | me | doing |\n')
            open(rec, 'w').write('See [tasks](sub/TASKS.md) and [bad](../outside.md)\n')
            found = tasks.linked_tables(rec)
            self.assertEqual(found, [os.path.realpath(tbl)])


if __name__ == '__main__':
    unittest.main()
