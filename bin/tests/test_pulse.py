"""Tests for bin/pulse.py. Run: python3 -m unittest discover -s bin/tests"""
import importlib.util, json, os, sqlite3, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

spec = importlib.util.spec_from_file_location('pulse', os.path.join(os.path.dirname(__file__), '..', 'pulse.py'))
pulse = importlib.util.module_from_spec(spec); spec.loader.exec_module(pulse)
iso = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).strftime('%Y-%m-%dT%H:%M:%SZ')


def db_with(items, run='completed', quiet=30):
    db = sqlite3.connect(':memory:')
    db.executescript('''create table orchestration_v2_projection_threads (thread_id text, title text, archived_at text,
        deleted_at text, payload_json text);
      create table orchestration_v2_projection_runs (thread_id text, ordinal int, status text);
      create table orchestration_v2_projection_turn_items (thread_id text, ordinal int, type text, status text,
        updated_at text, payload_json text);''')
    db.execute("insert into orchestration_v2_projection_threads values ('t1','Lane · x',null,null,'{}')")
    db.execute("insert into orchestration_v2_projection_runs values ('t1',1,?)", (run,))
    db.execute("insert into orchestration_v2_projection_turn_items values ('t1',0,'assistant_message','completed',?,?)",
               (iso(quiet), json.dumps({'updatedAt': iso(quiet)})))
    for i, (typ, payload) in enumerate(items, 1):
        db.execute("insert into orchestration_v2_projection_turn_items values ('t1',?,?,'running',?,?)",
                   (-i, typ, iso(quiet), json.dumps(payload)))
    return db


LANES = {'x': {'thread': 't1', 'next': 'build the timer', 'status': 'working', 'needs': []}}


class Pulse(unittest.TestCase):
    def test_tool_call_whose_input_is_a_dict(self):  # the row that crashed pulse at 00:25Z 2 Dec
        d = {'toolName': 'ToolSearch', 'input': {'query': 'select:x', 'max_results': 1}, 'startedAt': iso(3)}
        rows = pulse.threads(db_with([('dynamic_tool', d)]), LANES)
        self.assertEqual(rows[0]['waits'][0]['on'], 'ToolSearch')

    def test_label_never_holds_more_than_first_line_and_drops_cd(self):
        self.assertEqual(pulse.label({'input': 'cd /a && cd /b && git status\nsecret'}), 'git status')
        self.assertEqual(pulse.label({'input': {'command': 'ls -la'}}), 'ls -la')

    def test_stopped_when_idle_with_doable_next(self):
        self.assertTrue(pulse.threads(db_with([], quiet=30), LANES)[0]['stopped'])

    def test_not_stopped_while_a_run_goes_or_recently_active(self):
        self.assertFalse(pulse.threads(db_with([], run='running'), LANES)[0]['stopped'])
        self.assertFalse(pulse.threads(db_with([], quiet=5), LANES)[0]['stopped'])

    def test_not_stopped_when_only_needs_are_open_or_closed(self):
        for nxt, st in (('none: waits on Needs', 'x'), ('wait for acme-sites', 'x'), ('go', 'closed 2 Dec')):
            lanes = {'x': dict(LANES['x'], next=nxt, status=st)}
            self.assertFalse(pulse.threads(db_with([]), lanes)[0]['stopped'], nxt)


def with_helper(child_quiet, typ='subagent', started=80):
    """acme-release on 2 Dec: run over, quiet 80 min, a delegated builder still running in its own thread."""
    d = {'title': 'ACME #2066: release gate', 'startedAt': iso(started)}
    if typ == 'subagent':
        d['childThreadId'] = 'thread:delegated-task:c1'
    else:
        d = {'input': 'bash run-tests.sh', 'startedAt': iso(started)}
    db = db_with([(typ, d)], quiet=80)
    if child_quiet is not None:
        db.execute("insert into orchestration_v2_projection_turn_items values ('thread:delegated-task:c1',1,"
                   "'command_execution','completed',?,'{}')", (iso(child_quiet),))
    return db


class Helpers(unittest.TestCase):
    """Register row 49: a lane whose helper is still working is working, and never restarted."""

    def test_live_helper_is_working_not_stopped(self):
        r = pulse.threads(with_helper(child_quiet=1), LANES)[0]
        self.assertFalse(r['stopped'])
        self.assertEqual(r['live_helper'], 'subagent ACME #2066: release gate')

    def test_dead_helper_reads_stopped_and_is_named(self):
        r = pulse.threads(with_helper(child_quiet=60), LANES)[0]
        self.assertTrue(r['stopped'])
        self.assertEqual(r['quiet_helpers'], ['subagent ACME #2066: release gate'])

    def test_helper_thread_with_no_record_is_dead(self):
        self.assertTrue(pulse.threads(with_helper(child_quiet=None), LANES)[0]['stopped'])

    def test_awaited_command_live_for_two_hours_only(self):
        self.assertFalse(pulse.threads(with_helper(None, 'command_execution', started=30), LANES)[0]['stopped'])
        self.assertTrue(pulse.threads(with_helper(None, 'command_execution', started=180), LANES)[0]['stopped'])


MINI = '00000000-0000-0000-0000-000000000002'
HOST = 'mac-mini'
# A public copy has no factory/ to read. Where the folder is there, a missing file still fails.
PRIVATE = unittest.skipUnless(os.path.isdir(os.path.join(pulse.ROOT, 'factory')), 'no factory/ in a public copy')
# With the overlay switched off, pulse has made-up environment ids and the lanes in factory/ still have ours.
OURS = unittest.skipIf(os.environ.get('SISO_OVERLAY', 'on').strip().lower() in pulse.fleet_overlay.OFF, 'the overlay is off')


class OnTheMini(unittest.TestCase):
    """A lane whose Owner link names the Mini's T3 environment is read there; an unreachable Mini is never stopped."""
    lanes = {'x': dict(LANES['x'], env=MINI)}

    def setUp(self):   # which host serves that environment is private, so the test brings its own
        patch = mock.patch.dict(pulse.REMOTE, {MINI: HOST}); patch.start(); self.addCleanup(patch.stop)

    def home(self):   # the laptop's database: the lane's thread is not here
        db = db_with([]); db.execute("delete from orchestration_v2_projection_threads"); return db

    def test_read_on_the_mini(self):
        seen = []
        rows = pulse.threads(self.home(), self.lanes, open_env=lambda env: seen.append(env) or db_with([], quiet=30))
        self.assertEqual(seen, [MINI])
        self.assertEqual((rows[0]['where'], rows[0]['stopped']), (HOST, True))

    def test_unreachable_is_never_stopped(self):
        def down(env):
            raise pulse.Unreachable(f'{HOST}: no answer in 20 s')
        rows = pulse.threads(self.home(), self.lanes, open_env=down)
        self.assertEqual((rows[0]['run'], rows[0]['stopped']), ('unreachable', False))

    def test_sql_literals(self):
        self.assertEqual([pulse.Remote.literal(v) for v in (3, None, "it's")], ['3', 'NULL', "'it''s'"])

    @PRIVATE
    @OURS
    def test_owner_link_gives_env(self):
        self.assertEqual(pulse.lane_files()['factory-board']['env'], pulse.LAPTOP_ENV)


if __name__ == '__main__':
    unittest.main()


class Owners(unittest.TestCase):
    """2 Dec: pulse listed five dead threads and a job as owners because their titles held a word like "owner"."""

    def test_owners_come_from_the_roster_by_id_not_from_a_title_word(self):
        db = db_with([])
        for tid, title in (('own1', 'ACME OWNER'), ('dead', 'ACME Uptime · owner'), ('job', 'Client desk: asks reach an owner')):
            db.execute("insert into orchestration_v2_projection_threads values (?,?,null,null,'{}')", (tid, title))
        names = [r['name'] for r in pulse.threads(db, LANES, owners={'own1': 'ACME OWNER'})]
        self.assertEqual(sorted(names), ['ACME OWNER', 'lane x'])

    def test_roster_owners_are_the_laptops(self):
        with tempfile.NamedTemporaryFile('w', suffix='.json') as roster:
            json.dump({'machines': [{'name': 'laptop', 'env': pulse.LAPTOP_ENV}, {'name': 'mini', 'env': 'another'}],
                       'owners': [{'thread': 'own1', 'title': 'ACME · owner', 'machine': 'laptop'},
                                  {'thread': 'own2', 'title': 'Shop · owner', 'machine': 'mini'}]}, roster)
            roster.flush()
            with mock.patch.object(pulse, 'ROSTER', roster.name):
                self.assertEqual(pulse.roster_owners(), {'own1': 'ACME · owner'})

    @PRIVATE
    @OURS
    def test_fleet_roster_has_laptop_owners(self):
        self.assertTrue(pulse.roster_owners(), "factory/fleet.json names nobody who owns a house on the laptop")
