"""bin/tasks.py --check, Agent OS v1 INV-04: the record the lead-memory hook loads is under its RECORD_CAP, doing rows
sit above every other row, and no row says running for a thread T3 says has ended. Fixture files only, no live T3."""
import io, os, sys, unittest
from contextlib import redirect_stdout

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BIN)
import tasks  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixtures', 'tasks_check')
THREADS = os.path.join(FIX, 'threads.json')


class NoKids:
    """A T3 database that knows no thread (tasks.read_lead's own team reads find nothing)."""
    def execute(self, sql, args=()):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None


def lead(name):
    path = os.path.join(FIX, name)
    return {'name': 'Test lead', 'thread': 'mcp:launch:lead', 'memory': [path], 'record': path}


class RecordCheck(unittest.TestCase):
    def setUp(self):
        self.env = {k: os.environ.get(k) for k in ('TASKS_T3_THREADS', 'SISO_LEAD_MEMORY_HOOK')}
        os.environ['TASKS_T3_THREADS'] = THREADS
        os.environ.pop('SISO_LEAD_MEMORY_HOOK', None)

    def tearDown(self):
        for k, v in self.env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def problems(self, name):
        L = lead(name)
        return tasks.record_checks(L, L['record'], tasks.parse_record(L['record']))

    def test_a_good_record_passes(self):
        self.assertEqual(self.problems('good.md'), [])

    def test_over_the_hooks_cap_fails_with_one_line(self):
        got = self.problems('over-cap.md')
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0], r"^Test lead: the record's open rows are [\d,]+ characters, over lead-memory's "
                                 r"RECORD_CAP 6,000")

    def test_done_rows_and_the_memory_part_do_not_count_toward_the_cap(self):
        text = open(os.path.join(FIX, 'over-cap.md'), encoding='utf-8').read()
        loaded = tasks.loaded_rows(text, combined=True)
        self.assertNotIn('Finished', loaded)
        self.assertNotIn('keep the flow', loaded)
        self.assertIn('| 15 | Task 15', loaded)

    def test_the_cap_is_read_from_the_hook(self):
        os.environ['SISO_LEAD_MEMORY_HOOK'] = os.path.join(FIX, 'hook-small-cap.mjs')
        self.assertEqual(tasks.record_cap(), 200)
        self.assertRegex(' '.join(self.problems('ended.md')), r'over lead-memory\'s RECORD_CAP 200')
        os.environ['SISO_LEAD_MEMORY_HOOK'] = os.path.join(FIX, 'no-such-hook.mjs')
        self.assertEqual(tasks.record_cap(), 6000)

    def test_a_doing_row_below_a_row_that_is_not_doing_fails(self):
        got = self.problems('misordered.md')
        self.assertEqual(got, ['Test lead: doing rows 13, 1 sit below row 2, which is not doing; put open rows first'])

    def test_running_for_an_ended_thread_fails_and_a_live_one_does_not(self):
        got = self.problems('ended.md')
        self.assertEqual(got, ['Test lead: row 14 says running, but T3 says thread '
                               'mcp:launch:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb has completed'])

    def test_an_unknown_thread_is_not_a_failure(self):
        L = lead('ended.md')
        self.assertEqual(tasks.record_checks(L, L['record'], tasks.parse_record(L['record']), states={}), [])

    def test_empty_record_with_no_table_is_flagged(self):
        tmp = os.path.join(os.environ.get('TMPDIR', '/tmp'), f'tasks-empty-{os.getpid()}.md')
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write('# Lead handoff\n\nMoved tasks to another file.\n')
        try:
            L = {'name': 'Empty lead', 'thread': 'mcp:launch:lead', 'memory': [tmp], 'record': tmp}
            out = tasks.read_lead(NoKids(), L)
            self.assertTrue(any(fl.startswith('EMPTY RECORD') for fl in out['flags']), out['flags'])
        finally:
            os.unlink(tmp)

    def test_read_lead_flags_it_so_check_exits_1_and_prints_each_line(self):
        out = tasks.read_lead(NoKids(), lead('ended.md'))
        self.assertIn('1 RECORD CHECK', out['flags'])
        self.assertEqual(len(out['problems']), 1)
        good = tasks.read_lead(NoKids(), lead('good.md'))
        self.assertEqual((good['flags'], good['problems']), ([], []))

    def test_main_check_prints_one_plain_line_per_failure_and_exits_1(self):
        real_connect, real_root = tasks.pulse.connect, tasks.ROOT
        tmp = os.path.join(os.environ.get('TMPDIR', '/tmp'), f'tasks-check-{os.getpid()}')
        os.makedirs(os.path.join(tmp, 'factory'), exist_ok=True)
        import json
        json.dump({'leads': [lead('misordered.md') | {'name': 'Fixture lead'}]},
                  open(os.path.join(tmp, 'factory', 'fleet.json'), 'w'))
        tasks.pulse.connect, tasks.ROOT = (lambda: NoKids()), tmp
        try:
            buf = io.StringIO()
            with redirect_stdout(buf):
                code = tasks.main(['fixture', '--check'])
        finally:
            tasks.pulse.connect, tasks.ROOT = real_connect, real_root
            tasks.LEADS.clear()
        self.assertEqual(code, 1)
        self.assertIn('FAIL: Fixture lead: doing rows 13, 1 sit below row 2', buf.getvalue())
        self.assertIn('FAIL: 1 of 1 leads flagged', buf.getvalue())


if __name__ == '__main__':
    unittest.main()
