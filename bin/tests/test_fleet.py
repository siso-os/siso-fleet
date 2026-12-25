"""Tests for bin/fleet.py. Run: python3 -m unittest discover -s bin/tests -p 'test_fleet.py'. No network: each
machine's database is a fixture file in a temp dir and the service list is injected."""
import importlib.util, json, os, sqlite3, subprocess, sys, tempfile, unittest
from unittest import mock
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, '..'))
spec = importlib.util.spec_from_file_location('fleet', os.path.join(HERE, '..', 'fleet.py'))
fleet = importlib.util.module_from_spec(spec); spec.loader.exec_module(fleet)
iso = lambda m: (datetime.now(timezone.utc) - timedelta(minutes=m)).strftime('%Y-%m-%dT%H:%M:%SZ')
H = 60

SCHEMA = '''create table orchestration_v2_projection_threads (thread_id text primary key, project_id text, title text,
    provider_instance_id text, created_at text, updated_at text, archived_at text, deleted_at text, payload_json text);
  create table orchestration_v2_projection_runs (thread_id text, ordinal int, status text);
  create table orchestration_v2_projection_turn_items (thread_id text, ordinal int, updated_at text);
  create table orchestration_v2_projection_thread_item_counts (thread_id text primary key, item_count int);
  create table projection_projects (project_id text primary key, title text);
  insert into projection_projects values ('p1', 'SISO');'''


def make_db(path, threads):
    """threads: (id, title, quiet_min, age_min, run, extra payload). The file is opened read-only, as on a machine."""
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    for tid, title, quiet, age, run, extra in threads:
        payload = {'modelSelection': {'model': 'claude-opus-5-5'}, **extra}
        db.execute('insert into orchestration_v2_projection_threads values (?,?,?,?,?,?,null,null,?)',
                   (tid, 'p1', title, 'claudeOne', iso(age), iso(quiet), json.dumps(payload)))
        db.execute('insert into orchestration_v2_projection_runs values (?,1,?)', (tid, run))
        db.execute('insert into orchestration_v2_projection_turn_items values (?,1,?)', (tid, iso(quiet)))
        db.execute('insert into orchestration_v2_projection_thread_item_counts values (?,10)', (tid,))
    db.commit(); db.close()


ROSTER = {'machines': [{'name': 'laptop', 'ssh': None, 'sleeps': True},
                       {'name': 'mini', 'ssh': 'mac-mini', 'sleeps': False}],
          'owners': [{'house': 'SISO', 'thread': 'az', 'title': 'Agent Zero (sam)', 'machine': 'laptop'},
                     {'house': 'ACME', 'thread': 'acme', 'title': 'ACME OWNER', 'machine': 'mini'}],
          'desks': [], 'agent_services': [{'machine': 'mini', 'label': 'com.siso.track', 'why': 'kept'}]}
OWNER = ('az', 'Agent Zero (sam)', 2, 30 * 24 * H, 'running', {'pinnedAt': iso(10 * 24 * H)})
ACME = ('acme', 'ACME OWNER', 5, 30 * 24 * H, 'completed', {})
PARENT = {'lineage': {'parentThreadId': 'az', 'relationshipToParent': 'subagent'}}


class Fleet(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.dir.cleanup()

    def run_fleet(self, laptop, mini, mini_services=(), mini_down=False):
        paths = {}
        for name, threads in (('laptop', laptop), ('mini', mini)):
            paths[name] = os.path.join(self.dir.name, name + '.sqlite')
            make_db(paths[name], threads)

        def open_db(m):
            if m['name'] == 'mini' and mini_down:
                raise fleet.Unreachable('mac-mini: ssh: connect to host mini port 22: Operation timed out')
            return sqlite3.connect(f"file:{paths[m['name']]}?mode=ro", uri=True)

        d = fleet.fleet(ROSTER, open_db=open_db,
                        list_services=lambda m: [dict(s) for s in mini_services] if m['name'] == 'mini' else [])
        return d, {f['kind']: f for f in d['flags']}

    def test_clean_fleet_passes(self):
        d, flags = self.run_fleet([OWNER], [ACME], [{'label': 'com.siso.track', 'program': 'python3 track.py',
                                                     'loaded': True}])
        self.assertEqual(d['flags'], [])
        self.assertEqual(fleet.verdict(d), (0, 'PASS'))
        self.assertEqual((d['owners_found'], d['owners_awake']), (2, 1))

    def test_duplicate_owner_is_a_standing_thread_with_an_owner_title(self):
        dup = ('az2', 'Agent Zero (Mini, Opus)', 30, 5 * 24 * H, 'completed', {})
        d, flags = self.run_fleet([OWNER], [ACME, dup])
        self.assertEqual(flags['DUPLICATE']['name'], 'az2')
        self.assertNotIn('STANDING', flags)
        self.assertEqual(fleet.verdict(d), (1, 'FAIL: 1 flags'))

    def test_fresh_job_with_owner_in_its_title_is_just_a_job(self):
        job = ('cd', 'Client desk: asks reach an owner on any machine', 3, 5 * H, 'running', {})
        d, flags = self.run_fleet([OWNER, job], [ACME])
        self.assertEqual(d['flags'], [])
        self.assertEqual([t['kind'] for t in d['machines'][0]['threads'] if t['id'] == 'cd'], ['JOB'])

    def test_stale_job(self):
        old = ('old', 'SISO · Example Shop (client)', 3 * 24 * H, 9 * 24 * H, 'completed', {})
        d, flags = self.run_fleet([OWNER, old], [ACME])
        self.assertEqual(set(flags), {'STALE'})
        self.assertEqual(flags['STALE']['name'], 'old')

    def test_standing_when_old_and_active(self):
        old = ('st', 'Lane · x', 3, 5 * 24 * H, 'completed', {})
        d, flags = self.run_fleet([OWNER, old], [ACME])
        self.assertEqual(flags['STANDING']['name'], 'st')

    def test_pinned_thread_is_a_team_member_never_flagged(self):
        pinned = ('pin', 'ACME · Queue reliability · Rhea', 3 * 24 * H, 5 * 24 * H, 'completed',
                  {'pinnedAt': iso(60)})
        d, flags = self.run_fleet([OWNER, pinned], [ACME])
        self.assertEqual(d['flags'], [])
        self.assertEqual(d['jobs'], 0)
        self.assertEqual([t['kind'] for t in d['machines'][0]['threads'] if t['id'] == 'pin'], ['MEMBER'])

    def test_roster_owner_missing(self):
        settled = ACME[:5] + ({'settledOverride': 'settled', 'settledAt': iso(10)},)
        d, flags = self.run_fleet([OWNER], [settled])
        self.assertEqual(flags['MISSING']['name'], 'acme')
        self.assertEqual(d['owners_found'], 1)

    def test_unlisted_service(self):
        svcs = [{'label': 'com.siso.track', 'program': 'python3 track.py', 'loaded': True},
                {'label': 'com.siso.herdr-jarvis', 'program': 'herdr', 'loaded': True}]
        d, flags = self.run_fleet([OWNER], [ACME], svcs)
        self.assertEqual(set(flags), {'UNLISTED'})
        self.assertEqual(flags['UNLISTED']['name'], 'com.siso.herdr-jarvis')

    def test_unreachable_machine_is_blocked_never_empty(self):
        d, flags = self.run_fleet([OWNER], [ACME], mini_down=True)
        mini = d['machines'][1]
        self.assertFalse(mini['reachable'])
        self.assertEqual(mini['error'], 'ssh: connect to host mini port 22: Operation timed out')
        self.assertEqual(d['flags'], [])   # its roster owner is not reported MISSING: nobody could look
        self.assertEqual(fleet.verdict(d), (2, 'BLOCKED: could not read mini'))
        self.assertIn('mini: unreachable (ssh: connect to host mini port 22: Operation timed out)', fleet.render(d))

    def test_fail_wins_over_blocked(self):
        old = ('old', 'x', 3 * 24 * H, 9 * 24 * H, 'completed', {})
        d, _ = self.run_fleet([OWNER, old], [ACME], mini_down=True)
        self.assertEqual(fleet.verdict(d)[0], 1)

    def test_helper_threads_counted_not_listed(self):
        helpers = [(f'h{i}', f'helper {i}', 1, 10, 'running', PARENT) for i in range(4)]
        d, flags = self.run_fleet([OWNER] + helpers, [ACME])
        laptop = d['machines'][0]
        self.assertEqual(laptop['helpers'], 4)
        self.assertEqual([t['id'] for t in laptop['threads']], ['az'])
        self.assertIn('laptop: 1 threads, 4 helper threads', fleet.render(d))

    def houses(self, project_house=None):
        saved = dict(ROSTER)
        ROSTER['machines'] = [dict(ROSTER['machines'][0], house='SISO'), dict(ROSTER['machines'][1], house='ACME')]
        ROSTER['project_house'] = project_house or {}
        self.addCleanup(lambda: (ROSTER.clear(), ROSTER.update(saved)))

    def test_over_is_per_house(self):
        self.houses()
        jobs = [(f'j{i}', f'job {i}', 2, 60, 'running', {}) for i in range(4)]
        d, flags = self.run_fleet([OWNER] + jobs, [ACME])
        self.assertEqual([(f['kind'], f['name']) for f in d['flags']], [('OVER', 'SISO')])
        self.assertEqual(flags['OVER']['text'], 'SISO: 4 jobs open, at most 3 per house (ARCHITECTURE section 9)')
        self.assertEqual(d['jobs'], 4)

    def test_two_and_two_across_houses_is_fine(self):
        self.houses()
        jobs = [(f'j{i}', f'job {i}', 2, 60, 'running', {}) for i in range(4)]
        d, flags = self.run_fleet([OWNER] + jobs[:2], [ACME] + jobs[2:])
        self.assertEqual(d['flags'], [])
        self.assertEqual({t['house'] for m in d['machines'] for t in m['threads'] if t['kind'] == 'JOB'},
                         {'SISO', 'ACME'})

    def test_project_house_wins_over_machine_default(self):
        self.houses({'SISO': 'Ørn B'})   # the fixture's project is titled SISO
        d, _ = self.run_fleet([OWNER, ('j', 'job', 2, 60, 'running', {})], [ACME])
        self.assertEqual([t['house'] for t in d['machines'][0]['threads'] if t['id'] == 'j'], ['Ørn B'])

    def test_lines_fit_140(self):
        long = ('l', 'x' * 300, 2, 60, 'running', {})
        d, _ = self.run_fleet([OWNER, long], [ACME])
        self.assertTrue(all(len(l) <= 140 for l in fleet.render(d)[1:-1] if not l.startswith('  ' + 'SVC')))

    def test_agent_rule(self):
        self.assertTrue(fleet.runs_agent(['/bin/bash', '-c', 'exec claude -p "judge"']))
        self.assertTrue(fleet.runs_agent(['python3', '-I', '/x/track.py', '--watch', '--claude-only']))
        self.assertTrue(fleet.runs_agent(['/opt/homebrew/bin/herdr', '--session', 'jarvis']))
        self.assertFalse(fleet.runs_agent(['/usr/local/bin/codex-cliproxyapi', '--port', '1']))
        self.assertEqual(fleet.program(['/usr/bin/python3', '-I', '/a/b/track.py', '--watch']), 'python3 track.py')


if __name__ == '__main__':
    unittest.main()


class Timers(Fleet):
    def test_timer_is_not_a_job_and_never_stale(self):
        roster = json.loads(json.dumps(ROSTER))
        roster['timers'] = [{'thread': 'tm', 'title': 'Renew the link', 'machine': 'laptop', 'why': 'schedule'}]
        old = ('tm', 'Renew the link', 3 * 24 * H, 20 * 24 * H, 'completed', {})
        saved = dict(ROSTER); ROSTER.update(roster)
        try:
            d, flags = self.run_fleet([OWNER, old], [ACME])
        finally:
            ROSTER.clear(); ROSTER.update(saved)
        self.assertEqual(d['flags'], [])
        self.assertEqual(d['jobs'], 0)
        self.assertEqual([t['kind'] for t in d['machines'][0]['threads'] if t['id'] == 'tm'], ['TIMER'])


class Via(unittest.TestCase):
    """Sam's Mini is read through its house's own tool (`<via> <command>`), never a login in ~/.ssh/config."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.dir.name, 'sam.sqlite')
        make_db(self.db, [('e1', 'a job', 5, 60, 'running', {})])
        self.tool = os.path.join(self.dir.name, 'house-tool.sh')
        open(self.tool, 'w').write(f'#!/bin/sh\n# stands in for mini.sh: runs the command against the fixture\n'
                                   f'exec sqlite3 -readonly -json {self.db}\n')
        os.chmod(self.tool, 0o755)

    def tearDown(self):
        self.dir.cleanup()

    def test_machine_read_through_its_tool(self):
        m = fleet.read_machine({'name': 'sam-mini', 'ssh': None, 'via': self.tool}, {}, list_services=lambda m: [])
        self.assertTrue(m['reachable'], m['error'])
        self.assertEqual([t['id'] for t in m['threads']], ['e1'])

    def test_tool_this_seat_cannot_run_is_unreachable_and_blocked(self):
        machine = {'name': 'sam-mini', 'ssh': None, 'via': os.path.join(self.dir.name, 'missing.sh')}
        m = fleet.read_machine(machine, {}, list_services=lambda m: [])
        self.assertFalse(m['reachable'])
        self.assertIn('No such file', m['error'])
        d = fleet.fleet({'machines': [machine]})
        self.assertEqual(fleet.verdict(d), (2, 'BLOCKED: could not read sam-mini'))


class Daily(unittest.TestCase):
    """The morning page's fleet block: header, at most 5 flags, "could not look" for an unread machine, no titles."""

    def test_block(self):
        spec = importlib.util.spec_from_file_location('daily', os.path.join(HERE, '..', 'daily.py'))
        daily = importlib.util.module_from_spec(spec); spec.loader.exec_module(daily)
        flags = [{'kind': 'STALE', 'machine': 'sam-mini', 'name': f'thread-{i:04}', 'text': 'Client words',
                  'why': 'idle 3 d'} for i in range(7)]
        d = {'owners_found': 1, 'owners_in_roster': 1, 'owners_awake': 0, 'jobs': 7, 'flags': flags, 'unread': ['mini'],
             'machines': [{'name': 'mini', 'reachable': False, 'error': 'Permission denied', 'threads': [],
                           'helpers': 0, 'services': []}]}
        md = '\n'.join(daily.fleet_block(get=lambda: d))
        self.assertIn('0 of 1 machines read', md)
        self.assertIn('**mini:** could not look (Permission denied)', md)
        self.assertEqual(md.count('- STALE sam-mini'), 5)
        self.assertIn('and 2 more', md)
        self.assertNotIn('Client words', md)


class Chats(Fleet):
    """A thread a person started (T3's createdBy "user") is a CHAT: listed, never flagged, not a job. On a client's
    machine its title, which is the client's own first sentence, is never printed."""
    CHAT = ('c1', 'Please tidy up the rota sheet', 3 * 24 * H, 9 * 24 * H, 'completed', {'createdBy': 'user'})

    def client_mini(self):
        saved = dict(ROSTER)
        ROSTER['machines'] = [ROSTER['machines'][0], dict(ROSTER['machines'][1], client=True)]
        self.addCleanup(lambda: (ROSTER.clear(), ROSTER.update(saved)))

    def test_person_started_thread_is_a_chat_not_a_flag_or_job(self):
        d, flags = self.run_fleet([OWNER, self.CHAT], [ACME])
        self.assertEqual(d['flags'], [])
        self.assertEqual((d['jobs'], d['chats']), (0, 1))
        self.assertEqual([t['kind'] for t in d['machines'][0]['threads'] if t['id'] == 'c1'], ['CHAT'])
        self.assertIn('Please tidy up', '\n'.join(fleet.render(d)))   # not a client machine: the title shows

    def test_client_machine_chat_has_no_title_anywhere(self):
        self.client_mini()
        d, _ = self.run_fleet([OWNER], [ACME, self.CHAT])
        out = '\n'.join(fleet.render(d))
        self.assertNotIn('Please tidy up', out)
        self.assertNotIn('Please tidy up', json.dumps(d, ensure_ascii=False))
        self.assertRegex(out, r"CHAT +SISO +\(a person's own thread\) +idle +3 d")
        self.assertIn('1 chats', out.splitlines()[0])

    def test_agent_started_thread_of_the_same_age_is_still_stale(self):
        agent = self.CHAT[:5] + ({'createdBy': 'agent'},)
        d, flags = self.run_fleet([OWNER, agent], [ACME])
        self.assertEqual(set(flags), {'STALE'})
        self.assertEqual(d['chats'], 0)


class Leads(Fleet):
    """A thread in the roster's `leads` that is not an owner is a LEAD (DECISIONS 94): standing, so never a job and
    never flagged, even idle for days with "owner" in its title; a lead whose thread is gone is MISSING."""
    def with_leads(self, leads):
        saved = dict(ROSTER)
        ROSTER['leads'] = leads
        self.addCleanup(lambda: (ROSTER.clear(), ROSTER.update(saved)))

    def test_lead_is_not_a_job_and_never_flagged(self):
        self.with_leads([{'name': 'Agent Zero', 'house': 'SISO', 'thread': 'az'},
                         {'name': 'SISO · Agent system owner', 'house': 'SISO', 'thread': 'ld'}])
        lead = ('ld', 'SISO · Agent system owner', 3 * 24 * H, 20 * 24 * H, 'completed', {'pinnedAt': iso(H)})
        d, flags = self.run_fleet([OWNER, lead], [ACME])
        self.assertEqual(d['flags'], [])
        self.assertEqual(d['jobs'], 0)
        self.assertEqual({t['id']: t['kind'] for t in d['machines'][0]['threads']}, {'az': 'OWNER', 'ld': 'LEAD'})
        self.assertRegex('\n'.join(fleet.render(d)), r'LEAD +SISO +SISO · Agent system owner')

    def test_lead_without_its_thread_is_missing(self):
        self.with_leads([{'name': 'Tokens', 'house': 'SISO', 'thread': 'gone'}])
        d, flags = self.run_fleet([OWNER], [ACME])
        self.assertEqual(set(flags), {'MISSING'})
        self.assertIn('Tokens is not an unsettled thread here', flags['MISSING']['text'])


LANE = {'branch': 'lane/fleet-a'}
TRACK = [{'label': 'com.siso.track', 'program': 'python3 track.py', 'loaded': True}]


def lease(lid, owner, repo, paths, branch='', machine='laptop'):
    """A lease as `siso-lease-plane --json list` prints it, with a goal the board must never keep."""
    return {'id': lid, 'owner': owner, 'machine': machine, 'repo': repo, 'paths': paths, 'branch': branch, 'pr': None,
            'kind': 'lease', 'expires_at_iso': '2026-12-18T12:00:00Z', 'goal': 'private goal text'}


class Board(unittest.TestCase):
    """18 Dec (fleet lead F1, F6): one board for every lane on every machine, with its branch, its size against the
    relay line and its claimed paths, plus warnings (OVERLAP, FAILED, SILENT, STALLED, RELAY) that never fail --check
    yet. Before it, a second writer on the same paths or a dead lane showed only when someone read every thread."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def run_board(self, laptop, mini, leases=None, items=None, runs=None, roster=None, list_leases=None, **kw):
        paths, self.boards = {}, getattr(self, 'boards', 0) + 1
        for name, threads in (('laptop', laptop), ('mini', mini)):
            paths[name] = os.path.join(self.dir.name, f'{name}-{self.boards}.sqlite')
            make_db(paths[name], threads)
            db = sqlite3.connect(paths[name])
            for tid, n in (items or {}).items():
                db.execute('update orchestration_v2_projection_thread_item_counts set item_count = ? where thread_id = ?',
                           (n, tid))
            for tid, n in (runs or {}).items():   # earlier runs sit below the fixture's last run (ordinal 1)
                db.executemany("insert into orchestration_v2_projection_runs values (?, ?, 'completed')",
                               [(tid, -k) for k in range(n - 1)])
            db.commit(); db.close()
        stores = {k: [dict(l) for l in v] for k, v in (leases or {}).items()}
        return fleet.fleet(roster or ROSTER, open_db=lambda m: sqlite3.connect(f"file:{paths[m['name']]}?mode=ro", uri=True),
                           list_services=lambda m: [dict(s) for s in TRACK] if m['name'] == 'mini' else [],
                           list_leases=list_leases or (lambda m: stores.get(m['name'], [])), **kw)

    def warns(self, d, kind):
        return [w for w in d['warnings'] if w['kind'] == kind]

    def test_lane_shows_its_branch_size_and_claimed_paths(self):
        job = ('j', 'fleet board', 3, 60, 'running', LANE)
        d = self.run_board([OWNER, job], [ACME], leases={'laptop': [
            lease('ls-1', 'lead', 'acme/siso-omarchy', ['bin/fleet.py'], 'lane/fleet-a')]})
        lane = next(t for t in d['machines'][0]['threads'] if t['id'] == 'j')
        self.assertEqual([c['id'] for c in lane['claims']], ['ls-1'])
        out = fleet.render(d)
        at = next(i for i, l in enumerate(out) if 'fleet board' in l)
        self.assertEqual(out[at + 1], '        ↳ lane/fleet-a · 10 items/1 runs · claims siso-omarchy bin/fleet.py')
        self.assertEqual(d['lanes'], 3)
        self.assertNotIn('private goal text', json.dumps(d) + '\n'.join(out))

    def test_lease_no_lane_works_is_listed_and_an_unreadable_store_is_said(self):
        d = self.run_board([OWNER], [ACME], leases={'mini': [lease('ls-2', 'rule-coverage', 'acme-v3', ['src/**'],
                                                                     'lane/gone', 'mini')]})
        self.assertEqual([l['id'] for l in d['machines'][1]['leases_unmatched']], ['ls-2'])
        self.assertIn(f"  LEASE  {'rule-coverage':28} acme-v3 src/**", fleet.render(d))

        def locked(m):
            raise OSError('database is locked')
        d = self.run_board([OWNER], [ACME], list_leases=locked)
        self.assertIn('  LEASE  could not list leases (database is locked)', fleet.render(d))
        self.assertEqual(d['flags'], [])

    def test_leases_on_two_machines_overlap_across_repo_spellings(self):
        d = self.run_board([OWNER], [ACME], leases={
            'laptop': [lease('ls-a', 'lane-a', 'acme-v3', ['src/money/**'])],
            'mini': [lease('ls-b', 'lane-b', 'ACME-AGENCY/acme-v3', ['src/money/ledger.ts', 'docs/x.md'], machine='mini')]})
        [w] = self.warns(d, 'OVERLAP')
        self.assertEqual((w['machine'], w['name']), ('laptop+mini', 'ls-a/ls-b'))
        self.assertEqual(w['text'], 'acme-v3: lane-a@laptop and lane-b@mini both claim src/money/** ~ src/money/ledger.ts')

    def test_one_owner_on_one_machine_disjoint_paths_and_other_repos_never_overlap(self):
        d = self.run_board([OWNER], [ACME], leases={'laptop': [
            lease('ls-1', 'lead', 'siso-omarchy', ['bin/**']), lease('ls-2', 'lead', 'siso-omarchy', ['bin/fleet.py']),
            lease('ls-3', 'other', 'siso-omarchy', ['tools/**']), lease('ls-4', 'other', 'acme-v3', ['bin/**'])]})
        self.assertEqual(self.warns(d, 'OVERLAP'), [])
        d = self.run_board([OWNER], [ACME], leases={'laptop': [lease('ls-1', 'lead', 'siso-os', ['bin/**'])],
                                                    'mini': [lease('ls-2', 'lead', 'acme/siso-omarchy', ['bin/x'],
                                                                   machine='mini')]})
        self.assertEqual([w['name'] for w in self.warns(d, 'OVERLAP')], ['ls-1/ls-2'])   # one owner, two machines

    def test_two_separate_lanes_on_one_branch_overlap_a_lead_and_its_helper_do_not(self):
        a, b = ('a', 'lane a', 5, 60, 'running', LANE), ('b', 'lane b', 5, 60, 'completed', LANE)
        [w] = self.warns(self.run_board([OWNER, a], [ACME, b]), 'OVERLAP')
        self.assertEqual((w['name'], w['machine']), ('lane/fleet-a', 'laptop+mini'))
        self.assertTrue(w['text'].endswith('2 separate lanes work it: lane a@laptop, lane b@mini'), w['text'])
        helper = ('h', 'helper', 1, 10, 'running', {**LANE, 'lineage': {'parentThreadId': 'a', 'rootThreadId': 'a'}})
        d = self.run_board([OWNER, a, helper], [ACME])
        self.assertEqual(self.warns(d, 'OVERLAP'), [])
        self.assertEqual([t['kind'] for t in d['machines'][0]['helper_lanes']], ['HELPER'])
        on_main = ('m', 'on main', 5, 60, 'running', {'branch': 'main'})
        self.assertEqual(self.warns(self.run_board([OWNER, on_main], [ACME, on_main]), 'OVERLAP'), [])
        old = ('o', 'lane o', 3 * H, 9 * H, 'completed', LANE)   # quiet past HELPER_ACTIVE_MIN: not working it now
        self.assertEqual(self.warns(self.run_board([OWNER, a], [ACME, old]), 'OVERLAP'), [])

    def test_failed_silent_and_stalled_lanes(self):
        lanes = [('f', 'failed lane', 10, 60, 'failed', {}), ('w', 'silent lane', 50, 120, 'running', {}),
                 ('s', 'stalled lane', 40, 120, 'completed', {}), ('i', 'interrupted lane', 20, 60, 'interrupted', {}),
                 ('ok', 'fresh lane', 10, 60, 'completed', {}), ('busy', 'busy lane', 10, 60, 'running', {}),
                 ('old', 'old lane', 3 * 24 * H, 9 * 24 * H, 'failed', {})]
        d = self.run_board([OWNER] + lanes, [ACME])
        self.assertEqual(sorted((w['kind'], w['name']) for w in d['warnings']),
                         [('FAILED', 'f'), ('FAILED', 'i'), ('SILENT', 'w'), ('STALLED', 's')])
        self.assertIn('failed lane: last run failed 10 min ago', [w['text'] for w in d['warnings']])
        d = self.run_board([OWNER] + lanes, [ACME], silent_min=60, stalled_min=45)
        self.assertEqual(sorted((w['kind'], w['name']) for w in d['warnings']), [('FAILED', 'f'), ('FAILED', 'i')])

    def test_zombie_turn_warning_separates_from_silent_and_never_fails_check(self):
        lanes = [
            ('z', 'zombie lane', 200, 300, 'running', {}),
            ('w', 'silent lane', 60, 120, 'running', {}),
            ('ok', 'active lane', 10, 60, 'running', {}),
        ]
        d = self.run_board([OWNER] + lanes, [ACME])
        self.assertEqual(sorted((w['kind'], w['name']) for w in d['warnings']), [('SILENT', 'w'), ('ZOMBIE', 'z')])
        [zw] = self.warns(d, 'ZOMBIE')
        self.assertIn('zombie turn', zw['text'])
        self.assertEqual((d['flags'], fleet.verdict(d)), ([], (0, 'PASS')))
        d_tight = self.run_board([OWNER] + lanes, [ACME], zombie_min=50)
        self.assertEqual(sorted((w['kind'], w['name']) for w in d_tight['warnings']), [('ZOMBIE', 'w'), ('ZOMBIE', 'z')])

    def test_people_timers_and_client_machines_get_no_lane_warnings(self):
        chat = ('c', 'a person asks', 40, 120, 'completed', {'createdBy': 'user'})
        roster = {**ROSTER, 'timers': [{'thread': 'tm', 'title': 'Renew', 'machine': 'laptop', 'why': 'schedule'}]}
        timer = ('tm', 'Renew', 40, 20 * 24 * H, 'failed', {})
        self.assertEqual(self.run_board([OWNER, chat, timer], [ACME], roster=roster)['warnings'], [])
        roster = {**ROSTER, 'machines': [ROSTER['machines'][0], dict(ROSTER['machines'][1], client=True)]}
        work = ('f', 'client work', 10, 60, 'failed', {'branch': 'client-own-branch'})
        helper = ('h', 'client helper title', 1, 10, 'running', {'lineage': {'parentThreadId': 'f'}})
        d = self.run_board([OWNER], [ACME, work, helper], roster=roster)
        self.assertEqual(d['warnings'], [])
        blob = json.dumps(d, ensure_ascii=False) + '\n'.join(fleet.render(d))
        self.assertNotIn('client-own-branch', blob)
        self.assertNotIn('client helper title', blob)

    def test_relay_line_is_friction_bloat_and_strictly_over(self):
        self.assertEqual((fleet.RELAY_ITEMS, fleet.RELAY_RUNS), (fleet.F.BLOAT_ITEMS, fleet.F.BLOAT_RUNS))
        lanes = [(t, f'{t} lane', 5, 600, 'completed', {}) for t in ('big', 'long', 'edge')]
        d = self.run_board([OWNER] + lanes, [ACME], items={'big': fleet.RELAY_ITEMS + 1, 'edge': fleet.RELAY_ITEMS},
                           runs={'long': fleet.RELAY_RUNS + 1, 'edge': fleet.RELAY_RUNS})
        relay = self.warns(d, 'RELAY')
        self.assertEqual(sorted(w['name'] for w in relay), ['big', 'long'])
        self.assertEqual({w['fix'] for w in relay}, {fleet.RELAY_HOW})
        out = fleet.render(d)
        self.assertIn(f"        ↳ {fleet.RELAY_ITEMS + 1} items/1 runs past the relay line", out)
        self.assertIn(f"lanes: 5 (threads and active helpers) · relay line: over {fleet.RELAY_ITEMS} items or "
                      f"{fleet.RELAY_RUNS} runs → siso-chain relay-pack, then a fresh thread", out)

    def test_warnings_never_fail_check(self):
        d = self.run_board([OWNER, ('f', 'failed lane', 10, 60, 'failed', {})], [ACME])
        self.assertEqual([w['kind'] for w in d['warnings']], ['FAILED'])
        self.assertEqual((d['flags'], fleet.verdict(d)), ([], (0, 'PASS')))

    def test_context_bloat_and_child_pending_warnings(self):
        self.assertEqual((fleet.CONTEXT_WARN_TOKENS, fleet.CONTEXT_MAX_TOKENS),
                         (fleet.F.CONTEXT_WARN_TOKENS, fleet.F.CONTEXT_MAX_TOKENS))
        self.assertEqual((fleet.CONTEXT_WARN_ITEMS, fleet.CONTEXT_MAX_ITEMS),
                         (fleet.F.CONTEXT_WARN_ITEMS, fleet.F.CONTEXT_MAX_ITEMS))
        self.assertEqual(fleet.CHILD_PENDING_FROZEN_MIN, fleet.F.CHILD_PENDING_FROZEN_MIN)
        machines = [{
            'name': 'laptop', 'reachable': True, 'client': False,
            'threads': [
                {'id': 'j-tok', 'kind': 'JOB', 'title': 'tok hard', 'run': 'running', 'working': True,
                 'quiet_min': 2, 'items': 100, 'runs': 1, 'used_tokens': 360_000},
                {'id': 'j-tok-w', 'kind': 'JOB', 'title': 'tok warn', 'run': 'running', 'working': True,
                 'quiet_min': 2, 'items': 100, 'runs': 1, 'used_tokens': 300_000},
                {'id': 'j-itm', 'kind': 'JOB', 'title': 'itm hard', 'run': 'running', 'working': True,
                 'quiet_min': 2, 'items': 4_500, 'runs': 1},
                {'id': 'j-itm-w', 'kind': 'JOB', 'title': 'itm warn', 'run': 'running', 'working': True,
                 'quiet_min': 2, 'items': 3_500, 'runs': 1},
                {'id': 'j-comp', 'kind': 'JOB', 'title': 'compacted', 'run': 'running', 'working': True,
                 'quiet_min': 2, 'items': 5_000, 'runs': 1, 'used_tokens': 400_000, 'compacted': True},
            ],
            'helper_lanes': [
                {'id': 'h-wait', 'kind': 'HELPER', 'title': 'child wait', 'run': 'waiting', 'working': True,
                 'quiet_min': 3, 'items': 10, 'runs': 1, 'pending_requests': 1, 'pending_wait_min': 3},
                {'id': 'h-frz', 'kind': 'HELPER', 'title': 'child frozen', 'run': 'waiting', 'working': True,
                 'quiet_min': 15, 'items': 10, 'runs': 1, 'pending_requests': 2, 'pending_wait_min': 15},
                {'id': 'h-ok', 'kind': 'HELPER', 'title': 'child ok', 'run': 'running', 'working': True,
                 'quiet_min': 1, 'items': 10, 'runs': 1, 'pending_requests': 0},
            ],
        }]
        got = {(w['kind'], w['name']) for w in fleet.lane_warnings(machines) if w['kind'] != 'RELAY'}
        self.assertEqual(got, {
            ('CTX_BLOAT', 'j-tok'),
            ('CTX_WARN', 'j-tok-w'),
            ('CTX_BLOAT', 'j-itm'),
            ('CTX_WARN', 'j-itm-w'),
            ('CHILD_WAIT', 'h-wait'),
            ('CHILD_FROZEN', 'h-frz'),
        })
        d = self.run_board([OWNER, ('big', 'bloated', 5, 60, 'completed', {})], [ACME], items={'big': 4_500})
        self.assertIn(('CTX_BLOAT', 'big'), {(w['kind'], w['name']) for w in d['warnings']})
        self.assertEqual((d['flags'], fleet.verdict(d)), ([], (0, 'PASS')))

    def test_new_lines_fit_140(self):
        branch = {'branch': 'lane/' + 'b' * 200}
        d = self.run_board([OWNER, ('l', 'x' * 300, 50, 60, 'running', branch)],
                           [ACME, ('l2', 'y' * 300, 5, 60, 'running', branch)],
                           leases={'laptop': [lease('ls-1', 'o' * 60, 'r' * 80, ['p' * 90, 'q' * 90, 'z'], branch['branch'])],
                                   'mini': [lease('ls-2', 'u' * 60, 'r' * 80, ['p' * 90], machine='mini')]})
        self.assertEqual(d['flags'], [])
        self.assertEqual(sorted(w['kind'] for w in d['warnings']), ['OVERLAP', 'OVERLAP', 'SILENT'])
        lines = fleet.render(d)[1:]
        self.assertTrue(all(len(l) <= 140 for l in lines if not l.startswith('  SVC')), [l for l in lines if len(l) > 140])


NET = {'devices': [{'name': 'workstation', 'self': True, 'online': True, 't3_in': None, 't3_out': None},
                   {'name': 'mac-mini', 'self': False, 'online': True, 't3_in': {'days': 20}, 't3_out': {'days': 20}},
                   {'name': 'build-mac', 'self': False, 'online': True, 't3_in': 'none',
                    't3_out': {'days': 25, 'status': 'reachable'}},
                   {'name': 'spare-macbook', 'self': False, 'online': False, 't3_in': 'none',
                    't3_out': {'days': 1.1, 'status': 'unreachable'}},
                   {'name': 'old-box', 'self': False, 'online': False, 't3_in': 'none', 't3_out': 'none'}]}
REACH_ROSTER = {'machines': [{'name': 'laptop', 'ssh': None}, {'name': 'mini', 'ssh': 'mac-mini'},
                             {'name': 'worker', 'ssh': 'build-mac'},
                             {'name': 'sam-mini', 'ssh': 'sam', 'via': 'mini.sh', 'client': True}]}


class Reach(unittest.TestCase):
    """18 Dec (F7): which machine can't reach which, said as owner steps with exact commands. Only the laptop could
    ssh to the Mini and the worker; the worker had no T3 link back; Robin's link was a day from expiry on a machine that was off."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cache = os.path.join(self.dir.name, 'reach.json')

    def test_owner_steps_name_each_missing_link_key_and_expiry_with_its_command(self):
        reach = [{'src': 'build-mac', 'dst': 'mac-mini', 'target': 'dev@mac-mini',
                  'key': '~/.ssh/id_ed25519.pub', 'result': 'refused (publickey)', 'src_name': 'worker', 'dst_name': 'mini'},
                 {'src': 'mac-mini', 'dst': 'build-mac', 'target': 'dev@build-mac', 'key': None,
                  'result': 'no sshd', 'src_name': 'mini', 'dst_name': 'worker'},
                 {'src': 'a', 'dst': 'b', 'target': 'b', 'key': None, 'result': 'unprobed: a unreachable from here',
                  'src_name': 'a', 'dst_name': 'b'},
                 {'src': 'b', 'dst': 'a', 'target': 'a', 'key': None, 'result': 'ok', 'src_name': 'b', 'dst_name': 'a'}]
        steps = fleet.owner_steps(NET, reach, REACH_ROSTER)
        self.assertEqual([(s['kind'], s['machine']) for s in steps],
                         [('LINK', 'worker'), ('EXPIRY', 'spare-macbook'), ('SSH', 'worker'), ('SSH', 'mini')])
        link, expiry, key, sshd = steps
        self.assertEqual(link['cmds'], ['here: t3 pair', 'on build-mac: t3 environment link http://workstation:3773 '
                                        '--pairing-code <code from t3 pair> --access full-access'])
        self.assertEqual(expiry['cmds'][0], 'power on spare-macbook, get it on the tailnet; '
                                            'then here: t3-link-renew --renew spare-macbook')
        awake = {'devices': [dict(d, online=True) if d['name'] == 'spare-macbook' else d for d in NET['devices']]}
        [woke] = [s for s in fleet.owner_steps(awake, [], REACH_ROSTER) if s['kind'] == 'EXPIRY']
        self.assertTrue(woke['cmds'][0].startswith('open T3 Code on spare-macbook (online, T3 port closed); then'))
        self.assertEqual(key['cmds'][0], "here: ssh build-mac 'cat ~/.ssh/id_ed25519.pub' | ssh mac-mini "
                                         "'cat >> ~/.ssh/authorized_keys'")
        self.assertEqual(sshd['cmds'], ['check: ssh mac-mini ssh -o BatchMode=yes dev@build-mac true'])
        out = fleet.render_owner_steps(steps)
        self.assertTrue(out[0].startswith('owner steps: 4 (⛔'))
        self.assertTrue(all(len(l) <= 140 for l in out))
        self.assertEqual(fleet.render_owner_steps([]), ['owner steps: none'])

    def test_a_link_with_days_left_or_a_reachable_machine_is_no_step(self):
        net = {'devices': [dict(NET['devices'][0]),
                           {'name': 'mac-mini', 'self': False, 'online': True, 't3_in': {'days': 2},
                            't3_out': {'days': 2, 'status': 'reachable'}}]}
        self.assertEqual(fleet.owner_steps(net, [], REACH_ROSTER), [])
        self.assertEqual(fleet.owner_steps(None, None, REACH_ROSTER), [])

    def test_matrix_probes_each_ordered_pair_once_then_reads_its_cache(self):
        calls = []

        def probe(src, dst, target):
            calls.append((src, dst, target))
            return {'src': src, 'dst': dst, 'target': target, 'key': None, 'result': 'ok'}
        rows = fleet.reach_matrix(REACH_ROSTER, probe=probe, target_of=lambda a: 'u@' + a, cache=self.cache, now=1000)
        self.assertEqual(sorted(calls), [('build-mac', 'mac-mini', 'u@mac-mini'),
                                         ('mac-mini', 'build-mac', 'u@build-mac')])
        self.assertEqual(sorted((r['src_name'], r['dst_name']) for r in rows), [('mini', 'worker'), ('worker', 'mini')])

        def no_probe(*a):
            raise AssertionError('probed inside the cache window')
        cached = fleet.reach_matrix(REACH_ROSTER, probe=no_probe, target_of=str, cache=self.cache, now=1000 + fleet.REACH_TTL_S - 1)
        self.assertEqual(cached, rows)
        fleet.reach_matrix(REACH_ROSTER, refresh=True, probe=probe, target_of=str, cache=self.cache, now=1001)
        fleet.reach_matrix(REACH_ROSTER, probe=probe, target_of=str, cache=self.cache, now=1001 + fleet.REACH_TTL_S)
        self.assertEqual(len(calls), 6)

    def test_probe_reads_the_ssh_answer(self):
        def answer(stdout, rc=0):
            return lambda *a, **k: subprocess.CompletedProcess(a[0], rc, stdout, '')
        cases = [('key=/u/.ssh/id_ed25519.pub\nrc=255\nu@h: Permission denied (publickey).\n', 0, 'refused (publickey)'),
                 ('key=\nrc=0\n\n', 0, 'ok'),
                 ('key=/u/.ssh/id_rsa.pub\nrc=255\nssh: connect to host h port 22: Connection refused\n', 0, 'no sshd'),
                 ('', 255, 'unprobed: src unreachable from here')]
        for stdout, rc, want in cases:
            with self.subTest(want=want), mock.patch.object(fleet.subprocess, 'run', answer(stdout, rc)):
                self.assertEqual(fleet.probe_pair('src', 'dst', 'u@h')['result'], want)
        with mock.patch.object(fleet.subprocess, 'run', answer(cases[0][0])):
            self.assertEqual(fleet.probe_pair('src', 'dst', 'u@h')['key'], '/u/.ssh/id_ed25519.pub')


class Leases(unittest.TestCase):
    def test_machine_leases_keep_no_goal_text(self):
        out = json.dumps({'leases': [lease('ls-1', 'lead', 'acme-v3', ['src/**'], machine='mini')]})
        with mock.patch.object(fleet, 'ssh', lambda m, cmd: out):
            [l] = fleet.machine_leases({'name': 'mini', 'ssh': 'mac-mini'})
        self.assertNotIn('goal', l)
        self.assertEqual((l['id'], l['repo'], l['paths']), ('ls-1', 'acme-v3', ['src/**']))

    def test_canonical_repo_one_spelling(self):
        for spelling in ('acme-v3', 'ACME-AGENCY/acme-v3', 'git@github.com:ACME-AGENCY/acme-v3.git',
                         'https://github.com/ACME-AGENCY/acme-v3/'):
            self.assertEqual(fleet.L.canonical_repo(spelling), 'acme-v3', spelling)
        for spelling in ('siso-os', 'siso-omarchy', 'acme/siso-omarchy'):
            self.assertEqual(fleet.L.canonical_repo(spelling), 'siso-omarchy', spelling)
        self.assertEqual(fleet.L.canonical_repo(None), '')


PLAN = '{"message":"Upgrade to GitHub Pro or make this repository public to enable this feature.","status":"403"}'


def fake_gh(answers, calls=None):
    """answers: {api path: (rc, stdout)}. Any other path answers 404 the way gh does."""
    def run(argv, **kw):
        path = argv[2]
        if calls is not None:
            calls.append(path)
        rc, out = answers.get(path, (1, '{"message":"Not Found","status":"404"}'))
        return subprocess.CompletedProcess(argv, rc, out, '' if rc == 0 else f'gh: HTTP {rc}')
    return run


class Gates(unittest.TestCase):
    """The board warns when a repo is private on the free plan, so GitHub enforces no required check."""

    REPOS = {'repos/a/private': (0, '{"default_branch": "main", "private": true}'),
             'repos/a/private/rules/branches/main': (1, PLAN),
             'repos/a/private/branches/main/protection/required_status_checks': (1, PLAN),
             'repos/a/ruled': (0, '{"default_branch": "main"}'),
             'repos/a/ruled/rules/branches/main': (0, json.dumps([
                 {'type': 'deletion'},
                 {'type': 'required_status_checks', 'parameters': {'required_status_checks': [{'context': 'fast'}]}}])),
             'repos/a/classic': (0, '{"default_branch": "trunk"}'),
             'repos/a/classic/rules/branches/trunk': (0, '[]'),
             'repos/a/classic/branches/trunk/protection/required_status_checks': (0, '{"contexts": ["test"]}'),
             'repos/a/open': (0, '{"default_branch": "main"}'),
             'repos/a/open/rules/branches/main': (0, '[{"type": "deletion"}]'),
             'repos/a/open/branches/main/protection/required_status_checks': (1, '{"message":"Branch not protected"}')}

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cache = os.path.join(self.dir.name, 'checks.json')

    def test_each_gate_state(self):
        run = fake_gh(self.REPOS)
        got = {r: fleet.repo_gate(r, run) for r in ('a/private', 'a/ruled', 'a/classic', 'a/open', 'a/gone')}
        self.assertEqual({r: (g['state'], g['checks']) for r, g in got.items()},
                         {'a/private': ('plan', []), 'a/ruled': ('ruleset', ['fast']), 'a/classic': ('protected', ['test']),
                          'a/open': ('none', []), 'a/gone': ('unknown', [])})
        self.assertEqual(got['a/classic']['branch'], 'trunk')

    def test_owner_steps_name_the_plan_and_the_missing_rule(self):
        answers = {**self.REPOS, **{k.replace('a/private', 'a/private2'): v for k, v in self.REPOS.items()
                                    if k.startswith('repos/a/private')}}
        rows = [fleet.repo_gate(r, fake_gh(answers)) for r in ('a/private', 'a/ruled', 'a/open', 'a/private2')]
        steps = fleet.owner_steps(None, None, REACH_ROSTER, rows)
        self.assertEqual([(s['kind'], s['machine']) for s in steps], [('CHECKS', 'a'), ('CHECKS', 'a/open')])
        plan, rule = steps
        self.assertEqual(plan['text'], "a/{private,private2}: private on the free plan, so GitHub can't require a check "
                                       "before a merge")
        self.assertEqual(plan['cmds'][0], f"{fleet.OWNER}'s call (money or publishing): a paid plan for a, or make the repo public")
        self.assertIn('quiet-pass on the exact head', plan['cmds'][1])
        self.assertEqual(rule['cmds'], ['admin: https://github.com/a/open/settings/rules: a ruleset on main that requires '
                                        'the CI check'])
        self.assertTrue(all(len(l) <= 140 for l in fleet.render_owner_steps(steps)))
        self.assertEqual(fleet.render_gates(rows), ['merge gates: a/ruled [fast] require checks · 3 require nothing (⛔ CHECKS)'])
        self.assertEqual(fleet.render_gates([rows[2]]), ['merge gates: no repo requires a check · 1 require nothing (⛔ CHECKS)'])
        self.assertEqual(fleet.render_gates([]), [])

    def test_gates_are_cached_but_a_gh_failure_is_not(self):
        roster = {'merge_repos': ['a/ruled', 'a/open', 'not-a-repo']}
        calls = []
        rows = fleet.required_checks(roster, run=fake_gh(self.REPOS, calls), cache=self.cache, now=1000)
        self.assertEqual([r['repo'] for r in rows], ['a/ruled', 'a/open'])
        n = len(calls)
        self.assertEqual(fleet.required_checks(roster, run=fake_gh(self.REPOS, calls), cache=self.cache, now=1500), rows)
        self.assertEqual(len(calls), n)
        fleet.required_checks(roster, refresh=True, run=fake_gh(self.REPOS, calls), cache=self.cache, now=1600)
        self.assertGreater(len(calls), n)
        down = {'merge_repos': ['a/gone']}
        fleet.required_checks(down, run=fake_gh({}), cache=self.cache, now=2000)
        calls = []
        fleet.required_checks(down, run=fake_gh({}, calls), cache=self.cache, now=2001)
        self.assertTrue(calls, 'an unknown answer was cached')
        self.assertEqual(fleet.required_checks({}, run=fake_gh({}), cache=self.cache), [])
