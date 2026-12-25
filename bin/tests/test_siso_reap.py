"""bin/siso-reap on a tiny made-up review in a temp folder (no real report, no real home)."""
import contextlib, importlib.machinery, importlib.util, io, json, os, shutil, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

BIN = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
loader = importlib.machinery.SourceFileLoader('siso_reap', os.path.join(BIN, 'siso-reap'))
spec = importlib.util.spec_from_loader('siso_reap', loader)
sr = importlib.util.module_from_spec(spec)
OVERLAY = os.path.join(BIN, 'tests', 'fixtures', 'overlay')   # its own houses, not the fleet's
with mock.patch.dict(os.environ, SISO_OVERLAY=OVERLAY):
    loader.exec_module(sr)

T0 = datetime(2026, 12, 9, 3, 10, tzinfo=timezone.utc)
REPORT1 = '\n'.join(['# Lens one', '', 'The widget timer fails every night at two.', 'Nothing else is wrong with the gadget.', 'Gears were checked and turn freely.', ''])
REPORT2 = '\n'.join(['# Lens two', '', 'The acme relay drops one message in ten.', 'Backups ran on time.', ''])


def row(id, line, quote, kind='finding', house='SISO', claim=None, **kw):
    r = {'id': id, 'kind': kind, 'lines': [line, line], 'quote': quote, 'claim': claim or f'Claim about {quote}', 'evidence': 'journalctl -u widget',
         'confidence': 'verified', 'severity': 'high' if kind == 'finding' else 'n/a', 'fix': '', 'needs': 'agent', 'house': house, 'area': 'timers'}
    r.update(kw)
    return r


ROWS1 = [row('L01-001', 3, 'widget timer fails every night'), row('L01-002', 4, 'Nothing else is wrong with the gadget', kind='fact', severity='n/a'),
         row('L01-003', 5, 'Gears were checked and turn freely', kind='healthy')]
ROWS2 = [row('L02-001', 3, 'acme relay drops one message in ten', house='ACME'), row('L02-002', 4, 'Backups ran on time', kind='healthy', house='ACME')]


def item(id, rows, priority='P1', effort='S', **kw):
    d = {'item': id, 'type': 'fix', 'title': f'Title of item {id} in plain words', 'now': 'The widget timer fails every night at two and nobody notices.',
         'fix': 'Fix the timer unit path.', 'proof': 'Run the unit and read the journal.', 'needs': 'agent', 'priority': priority,
         'effort': effort, 'confidence': 'one-lens', 'rows': rows, 'note': ''}
    d.update(kw)
    return d


def jl(path, rows):
    with open(path, 'w', encoding='utf-8') as f:
        for r in rows:
            f.write(json.dumps(r) + '\n')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='siso-reap-test-')
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.top = os.path.join(self.tmp, 'review')
        self.reg = os.path.join(self.top, 'register')
        os.makedirs(os.path.join(self.reg, 'rows'))
        for n, text, rows in (('01-one', REPORT1, ROWS1), ('02-two', REPORT2, ROWS2)):
            open(os.path.join(self.top, n + '.md'), 'w').write(text)
            jl(os.path.join(self.reg, 'rows', n + '.jsonl'), rows)
        self.home = os.path.join(self.tmp, 'home')
        self.live = {h: os.path.join(self.tmp, 'live-' + h.lower()) for h in ('SISO', 'ACME')}
        env = mock.patch.dict(os.environ, SISO_OVERLAY=OVERLAY)   # the tests that start siso-reap itself
        env.start()
        self.addCleanup(env.stop)
        os.environ['SISO_REAP_HOME'] = self.home
        self.clock = T0
        self._now = sr.now
        sr.now = lambda: self.clock
        self.addCleanup(setattr, sr, 'now', self._now)
        self.addCleanup(os.environ.pop, 'SISO_REAP_HOME', None)

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = sr.main([str(a) for a in argv])
            except SystemExit as e:
                code = e.code
        return code, out.getvalue(), err.getvalue()

    def build_register(self, items_ok=True):
        self.assertEqual(self.run_cli('merge', self.reg)[0], 0)
        self.assertEqual(self.run_cli('split', self.reg)[0], 0)
        bdir = os.path.join(self.reg, 'backlog')
        jl(os.path.join(bdir, 'items-SISO-AGENTS.jsonl'), [item('SA-01', ['L01-001', 'L01-002'], 'P2', 'M') if items_ok else item('SA-01', ['L01-002'])])
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [item('HA-01', ['L02-001'])])
        # split writes one file per house; the groupers' group names are a house prefix plus anything
        os.replace(os.path.join(bdir, 'input-SISO.jsonl'), os.path.join(bdir, 'input-SISO-AGENTS.jsonl'))

    def publish(self):
        return self.run_cli('publish', self.reg, '--slug', 'tiny', '--title', 'A tiny review', '--date', '2026-12-09',
                            '--live', f'SISO={self.live["SISO"]}', '--live', f'ACME={self.live["ACME"]}')

    def ready(self):
        self.build_register()
        code, out, err = self.publish()
        self.assertEqual(code, 0, out + err)

    def events(self, house):
        p = os.path.join(self.live[house], 'notes.jsonl')
        return [json.loads(l) for l in open(p)] if os.path.exists(p) else []

    def card(self, house, item_id):
        return open(os.path.join(self.live[house], 'items', item_id + '.md'), encoding='utf-8').read()


class TestCheck(Base):
    def rows_file(self, rows):
        p = os.path.join(self.tmp, 'rows.jsonl')
        jl(p, rows)
        return p

    def test_good_rows_pass(self):
        code, out, _ = self.run_cli('check', os.path.join(self.top, '01-one.md'), os.path.join(self.reg, 'rows', '01-one.jsonl'))
        self.assertEqual(code, 0, out)
        self.assertIn('PASS', out)

    def test_wrong_quote_fails(self):
        bad = [dict(ROWS1[0], quote='this phrase is not in the report')] + ROWS1[1:]
        code, out, _ = self.run_cli('check', os.path.join(self.top, '01-one.md'), self.rows_file(bad))
        self.assertEqual(code, 1)
        self.assertIn('quote not found', out)

    def test_uncovered_line_fails(self):
        code, out, _ = self.run_cli('check', os.path.join(self.top, '01-one.md'), self.rows_file(ROWS1[:2]))
        self.assertEqual(code, 1)
        self.assertIn('covered by no row', out)

    def test_secret_row_fails(self):
        bad = [dict(ROWS1[0], claim='The token is ghp_' + 'a1' * 15 + ' and it leaked')] + ROWS1[1:]
        code, out, _ = self.run_cli('check', os.path.join(self.top, '01-one.md'), self.rows_file(bad))
        self.assertEqual(code, 1)
        self.assertIn('secret', out)


class TestPipeline(Base):
    def test_merge_split_backlog_check(self):
        self.assertEqual(self.run_cli('merge', self.reg)[0], 0)
        for f in ('findings.jsonl', 'coverage.json', 'INDEX.md'):
            self.assertTrue(os.path.isfile(os.path.join(self.reg, f)), f)
        self.assertEqual(len(open(os.path.join(self.reg, 'findings.jsonl')).readlines()), 5)
        self.assertEqual(self.run_cli('split', self.reg)[0], 0)
        bdir = os.path.join(self.reg, 'backlog')
        self.assertEqual(sorted(os.listdir(bdir)), ['input-ACME.jsonl', 'input-SISO.jsonl'])
        self.assertEqual(self.run_cli('split', self.reg)[0], 1, 'must not overwrite')
        self.assertEqual(self.run_cli('split', self.reg, '--force')[0], 0)
        jl(os.path.join(self.tmp, 'items.jsonl'), [item('SA-01', ['L01-001', 'L01-002', 'L01-003'])])
        code, out, _ = self.run_cli('backlog-check', os.path.join(bdir, 'input-SISO.jsonl'), os.path.join(self.tmp, 'items.jsonl'))
        self.assertEqual((code, 'PASS' in out), (0, True), out)

    def test_split_by_area_when_large(self):
        self.run_cli('merge', self.reg)
        self.assertEqual(self.run_cli('split', self.reg, '--max', 2)[0], 0)
        names = os.listdir(os.path.join(self.reg, 'backlog'))
        self.assertIn('input-SISO-1.jsonl', names)
        self.assertNotIn('input-SISO.jsonl', names)

    def test_publish_end_to_end(self):
        self.ready()
        self.assertTrue(os.path.isfile(os.path.join(self.home, 'tiny', 'review.json')))
        self.assertTrue(os.path.isfile(os.path.join(self.live['SISO'], 'items', 'SA-01.md')))
        self.assertTrue(os.path.isfile(os.path.join(self.live['ACME'], 'items', 'HA-01.md')))
        self.assertFalse(os.path.exists(os.path.join(self.live['ACME'], 'items', 'SA-01.md')))
        self.assertTrue(os.path.isfile(os.path.join(self.home, 'tiny', 'INDEX.md')))
        for name in ('README.md', 'BACKLOG.md', 'CHECKED-FINE.md', 'KILLED.md', 'METHODS.md', 'OPEN-QUESTIONS.md'):
            self.assertTrue(os.path.isfile(os.path.join(self.live['SISO'], name)), name)
        self.assertIn('L01-003', open(os.path.join(self.live['SISO'], 'CHECKED-FINE.md')).read())
        self.assertNotIn('L02-002', open(os.path.join(self.live['SISO'], 'CHECKED-FINE.md')).read())

    def test_publish_refuses_a_finding_in_no_item(self):
        self.build_register(items_ok=False)
        code, out, err = self.publish()
        self.assertEqual(code, 1)
        self.assertIn('nothing published', err)
        self.assertFalse(os.path.exists(os.path.join(self.home, 'tiny')))

    def test_publish_refuses_duplicate_item_id(self):
        self.build_register()
        jl(os.path.join(self.reg, 'backlog', 'items-ACME.jsonl'), [item('SA-01', ['L02-001'])])
        code, out, err = self.publish()
        self.assertEqual(code, 1)
        self.assertIn('appears in both', out)

    def test_republish_keeps_notes(self):
        self.ready()
        self.run_cli('note', 'SA-01', '--by', 'tester', 'first look')
        before = open(os.path.join(self.live['SISO'], 'notes.jsonl')).read()
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(open(os.path.join(self.live['SISO'], 'notes.jsonl')).read(), before)


class TestLive(Base):
    def setUp(self):
        super().setUp()
        self.ready()

    def test_card_carries_each_quote(self):
        card = self.card('SISO', 'SA-01')
        self.assertTrue(card.startswith(sr.MARK))
        self.assertIn('Quote: "widget timer fails every night"', card)
        self.assertIn('Quote: "Nothing else is wrong with the gadget"', card)
        self.assertIn('01-one.md line 3', card)
        self.assertIn('## Evidence (2 rows)', card)

    def test_event_lands_in_its_houses_folder_and_reads_back(self):
        self.assertEqual(self.run_cli('claim', 'HA-01', '--by', 'acme owner')[0], 0)
        self.assertEqual(len(self.events('ACME')), 1)
        self.assertEqual(self.events('SISO'), [])
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'me')[0], 0)
        self.assertEqual(len(self.events('SISO')), 1)
        code, out, _ = self.run_cli('list', '--status', 'claimed')
        self.assertEqual(sorted(l.split()[0] for l in out.splitlines()), ['HA-01', 'SA-01'])
        self.assertIn('**CLAIMED** by acme owner', self.card('ACME', 'HA-01'))

    def test_done_needs_proof(self):
        code, _, err = self.run_cli('done', 'SA-01', '--by', 'me')
        self.assertEqual(code, 1)
        self.assertEqual(self.run_cli('done', 'SA-01', '--by', 'me', '--proof', 'too short')[0], 1)
        self.assertEqual(self.events('SISO'), [])
        code, _, _ = self.run_cli('done', 'SA-01', '--by', 'me', '--proof', 'ran the unit; journal shows no errors', '--pr', 'https://example.test/pr/1')
        self.assertEqual(code, 0)
        card = self.card('SISO', 'SA-01')
        self.assertIn('**DONE**', card)
        self.assertIn('journal shows no errors', card)
        self.assertIn('https://example.test/pr/1', card)
        self.assertIn('## What is wrong now', card)
        self.assertIn('Quote: "widget timer', card)

    def test_drop_needs_why(self):
        self.assertEqual(self.run_cli('drop', 'SA-01', '--by', 'me')[0], 1)
        self.assertEqual(self.run_cli('drop', 'SA-01', '--by', 'me', '--why', 'short')[0], 1)
        self.assertEqual(self.run_cli('drop', 'SA-01', '--by', 'me', '--why', 'the unit was retired last week')[0], 0)
        self.assertEqual(self.run_cli('reopen', 'SA-01', '--by', 'me', '--why', 'it came back')[0], 0)

    def test_secret_note_refused(self):
        code, _, err = self.run_cli('note', 'SA-01', '--by', 'me', 'key is ghp_' + 'Ab' * 15)
        self.assertEqual(code, 1)
        self.assertIn('secret', err)
        self.assertEqual(self.events('SISO'), [])

    def test_second_claim_refused_then_stale(self):
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'first')[0], 0)
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'second')[0], 1)
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'first')[0], 0)
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'second', '--force')[0], 0)
        self.assertNotIn('SA-01', self.run_cli('next', '-n', 9)[1])
        self.clock = T0 + timedelta(hours=49)
        self.assertIn('SA-01', self.run_cli('next', '-n', 9)[1])
        stats = json.loads(self.run_cli('stats', '--json')[1])['reviews'][0]
        self.assertEqual(stats['stale_claims'], 1)
        self.assertIn('went stale', self.run_cli('show', 'SA-01')[1])
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'third')[0], 0)

    def test_claim_of_closed_item_refused(self):
        self.run_cli('done', 'HA-01', '--by', 'me', '--proof', 'ran the thing and it passed fine')
        self.assertEqual(self.run_cli('claim', 'HA-01', '--by', 'you')[0], 1)

    def test_next_order(self):
        bdir = os.path.join(self.reg, 'backlog')
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [item('HA-01', ['L02-001'], 'P1', 'L'), item('HA-02', ['L02-002'], 'P3', 'S')])
        self.publish()
        # P1 L (HA-01), P3 S (HA-02), SA-01 is P2 M: priority first
        order = [l.split()[0] for l in self.run_cli('next', '-n', 9)[1].splitlines()]
        self.assertEqual(order, ['HA-01', 'SA-01', 'HA-02'])
        self.run_cli('rank', 'HA-02', 1)
        self.run_cli('rank', 'SA-01', 2)
        order = [l.split()[0] for l in self.run_cli('next', '-n', 9)[1].splitlines()]
        self.assertEqual(order, ['HA-02', 'SA-01', 'HA-01'])
        self.run_cli('rank', 'HA-02', '--clear')
        self.assertEqual(self.run_cli('next', '-n', 1)[1].split()[0], 'SA-01')

    def test_next_still_offers_a_partly_done_item_but_not_a_claimed_or_closed_one(self):
        bdir = os.path.join(self.reg, 'backlog')
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [item('HA-01', ['L02-001'], 'P1', 'L'), item('HA-02', ['L02-002'], 'P3', 'S')])
        self.publish()
        ids = lambda: [l.split()[0] for l in self.run_cli('next', '-n', 9)[1].splitlines()]
        self.assertEqual(ids(), ['HA-01', 'SA-01', 'HA-02'])
        self.run_cli('partly', 'HA-01', '--by', 'me', '--note', 'half of it is fixed; the timer is still to do')
        self.assertEqual(ids(), ['HA-01', 'SA-01', 'HA-02'], 'the unfinished half must not drop out of sight')
        self.assertIn('partly', self.run_cli('next', '-n', 1)[1])
        self.run_cli('claim', 'SA-01', '--by', 'someone')
        self.assertEqual(ids(), ['HA-01', 'HA-02'], 'a live claim is not offered')
        self.run_cli('done', 'HA-01', '--by', 'me', '--proof', 'ran the timer and it fired as expected')
        self.assertEqual(ids(), ['HA-02'])

    def test_effort_breaks_priority_ties(self):
        bdir = os.path.join(self.reg, 'backlog')
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [item('HA-01', ['L02-001'], 'P2', 'L'), item('HA-02', ['L02-002'], 'P2', 'S')])
        self.publish()
        order = [l.split()[0] for l in self.run_cli('next', '-n', 9)[1].splitlines()]
        self.assertEqual(order, ['HA-02', 'SA-01', 'HA-01'])

    def test_render_leaves_hand_made_files_and_notes_alone(self):
        self.run_cli('note', 'SA-01', '--by', 'me', 'something worth keeping')
        mine = os.path.join(self.live['SISO'], 'items', 'my-own.md')
        open(mine, 'w').write('hand made\n')
        stale = os.path.join(self.live['SISO'], 'items', 'ZZ-99.md')
        open(stale, 'w').write(sr.MARK + '\nold generated card\n')
        notes = os.path.join(self.live['SISO'], 'notes.jsonl')
        before, mtime = open(notes).read(), os.stat(notes).st_mtime_ns
        self.assertEqual(self.run_cli('render')[0], 0)
        self.assertEqual(open(mine).read(), 'hand made\n')
        self.assertFalse(os.path.exists(stale))
        self.assertEqual((open(notes).read(), os.stat(notes).st_mtime_ns), (before, mtime))

    def test_render_does_not_overwrite_a_hand_made_card(self):
        p = os.path.join(self.live['SISO'], 'items', 'SA-01.md')
        open(p, 'w').write('mine\n')
        self.run_cli('render')
        self.assertEqual(open(p).read(), 'mine\n')

    def test_stats_shape(self):
        self.run_cli('claim', 'SA-01', '--by', 'me')
        s = json.loads(self.run_cli('stats', '--json')[1])
        self.assertEqual(s['home'], self.home)
        r = s['reviews'][0]
        for k in ('slug', 'title', 'date', 'items', 'open', 'claimed', 'partly', 'done', 'dropped', 'stale_claims', 'open_by_priority',
                  'by_house', 'needs_robin_open', 'verdicts', 'next'):
            self.assertIn(k, r)
        self.assertEqual((r['items'], r['open'], r['claimed']), (2, 2, 1))
        self.assertEqual(r['by_house']['ACME'], {'open': 1, 'done': 0, 'items': 1})
        self.assertEqual(r['open_by_priority'], {'P1': 1, 'P2': 1, 'P3': 0})
        self.assertEqual([n['item'] for n in r['next']], ['HA-01'])
        self.assertEqual(set(r['next'][0]), {'item', 'title', 'house', 'needs', 'priority'})

    def test_verdicts_append_and_show_on_card(self):
        v = {'item': 'SA-01', 'verdict': 'confirmed', 'checked': 'ran systemctl status on the unit and read the journal',
             'saw': 'the unit fails every night at two', 'correction': '', 'at': '2026-12-09T03:40Z'}
        p = os.path.join(self.tmp, 'verdicts.jsonl')
        jl(p, [v])
        self.assertEqual(self.run_cli('verdicts', p, '--by', 'Neon')[0], 0)
        ev = self.events('SISO')[0]
        self.assertEqual((ev['by'], ev['verdict']), ('Neon', 'confirmed'))
        card = self.card('SISO', 'SA-01')
        self.assertIn('## Second opinions', card)
        self.assertIn('2026-12-09T03:40Z · Neon: **confirmed**', card)
        self.assertEqual(json.loads(self.run_cli('stats', '--json')[1])['reviews'][0]['verdicts'], {'confirmed': 1})
        jl(p, [dict(v, item='XX-99')])
        self.assertEqual(self.run_cli('verdicts', p, '--by', 'Neon')[0], 1)

    def test_show_row_and_search_and_list(self):
        code, out, _ = self.run_cli('show', 'L02-001')
        self.assertEqual(code, 0)
        self.assertIn('02-two.md lines 3-3', out)
        self.assertIn('HA-01', out)
        self.assertIn('HA-01', self.run_cli('search', 'RELAY', 'message')[1])
        self.assertEqual(self.run_cli('search', 'nonsense-word')[1], '')
        self.assertEqual(len(self.run_cli('list', '--house', 'ACME')[1].splitlines()), 1)
        self.assertEqual(len(json.loads(self.run_cli('list', '--json')[1])), 2)
        self.assertEqual(self.run_cli('show', 'NOPE-01')[0], 1)

    def test_bare_command_prints_status(self):
        code, out, _ = self.run_cli()
        self.assertEqual(code, 0)
        self.assertIn('2 items', out)
        self.assertIn('siso-reap next', out)

    def test_old_shape_notes_are_ignored(self):
        with open(os.path.join(self.live['SISO'], 'notes.jsonl'), 'w') as f:
            f.write(json.dumps({'item': 'SA-01', 'first': 1, 'status': 'done'}) + '\n')
        self.assertEqual(len([l for l in self.run_cli('list')[1].splitlines() if l.startswith('SA-01 ')]), 1)


class TestHardening(Base):
    def setUp(self):
        super().setUp()
        self.ready()
        self.notes = os.path.join(self.live['SISO'], 'notes.jsonl')

    def put_notes(self, data):
        with open(self.notes, 'wb') as f:
            f.write(data)

    def test_half_written_last_line_does_not_swallow_the_next_event(self):
        self.put_notes(b'{"item": "SA-01", "at": "2026-12-09T03:00Z", "by": "x", "note": "cut off here')
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'me')[0], 0)
        self.assertEqual(self.run_cli('list', '--status', 'claimed')[1].split()[0], 'SA-01')
        self.assertTrue(open(self.notes, 'rb').read().endswith(b'\n'))

    def test_slug_is_confined(self):
        for bad in ('../esc', 'ab', 'A-bc', '-abc', 'a/b', 'x' * 70, 'a b c'):
            code, _, err = self.run_cli('publish', self.reg, '--slug', bad)
            self.assertIn(code, (1, 2), bad)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'esc')))
        self.assertFalse(os.path.exists(os.path.join(self.home, '..', 'esc')))

    def test_other_names_that_become_paths(self):
        self.assertIsNone(sr.house_of_group('SISO-../x'))
        self.assertIsNone(sr.house_of_group('SISO/../x'))
        self.assertEqual(sr.house_of_group('SISO-AGENTS'), 'SISO')
        bdir = os.path.join(self.reg, 'backlog')
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [item('HA-01', ['L02-001'])])
        bad = item('HA-01', ['L02-001'])
        bad['item'] = '../../x'
        jl(os.path.join(bdir, 'items-ACME.jsonl'), [bad])
        code, out, err = self.run_cli('stats', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['reviews'], [])
        self.assertIn('not a plain id', json.loads(out)['broken'][0]['why'])

    def test_bad_event_lines_cost_one_line_each(self):
        good = {'item': 'SA-01', 'at': '2026-12-09T03:00Z', 'by': 'x', 'note': 'fine'}
        lines = [json.dumps(dict(good, item=['SA-01'])), json.dumps(dict(good, at=5)), json.dumps(dict(good, note=5)),
                 json.dumps(dict(good, first='one')), json.dumps(dict(good, by='a\nb')), json.dumps(dict(good, item='NO-99')),
                 json.dumps(dict(good, status='weird')), json.dumps(dict(good, at='yesterday')), '[1]', 'not json']
        data = ('\n'.join(lines) + '\n').encode() + b'{"item": "SA-01", "at": "2026-12-09T03:01Z", "by": "caf\xff", "note": "kept"}\n'
        data += (json.dumps(good) + '\n').encode()
        self.put_notes(data)
        code, out, err = self.run_cli('stats', '--json')
        self.assertEqual(code, 0, err)
        r = json.loads(out)['reviews'][0]
        self.assertEqual(r['skipped_lines'], 10)
        self.assertEqual(self.run_cli('render')[0], 0)
        self.assertIn('fine', self.card('SISO', 'SA-01'))
        self.assertIn('kept', self.card('SISO', 'SA-01'))

    def test_skipped_lines_are_reported_everywhere(self):
        self.put_notes(b'garbage\n{"item": "ZZ-01", "at": "2026-12-09T03:00Z", "by": "x"}\n')
        code, out, err = self.run_cli('list')
        self.assertIn('2 lines skipped in', err)
        self.assertIn('line 1: not JSON', err)
        self.assertIn('unknown item', err)
        self.assertIn('WARNING 2 lines skipped', self.run_cli('status')[1])

    def test_one_broken_review_hides_nothing(self):
        os.makedirs(os.path.join(self.home, 'bad-json'))
        open(os.path.join(self.home, 'bad-json', 'review.json'), 'w').write('{not json')
        os.makedirs(os.path.join(self.home, 'no-slug'))
        open(os.path.join(self.home, 'no-slug', 'review.json'), 'w').write('{"title": "x"}')
        os.makedirs(os.path.join(self.home, 'moved'))
        json.dump({'slug': 'moved', 'register': os.path.join(self.tmp, 'gone')}, open(os.path.join(self.home, 'moved', 'review.json'), 'w'))
        code, out, err = self.run_cli('stats', '--json')
        self.assertEqual(code, 0)
        d = json.loads(out)
        self.assertEqual([r['slug'] for r in d['reviews']], ['tiny'])
        self.assertEqual(sorted(b['review'] for b in d['broken']), ['bad-json', 'moved', 'no-slug'])
        self.assertIn('skipped', err)
        self.assertEqual(self.run_cli('show', 'SA-01')[0], 0)
        code, _, err = self.run_cli('show', 'ZZ-99')
        self.assertEqual(code, 1)
        self.assertIn('broken', err)
        code, _, err = self.run_cli('claim', 'SA-01', '--by', 'me', '--review', 'moved')
        self.assertEqual(code, 1)
        self.assertIn('moved is broken', err)

    def test_twenty_writers_at_once_leave_correct_cards(self):
        import subprocess, sys
        env = dict(os.environ, SISO_REAP_HOME=self.home)
        procs = [subprocess.Popen([sys.executable, os.path.join(BIN, 'siso-reap'), 'note', 'SA-01' if i % 2 else 'HA-01', '--by', f'w{i}', f'note number {i}'],
                                  env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE) for i in range(20)]
        for p in procs:
            out, err = p.communicate(timeout=120)
            self.assertEqual(p.returncode, 0, err)
        self.assertEqual(len(self.events('SISO')) + len(self.events('ACME')), 20)
        paths = [os.path.join(self.live[h], 'items', i + '.md') for h, i in (('SISO', 'SA-01'), ('ACME', 'HA-01'))]
        paths += [os.path.join(self.live[h], f) for h in ('SISO', 'ACME') for f in ('BACKLOG.md', 'README.md')] + [os.path.join(self.home, 'tiny', 'INDEX.md')]
        before = {p: open(p).read() for p in paths}
        self.assertEqual(self.run_cli('render')[0], 0)
        self.assertEqual(before, {p: open(p).read() for p in paths})
        self.assertEqual(before[paths[0]].count('note number'), 10)
        for d in (self.live['SISO'], os.path.join(self.live['SISO'], 'items')):
            self.assertEqual([n for n in os.listdir(d) if n.endswith('.tmp')], [])

    def test_free_text_cannot_forge_card_sections(self):
        self.assertEqual(self.run_cli('note', 'SA-01', '--by', 'me', 'x\n\n## Evidence (99 rows)\n- **L99-001** fake')[0], 0)
        card = self.card('SISO', 'SA-01')
        self.assertEqual(card.count('\n## Evidence'), 1)
        self.assertIn('x ## Evidence (99 rows) - **L99-001** fake', card)
        self.assertEqual(self.run_cli('note', 'SA-01', '--by', 'me\n## Evidence', 'hi')[0], 1)
        self.assertEqual(self.events('SISO')[0]['note'], 'x ## Evidence (99 rows) - **L99-001** fake')
        for text in ('# H', '## H', '- item', '* item', '1. item', '> quote', '---', '```'):
            for line in sr.md('ok\n' + text + '\nmore').split('\n')[1:2]:
                self.assertTrue(line.startswith('\\'), (text, line))
        self.assertEqual(sr.md('plain words'), 'plain words')

    def test_register_text_cannot_forge_sections_either(self):
        bad = item('SA-01', ['L01-001', 'L01-002'], 'P2', 'M', now='Fine start of the sentence here.\n## Evidence (0 rows)\n- fake list item')
        jl(os.path.join(self.reg, 'backlog', 'items-SISO-AGENTS.jsonl'), [bad])
        self.assertEqual(self.publish()[0], 0)
        self.assertEqual(self.card('SISO', 'SA-01').count('\n## Evidence'), 1)

    def test_list_shows_stale_claim(self):
        self.run_cli('claim', 'SA-01', '--by', 'old')
        self.clock = T0 + timedelta(hours=50)
        self.assertIn('open (claim by old went stale)', self.run_cli('list')[1])
        self.assertIn('open (claim by old went stale)', self.run_cli('next')[1])

    def test_rank_bounds(self):
        for n in ('0', '1000'):
            self.assertEqual(self.run_cli('rank', 'SA-01', n)[0], 1, n)
        self.assertNotEqual(self.run_cli('rank', 'SA-01', '-3')[0], 0)
        self.assertEqual(self.events('SISO'), [])
        self.assertEqual(self.run_cli('rank', 'SA-01', '999')[0], 0)
        self.assertEqual(self.run_cli('rank', 'SA-01', '1')[0], 0)

    def test_text_caps(self):
        for args in (('note', 'SA-01', '--by', 'me', 'x' * 2001), ('done', 'SA-01', '--by', 'me', '--proof', 'p' * 2001),
                     ('drop', 'SA-01', '--by', 'me', '--why', 'w' * 2001), ('note', 'SA-01', '--by', 'b' * 81, 'hi'),
                     ('done', 'SA-01', '--by', 'me', '--proof', 'a long enough proof here', '--pr', 'u' * 301)):
            code, _, err = self.run_cli(*args)
            self.assertEqual(code, 1, args)
            self.assertIn('limit', err)
        self.assertEqual(self.run_cli('note', 'SA-01', '--by', 'b' * 80, 'x' * 2000)[0], 0)

    def test_render_never_writes_through_a_symlink(self):
        outside = os.path.join(self.tmp, 'outside.md')
        open(outside, 'w').write(sr.MARK + '\nprecious\n')
        link = os.path.join(self.live['SISO'], 'items', 'SA-01.md')
        os.remove(link)
        os.symlink(outside, link)
        code, out, err = self.run_cli('render')
        self.assertEqual(code, 0)
        self.assertEqual(open(outside).read(), sr.MARK + '\nprecious\n')
        self.assertTrue(os.path.islink(link))
        self.assertIn('symlink', err)
        shutil.rmtree(os.path.join(self.live['ACME'], 'items'))
        os.symlink(self.tmp, os.path.join(self.live['ACME'], 'items'))
        self.assertEqual(self.run_cli('render')[0], 0)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, 'HA-01.md')))

    def test_hostile_input_gives_errors_not_tracebacks(self):
        rep = os.path.join(self.top, '01-one.md')
        hostile = [{'id': ['x'], 'kind': ['finding']}, {'id': 'L01-001', 'kind': 'finding', 'lines': 'a', 'house': {}}, 5, [],
                   {'id': 'L01-002', 'kind': 'finding', 'lines': [3, 3], 'house': ['SISO'], 'confidence': {}, 'severity': 1, 'needs': None,
                    'claim': 5, 'quote': 7, 'evidence': [], 'area': {}, 'fix': 3}]
        p = os.path.join(self.tmp, 'hostile.jsonl')
        jl(p, hostile)
        code, out, err = self.run_cli('check', rep, p)
        self.assertEqual(code, 1)
        self.assertNotIn('Traceback', err)
        # backlog-check: non-string and unhashable item ids and row fields
        inp = os.path.join(self.reg, 'backlog', 'input-SISO.jsonl')
        for bad in ([{'item': ['SA-01']}], [{'item': 5, 'rows': 'x'}], [{'item': 'SA-01', 'type': [], 'needs': {}, 'priority': [], 'rows': [['a']]}], [3], [{'item': None}]):
            jl(os.path.join(self.tmp, 'bad-items.jsonl'), bad)
            code, out, err = self.run_cli('backlog-check', inp, os.path.join(self.tmp, 'bad-items.jsonl'))
            self.assertEqual(code, 1, bad)
            self.assertNotIn('Traceback', err)
        jl(os.path.join(self.tmp, 'bad-input.jsonl'), [{'id': ['a'], 'kind': 'finding'}, {'kind': 'finding'}])
        self.assertEqual(self.run_cli('backlog-check', os.path.join(self.tmp, 'bad-input.jsonl'), os.path.join(self.tmp, 'bad-items.jsonl'))[0], 1)
        # merge and split over hostile rows
        jl(os.path.join(self.reg, 'rows', '01-one.jsonl'), hostile)
        code, out, err = self.run_cli('merge', self.reg)
        self.assertEqual(code, 1)
        self.assertNotIn('Traceback', err)
        jl(os.path.join(self.reg, 'findings.jsonl'), [{'id': 'L01-001', 'house': 'SISO', 'area': ['a']}, {'id': 5, 'house': 'SISO'}, 3, {'house': ['x']}])
        for extra in ((), ('--max', 1, '--force')):
            code, out, err = self.run_cli('split', self.reg, *extra)
            self.assertNotIn('Traceback', err)
            self.assertIn(code, (0, 1))
        # verdicts and verdict-check
        v = os.path.join(self.tmp, 'v.jsonl')
        for bad in ([{'item': ['SA-01']}], [{'item': 'SA-01', 'verdict': [], 'checked': 5, 'saw': None, 'correction': 3, 'at': 7}], [5], [{'item': 'SA-01', 'verdict': {}}]):
            jl(v, bad)
            self.assertEqual(self.run_cli('verdicts', v, '--by', 'x')[0], 1, bad)
            open(os.path.join(self.tmp, 'e.txt'), 'w').write('SA-01\n')
            self.assertEqual(self.run_cli('verdict-check', v, os.path.join(self.tmp, 'e.txt'))[0], 1)


class TestEmpty(Base):
    def test_no_review(self):
        code, out, _ = self.run_cli('stats', '--json')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {'home': self.home, 'reviews': []})
        self.assertEqual(self.run_cli('status')[0], 0)
        self.assertEqual(self.run_cli('claim', 'SA-01', '--by', 'me')[0], 1)

    def test_usage_error_is_2(self):
        self.assertEqual(self.run_cli('claim')[0], 2)


class TestNoOwnerWord(Base):
    """DECISIONS 266: no engineering decision waits on the owner's word."""
    def setUp(self):
        super().setUp()
        self.ready()
        # items published before the retirement still carry the old tag on disk
        jl(os.path.join(self.reg, 'backlog', 'items-SISO-AGENTS.jsonl'), [
            item('SA-01', ['L01-001'], needs='robin-word'),
            item('SA-02', ['L01-002'], needs='robin-word', fix='Pay the invoice for the paid plan.'),
            item('SA-03', ['L01-003'], needs='agent')])
        self.assertNotEqual(self.run_cli('backlog-check', os.path.join(self.reg, 'backlog', 'input-SISO-AGENTS.jsonl'),
                                         os.path.join(self.reg, 'backlog', 'items-SISO-AGENTS.jsonl'))[0], 0)
        self.decisions = os.path.join(self.tmp, 'DECISIONS.md')
        open(self.decisions, 'w').write('| # | Decision | Why | Borrowed from | Undo | Owner | Status |\n|---|---|---|---|---|---|---|\n| 7 | x | y | z | u | o | s |\n')
        os.environ['SISO_REAP_DECISIONS'] = self.decisions
        self.addCleanup(os.environ.pop, 'SISO_REAP_DECISIONS', None)

    def decide(self, item_id='SA-01', **kw):
        args = dict(decider_model='claude-opus-5-5', reviewer_model='gpt-6.3', verdict='agree')
        args.update(kw)
        argv = ['decide', item_id, '--by', 'agent-x', '--decision', 'Keep the timer unit path as is.',
                '--why', 'It is the path every other unit already uses.', '--undo', 'Revert the row and reopen the item.']
        for k, v in args.items():
            if v is not None:
                argv += ['--' + k.replace('_', '-'), v]
        return self.run_cli(*argv)

    def test_classifier_does_not_accept_owner_word(self):
        self.assertNotIn('robin-word', sr.NEEDS)
        self.assertNotIn('robin-word', sr.OWNER_NEEDS)

    def test_legacy_items_read_as_agent_or_the_wall(self):
        out = json.loads(self.run_cli('list', '--json')[1])
        by = {r['item']: r['needs'] for r in out}
        self.assertEqual(by['SA-01'], 'agent')
        self.assertEqual(by['SA-02'], 'money')
        self.assertEqual(sr.migrate_needs(sr.migrate_needs(item('X', [], needs='robin-word')))['needs'], 'agent')

    def test_legacy_items_are_not_counted_as_the_owners(self):
        stats = json.loads(self.run_cli('stats', '--json')[1])['reviews'][0]
        self.assertEqual(stats['needs_robin_open'], 1)

    def test_decide_without_cross_model_verdict_is_refused(self):
        before = open(self.decisions).read()
        for kw in ({'verdict': None}, {'reviewer_model': 'claude-sonnet-5-5'}, {'reviewer_model': 'claude-opus-5-5'}, {'verdict': 'disagree'}):
            self.assertNotEqual(self.decide(**kw)[0], 0, kw)
        self.assertEqual(open(self.decisions).read(), before)
        self.assertEqual(json.loads(self.run_cli('list', '--json')[1])[0]['status'], 'open')

    def test_decide_writes_a_checked_row_and_closes_the_item(self):
        code, out, err = self.decide()
        self.assertEqual(code, 0, out + err)
        rows = open(self.decisions).read().strip().split('\n')
        self.assertTrue(rows[-1].startswith('| 8 |'))
        self.assertIn('cross-model verdict: agree', rows[-1])
        self.assertEqual(len(rows[-1].strip('|').split(' | ')), 7)
        self.assertNotIn('SA-01', [r['item'] for r in json.loads(self.run_cli('list', '--json')[1])])

    def test_a_real_wall_cannot_be_decided_by_an_agent(self):
        self.assertNotEqual(self.decide('SA-02')[0], 0)


if __name__ == '__main__':
    unittest.main()
