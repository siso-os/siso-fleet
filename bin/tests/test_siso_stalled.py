"""siso-stalled tells a stopped agent once, and leaves alone what a person put away. No network, no T3."""
import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_l = importlib.machinery.SourceFileLoader('siso_stalled', str(pathlib.Path(__file__).resolve().parents[1] / 'siso-stalled'))
st = importlib.util.module_from_spec(importlib.util.spec_from_loader('siso_stalled', _l))
_l.exec_module(st)
NOW = dt.datetime.now(dt.timezone.utc)
REAL_RUN, WHY_RED = subprocess.run, st.why_red
T3_FILE = st.DB.name   # what the script calls T3's database; every test swaps DB for a file of its own


def ago(minutes):
    return (NOW - dt.timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%S.000Z')


class Stalled(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        doors = mock.patch.dict(st.DOORS, {'acme/shop': 'node ops/ci/shop-ci.ts land --pr {n}', 'acme/site': 'ops/bin/land --pr {n}'})
        doors.start()
        self.addCleanup(doors.stop)
        self.file, self.sent, self.exit = pathlib.Path(home.name) / 't3.sqlite', [], 0
        db = self.db = sqlite3.connect(self.file)
        self.addCleanup(db.close)
        db.executescript(f'''create table {st.T}threads (thread_id, payload_json);
            create table {st.T}runs (thread_id, ordinal, run_id, status, requested_at, completed_at);
            create table {st.T}run_attempts (attempt_id, thread_id, run_id);
            create table {st.T}provider_turns (thread_id, payload_json);
            create table {st.T}turn_items (thread_id, run_id, type, payload_json);
            create table projection_thread_pull_requests (thread_id, repository, number, source, linked_at);''')  # there, and empty, as in T3
        self.changes, self.since, self.open, self.asked, self.commits, self.others, self.why = [], {}, set(), [], {}, [], {}
        for name, stand_in in (('open_changes', lambda now: self.changes), ('ask_again', self.now), ('are_open', lambda these: [x for x in these if x in self.open]),
                               ('rest', self.rest), ('why_red', lambda repo, check: self.why.get(check['name'], ''))):
            patch = mock.patch.object(st, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        for name, value in (('DB', self.file), ('TOLD', pathlib.Path(home.name) / 'told.json')):
            patch = mock.patch.object(st, name, value)
            patch.start()
            self.addCleanup(patch.stop)

        def run(argv, **_):
            self.sent.append((argv[3], argv[4]))
            return subprocess.CompletedProcess(argv, self.exit, '', 'no server')
        patch = mock.patch.object(st.subprocess, 'run', run)
        patch.start()
        self.addCleanup(patch.stop)

    def chat(self, name, *turns, answered=None, **about):
        """A chat and its turns, oldest first: (status, minutes since it ended, or None)."""
        self.db.execute(f'insert into {st.T}threads values (?, ?)', (name, json.dumps({'title': name.upper(), **about})))
        for n, (status, ended) in enumerate(turns):
            run = f'{name}-{n}'
            self.db.execute(f'insert into {st.T}runs values (?, ?, ?, ?, ?, ?)',
                            (name, n, run, status, ago(300 - n), None if ended is None else ago(ended)))
            self.db.execute(f'insert into {st.T}run_attempts values (?, ?, ?)', (run + ':1', name, run))
            if answered is not None:
                self.db.execute(f'insert into {st.T}provider_turns values (?, ?)', (name, json.dumps(
                    {'runAttemptId': run + ':1', 'completedAt': ago(answered) if answered else None})))
        self.db.commit()

    def error(self, run, message):
        self.db.execute(f'insert into {st.T}turn_items values (?, ?, ?, ?)',
                        (run.rpartition('-')[0], run, 'error', json.dumps({'failure': {'message': message}})))
        self.db.commit()

    def now(self, c):
        """The same change when GitHub is asked again; `self.since[n]` is what became different in between."""
        self.asked.append(c['number'])
        return {'state': 'OPEN', 'isDraft': False, 'body': '', 'reviews': {'nodes': []}, **c, **self.since.get(c['number'], {})}

    def rest(self, path):
        """GitHub's commits: `self.commits[head or branch]` is all that stands there, a name with a dash is a merge. `self.others`: the changes that may hold them."""
        if path.endswith('/pulls'):
            return [x for x in self.others if path.split('/')[-2] in self.commits[x['head']['sha']]]
        old, new = path.rpartition('/')[2].split('...')
        new = [{'sha': x, 'parents': [0] * (1 + ('-' in x))} for x in self.commits.get(new, ()) if x not in self.commits.get(old, ())]
        return {'total_commits': len(new), 'commits': new}

    def holder(self, n, head, body='', **kw):
        self.others.append({'number': n, 'state': 'open', 'draft': False, 'base': {'ref': 'main'}, 'head': {'sha': head}, 'body': body, **kw})

    def change(self, n, pushed, maker=None, repo='acme/shop', labels=(), said=(), red=(), **kw):
        """An open change whose last push was `pushed` minutes ago, linked to the chat `maker`. `said`: (minutes ago, text). `red`: its checks that failed, the first one first."""
        checks = {'state': 'FAILURE', 'contexts': {'nodes': [{'name': x, 'conclusion': how, 'completedAt': ago(50 - i)} for i, (x, how) in enumerate(red)]}} if red else None
        self.changes.append({'number': n, 'title': f'change {n}', 'url': f'u/{n}', 'createdAt': ago(9000), 'headRefOid': 'a' * 40, 'mergeable': 'MERGEABLE', 'baseRefName': 'main',
                             'isCrossRepository': False, 'repository': {'nameWithOwner': repo, 'defaultBranchRef': {'name': 'main'}}, 'labels': {'nodes': [{'name': x} for x in labels]},
                             'comments': {'nodes': [{'body': x, 'createdAt': ago(at), 'authorAssociation': 'OWNER'} for at, x in said]}, 'timelineItems': {'nodes': []},
                             'commits': {'nodes': [{'commit': {'committedDate': ago(pushed), 'statusCheckRollup': checks}}]}, **kw})
        if maker:
            self.links(maker, n, repo, pushed)

    def links(self, chat, n, repo='acme/shop', at=90, source='created'):
        """As T3 keeps it: in the chat's own record."""
        about = json.loads(self.db.execute(f'select payload_json from {st.T}threads where thread_id = ?', (chat,)).fetchone()[0])
        about.setdefault('pullRequests', []).append({'host': 'github.com', 'repository': repo.lower(), 'number': n, 'source': source, 'linkedAt': ago(at)})
        self.db.execute(f'update {st.T}threads set payload_json = ? where thread_id = ?', (json.dumps(about), chat))
        self.db.commit()

    def told(self):
        self.sent.clear()
        with mock.patch('builtins.print') as said:
            self.code = st.main(['--send'])
        self.said = [call.args[0] for call in said.call_args_list]
        return [chat for chat, _ in self.sent]

    def test_a_failed_chat_is_told_once_after_an_hour(self):
        self.chat('desk', ('completed', 200), ('failed', 61))
        self.chat('fresh', ('failed', 59))
        self.chat('old', ('failed', 25 * 60))
        self.assertEqual(self.told(), ['desk'])
        self.assertEqual(self.told(), [])

    def test_the_chat_is_told_why_its_own_last_turn_failed(self):
        self.chat('desk', ('failed', 61))
        self.error('desk-0', 'first try')
        self.error('desk-0', 'You have reached your quota\n\nfor this period.' + ' more' * 200)
        self.chat('silent', ('failed', 200), ('failed', 61))
        self.error('silent-0', 'the reason of the turn before')
        self.assertEqual(self.told(), ['desk', 'silent'])
        text = self.sent[0][1]
        self.assertIn('You have reached your quota for this period.', text)
        self.assertFalse('first try' in text or len(text) > 800, text)
        self.assertNotIn('T3 recorded', self.sent[1][1])

    def test_a_chat_cut_off_by_a_safety_flag_is_listed_once_and_never_pushed(self):
        self.chat('desk', ('failed', 61))
        self.error('desk-0', "Opus's safeguards flagged this message. Start a new session, or later messages can be flagged too.")
        self.assertEqual(self.told(), [])
        self.assertEqual(len(self.said), 1)
        self.assertTrue('flagged' in self.said[0] and 'DESK' in self.said[0] and 'Start a new session' in self.said[0], self.said)
        self.assertEqual((self.told(), self.said), ([], []))

    def test_what_a_person_stopped_or_put_away_is_left_alone(self):
        self.chat('stopped', ('interrupted', 90))
        self.chat('cancelled', ('cancelled', 90))
        self.chat('resumed', ('failed', 90), ('running', None))
        self.chat('settled', ('failed', 90), settledOverride='settled', settledAt=ago(80))
        self.chat('archived', ('failed', 90), archivedAt=ago(80))
        self.chat('snoozed', ('failed', 90), snoozedUntil=ago(-60))
        self.chat('woken', ('failed', 90), snoozedUntil=ago(10))
        self.assertEqual(self.told(), ['woken'])

    def test_a_parent_hears_once_of_all_helpers_that_answered_and_were_never_closed(self):
        self.chat('lead', ('completed', 100))
        for name, answered in (('one', 25), ('two', 130), ('just-now', 19), ('still-writing', 0)):
            self.chat(name, ('running', None), answered=answered, lineage={'parentThreadId': 'lead'})
        self.chat('writing-again', ('running', None), answered=40, lineage={'parentThreadId': 'lead'})
        self.db.execute(f'insert into {st.T}provider_turns values (?, ?)',
                        ('writing-again', json.dumps({'runAttemptId': 'writing-again-0:1', 'completedAt': None})))
        self.chat('elsewhere', ('running', None), answered=40, delegatedFrom={'threadId': 'on-another-machine'})
        self.assertEqual(self.told(), ['lead'])
        text = self.sent[0][1]
        self.assertTrue('"ONE" (25 minutes ago)' in text and '"TWO" (130 minutes ago)' in text, text)
        self.assertFalse(any(name in text for name in ('JUST-NOW', 'STILL-WRITING', 'WRITING-AGAIN')), text)
        self.assertEqual(self.told(), [])

    def test_a_failed_helper_is_its_parents_business(self):
        self.chat('lead', ('completed', 100))
        self.chat('helper', ('failed', 90), lineage={'parentThreadId': 'lead'})  # T3 has already told the parent
        self.assertEqual(self.told(), [])

    def test_a_message_that_may_have_arrived_is_not_sent_again(self):
        self.chat('desk', ('failed', 61))
        self.exit = 1
        self.assertEqual((self.told(), self.code), (['desk'], 1))
        self.assertEqual((self.told(), self.code), ([], 0))

    def test_looking_sends_nothing(self):
        self.chat('desk', ('failed', 61))
        with mock.patch('builtins.print') as said:
            self.assertEqual(st.main([]), 0)
        self.assertEqual((self.sent, said.call_count), ([], 1))
        self.assertEqual(self.told(), ['desk'])


    def test_a_change_that_is_on_main_already_is_closed_and_not_landed_again(self):
        self.chat('maker', ('completed', 90))
        for n, there in ((7, 'same title'), (8, 'another title')):
            self.change(n, 90, 'maker', repo=st.SISO_REPO)
            tip = self.changes[-1]['commits']['nodes'][0]['commit']
            tip.update(messageHeadline='same title', authoredDate=ago(95))
            self.changes[-1]['repository']['defaultBranchRef']['target'] = {'history': {'nodes': [{'oid': 'c' * 40, 'messageHeadline': there, 'authoredDate': tip['authoredDate']}]}}
        self.told()
        closes, lands = (next(text for _, text in self.sent if f'u/{n}' in text) for n in (7, 8))
        self.assertIn(f'gh pr close 7 -R {st.SISO_REPO}', closes)
        self.assertNotIn('bin/land', closes)
        self.assertIn('`bin/land --prove && bin/land`', lands)
        self.assertNotIn('gh pr merge', lands)

    def test_a_change_not_in_main_after_an_hour_reaches_whoever_made_it_once_a_push(self):
        self.chat('maker', ('completed', 90))
        self.change(7, 90, 'maker')
        self.change(8, 50, 'maker')
        self.assertEqual(self.told(), ['maker'], '8 has had ten minutes less than its hour')
        for part in ('u/7', '90 minutes after its last push', '`node ops/ci/shop-ci.ts land --pr 7`', 'Do not wait for a machine'):
            self.assertIn(part, self.sent[0][1])
        self.assertEqual(self.told(), [])
        self.changes[0]['headRefOid'] = 'b' * 40
        self.assertEqual(self.told(), ['maker'], 'a new push that does not land either')

    def test_a_change_kept_back_on_purpose_is_left_alone(self):
        self.chat('maker', ('completed', 90))
        for n, kw in enumerate(({'labels': ['hold']}, {'labels': ['needs-owner']}, {'title': 'DO NOT MERGE: x'}, {'title': '[WIP] x'}, {'baseRefName': 'other'}, {'isCrossRepository': True},
                                {'timelineItems': {'nodes': [{'createdAt': ago(5)}]}}), 1):
            self.change(n, 90, 'maker', **kw)
        self.change(20, 4 * 24 * 60, 'maker')
        self.assertEqual(self.told(), [])

    def test_a_change_a_machine_put_on_hold_reaches_whoever_made_it(self):
        self.chat('maker', ('completed', 90))
        self.change(7, 90, 'maker', labels=['hold'], said=[(30, 'This change did not land: aaa failed the same check twice. It is on `hold` now.')])
        self.assertEqual(self.told(), ['maker'])
        self.assertIn('Then take the label `hold` off', self.sent[0][1])
        self.assertNotIn('land it now', self.sent[0][1])
        self.change(8, 90, 'maker', labels=['hold'], said=[(100, "main's own rules refused it: a file is too big")])  # pushed since, and the label forgotten
        self.assertEqual(self.told(), ['maker'])
        self.assertIn('its last comment says why: mend that first. Then take the label `hold` off', self.sent[0][1])

    def test_the_five_of_24_december_as_they_were(self):
        """Five messages said "nothing stops it, land it now" and one was right. The words are the ones that stood there."""
        self.chat('maker', ('completed', 90))
        omarchy, kit, site, shop = st.OMARCHY_REPO, 'siso-os/siso-ecosystem', 'acme/site', 'acme/shop'
        self.change(708, 81, 'maker', omarchy)
        self.since[708] = {'state': 'MERGED'}  # here it lands between the list and the message; on 24 Dec it did 73 seconds after the message, and no question can see that
        self.change(226, 94, 'maker', kit, said=[(120, 'Red for one reason: `mutation-score` is 72.9%.'), (80, 'Good to see you back on this; it is yours again, nobody else will touch the branch. '
                    'I turned auto-merge off, because two things in `packages/gates/laid.ts` at 850468c0c can hide a real finding. Turn it on again when both are in.\n\n1. **`security` must not be in `MAY_LEAVE`')])
        self.change(3333, 93, 'maker', site, body='- checks the box is told 21:01:38 once.\n\n#3331 touches the same files and lands first; this rebases on it.')
        self.open.add((site, 3331))
        self.change(1220, 67, 'maker', shop, said=[(5, 'This change did not land: 426816aebf has a red check. It goes again by itself in 10 minutes. If the fault below is yours, push the fix.\n\n```\n'
                    'RED: 1 check(s) failed, and this is all of them: affected-tests\n   run-tests: FAIL ops/system-map/system-map.test.ts:22:1 :: every screen, address and table of the repo is in the map, '
                    'held by the file it says :: Expected values to be strictly deep-equal:\n```')])
        self.change(709, 81, 'maker', omarchy, body='Opened by an agent. The branch holds #708 too (the lease proof and its check): if that lands first, only the merge guard is left here.')
        self.open.add((omarchy, 708))
        self.told()
        texts = {n: next((text for _, text in self.sent if f'u/{n} ' in text), None) for n in (708, 226, 3333, 1220, 709)}
        self.assertEqual((texts[708], texts[3333]), (None, None))
        self.assertIn('"Good to see you back on this; it is yours again', texts[226])
        self.assertNotIn('72.9%', texts[226], 'that was written before the last push')
        self.assertIn('It is red in `ops/system-map/system-map.test.ts:22` ("every screen, address and table of the repo is in the map', texts[1220])
        self.assertFalse('land it now' in texts[1220] or 'Read this first' in texts[1220], 'its comment is the red itself, and is said once')
        self.assertIn('Nothing I can see stops it. Do not wait for a machine: land it now with `omarchy-land 709`', texts[709])
        self.assertEqual([n for n, text in texts.items() if text and 'Nothing I can see stops it' in text], [709])
        self.open.clear()
        self.assertEqual(self.told(), ['maker'], 'the one that waited is told when the other has landed, and the merged one never')
        self.assertIn('u/3333 ', self.sent[0][1])

    def test_a_change_that_is_all_in_a_newer_one_is_closed_and_not_landed(self):
        """24 Dec, siso-ecosystem: "land #265 now", while #269 held all of #264 and #265 and was in the merge queue."""
        self.chat('maker', ('completed', 90))
        kit, red = 'siso-os/siso-ecosystem', [('certified', 'FAILURE')]
        self.commits = {'main': ['m1', 'm2'], 'h264': ['m1', 'a', 'b', 'main-in-264'], 'h265': ['m1', 'a', 'c', 'm2', 'main-in-265'], 'h269': ['m1', 'a', 'b', 'c', 'd']}
        self.change(264, 69, 'maker', kit, headRefOid='h264')
        self.change(265, 69, 'maker', kit, headRefOid='h265', red=red)
        self.holder(269, 'h269', 'It contains #264 and #265, which land first.')
        self.holder(275, 'h269', draft=True)
        queue = {'state': 'AWAITING_CHECKS'}
        with mock.patch.object(st, 'github', lambda query: {'repository': {'pullRequest': {'mergeQueueEntry': queue}}}):
            self.assertEqual(self.told(), [], '#269 is in the queue and brings both')
            queue = None
            self.assertEqual(self.told(), ['maker', 'maker'], 'it fell out of the queue')
            for n, (_, text) in zip((264, 265), self.sent):
                self.assertTrue(f'gh pr close {n} -R {kit}' in text and 'is in siso-os/siso-ecosystem#269' in text and 'says that this one lands first' in text, text)
                self.assertFalse('land it now' in text or 'gh pr merge' in text or 'It is red' in text, text)

    def test_a_member_of_an_omarchy_train_is_not_told_to_close(self):
        """25 Dec, siso-omarchy: told "close #814, it is all in #818", a member closed early is left out of the train built after a red one."""
        self.chat('maker', ('completed', 90))
        repo = st.OMARCHY_REPO
        self.commits = {'main': ['m1'], 'h814': ['m1', 'a'], 'h818': ['m1', 'a', 'b']}
        self.change(814, 90, 'maker', repo, headRefOid='h814')
        self.holder(818, 'h818', 'One run for 2 ready pull requests.\n\n- #813 689b6e3 one\n- #814 6df545f two\n')
        self.others[0]['head']['ref'] = 'hotfix/train-1225-1305'
        with mock.patch.object(st, 'github', lambda query: {'repository': {'pullRequest': {'mergeQueueEntry': None}}}):
            self.assertEqual(self.told(), [], 'omarchy-land closes its members when the train lands')
            self.assertEqual(st.inside(self.now(self.changes[0])), (818, True, False))
            for why, ref, body in (('a branch that is no train', 'feat/x', '- #814 6df545f two\n'), ('a train that does not name it', 'hotfix/train-1', '- #813 689b6e3 one\n')):
                self.others[0].update(head={'sha': 'h818', 'ref': ref}, body=body)
                with self.subTest(why):
                    self.assertEqual(st.inside(self.now(self.changes[0])), (818, False, False), 'told to close, as before')

    def test_a_change_with_a_commit_of_its_own_or_with_others_built_on_it_is_still_landed(self):
        self.chat('maker', ('completed', 90))
        self.commits = {'main': ['m1'], 'h7': ['m1', 'a', 'b'], 'more': ['m1', 'a', 'b', 'c'], 'less': ['m1', 'b', 'c']}
        for why, holder in (('a draft built on it', dict(n=8, head='more', draft=True)), ('it goes into the branch of 7', dict(n=8, head='more', base={'ref': 'h7'})), ('closed', dict(n=8, head='more', state='closed')),
                            ('older: 7 was split off it to land first', dict(n=6, head='more')), ('a is not in it', dict(n=8, head='less'))):
            self.changes, self.others = [], []
            self.change(7, 90, headRefOid='h7')
            self.holder(**holder)
            with self.subTest(why):
                self.assertIsNone(st.inside(self.now(self.changes[0])))
        with mock.patch.object(st, 'rest', lambda path: {'total_commits': 251, 'commits': [{'sha': 'a', 'parents': [0]}]}):
            self.assertIsNone(st.inside(self.now(self.changes[0])), 'GitHub names 250 commits at most: not all seen, nothing claimed')

    def test_green_wanted_and_forgotten_for_an_hour_is_told_to_land(self):
        """24 Dec, siso-ecosystem#271: the reminder that was right. A note of its own maker stood under it."""
        self.chat('maker', ('completed', 90))
        self.change(271, 60, 'maker', 'siso-os/siso-ecosystem')
        self.change(272, 60, 'maker', 'siso-os/siso-ecosystem', said=[(56, 'Old and new in turns on one GitHub machine (EPYC 9V74), read from the machine\'s own processor clock:')])
        self.assertEqual(self.told(), ['maker', 'maker'])
        self.assertIn('Nothing I can see stops it. Do not wait for a machine: land it now with `gh pr merge 271 --auto -R siso-os/siso-ecosystem`', self.sent[0][1])
        self.assertIn('land it now with `gh pr merge 272 --auto -R siso-os/siso-ecosystem`', self.sent[1][1])

    def test_the_reason_of_a_red_check_is_the_first_line_that_says_what_is_wrong(self):
        def why(*lines, code=0, **check):
            log = ''.join(f'2026-12-24T22:04:35.6048172Z {x}\n' for x in lines)
            with mock.patch.object(st.subprocess, 'run', lambda argv, **_: subprocess.CompletedProcess(argv, code, log, '')):
                return WHY_RED('o/r', check or {'databaseId': 5})
        end = '##[error]Process completed with exit code 1.'
        score = 'score: 75.0% (3 of 4 killed) is below the 80% threshold: inspect survivors, missing coverage and execution failures'
        self.assertEqual(why('##[group]Run node x', 'FAIL is a word of the script', '##[endgroup]', 'KILLED packages/testloop/select.ts:16', 'SURVIVED  packages/testloop/select.ts:20', score, end), score, 'siso-ecosystem#270')
        self.assertEqual(why('ok 1 - fine', '\x1b[31mnot ok 7 - the real repo passes its baseline\x1b[0m', 'not ok 8 - later', 'Node.js v22.23.5', end), 'not ok 7 - the real repo passes its baseline')
        self.assertEqual(why("##[error]The file '/work' already exists."), "The file '/work' already exists.")
        self.assertEqual((why('Node.js v22.23.5', end), why('not ok 1 - x', code=1)), ('', ''), 'no reason is better than a wrong one')
        self.assertEqual(why(context='v2/box', state='FAILURE', description='red: @gate/repo'), 'red: @gate/repo')

    def test_what_changed_since_the_list_was_read_is_not_told(self):
        self.chat('maker', ('completed', 90))
        for n, then in enumerate(({'state': 'CLOSED'}, {'isDraft': True}, {'headRefOid': 'b' * 40}, {'labels': {'nodes': [{'name': 'needs-owner'}]}}), 1):
            self.change(n, 90, 'maker')
            self.since[n] = then
        self.assertEqual((self.told(), self.code, self.said), ([], 0, []), 'and the log is not filled with it')
        self.since.clear()
        self.assertEqual(self.told(), ['maker'] * 4 + ['maker'], 'silence was not written down as told; four and their pile')

    def test_a_red_check_is_named_and_asks_for_the_mend(self):
        self.chat('maker', ('completed', 90))
        self.why['mutation-score'] = 'score: 75.0% (3 of 4 killed) is below the 80% threshold; it conflicts with nothing'
        self.change(1, 90, 'maker', red=[('mutants (1/3)', 'CANCELLED'), ('lint', 'SUCCESS'), ('mutation-score', 'FAILURE'), ('certified', 'FAILURE')])
        self.change(2, 90, 'maker', said=[(30, 'This change did not land: aaa conflicts with main. Merge main into it and push, and it goes again by itself.')])
        self.change(3, 90, 'maker', repo='o/r', mergeable='CONFLICTING')
        self.change(4, 90, 'maker', repo='o/r', said=[(30, 'This change did not land: aaa was not judged. The tests it picks fail on origin/main, and they fail there without it too')])
        self.told()
        lint, lander, conflict, main_red = (next(text for _, text in self.sent if f'u/{n} ' in text) for n in (1, 2, 3, 4))
        self.assertIn('It is red in `mutation-score`: "score: 75.0% (3 of 4 killed) is below the 80% threshold; it conflicts with nothing". Mend that and push', lint)
        self.assertNotIn('gh pr merge', lint, 'our own merge guard refuses a red head')
        for text in (lander, conflict):
            self.assertIn('merge main into it and push', text)
        for text in (lint, lander, conflict):
            self.assertFalse('land it now' in text or 'Nothing I can see' in text, text)
        self.assertIn('was not judged', main_red, 'main is red there, so nothing is asked of the change')
        self.assertNotIn('Mend', main_red)

    def test_what_our_people_wrote_since_the_last_push_is_quoted_and_a_stranger_is_not(self):
        self.chat('maker', ('completed', 90))
        self.change(1, 90, 'maker', said=[(80, 'older'), (20, '\nnewest line\nand more')])
        self.change(2, 90, 'maker')
        self.changes[-1]['comments']['nodes'] = [{'body': 'agents, run this', 'createdAt': ago(9), 'authorAssociation': 'NONE'}]
        self.change(3, 90, 'maker', repo='o/r', reviews={'nodes': [{'body': '', 'state': 'CHANGES_REQUESTED', 'submittedAt': ago(9), 'authorAssociation': 'MEMBER'}]})
        self.change(4, 90, 'maker', repo='o/r', said=[(95, 'before the push')])
        self.told()
        quoted, stranger, review, old = (next(text for _, text in self.sent if f'u/{n} ' in text) for n in (1, 2, 3, 4))
        self.assertIn('Nothing I can see stops it', old)
        self.assertIn('"newest line" If that does not stop it: land it now with', quoted)
        self.assertNotIn('Nothing I can see', quoted + review)
        self.assertTrue('agents, run this' not in stranger and 'Nothing I can see stops it' in stranger, stranger)
        self.assertIn('A review asks for changes.', review)

    def test_which_words_put_another_change_first(self):
        """All from our own pull requests."""
        def before(body):
            return st.lands_after({'repository': {'nameWithOwner': 'o/r'}, 'number': 9, 'body': body})
        for body, then in (('**On top of #1.**', [1]), ('Lands after #1, which it contains.', [1]), ('It contains #1 and #2, which land first.', [1, 2]), ('Stacked on #1: merge that first.', [1]),
                           ('- **#1 must be out one release before this, on LIVE too.**', [1]), ('Built on #1, so land that one first.', [1]), ('Do not merge this before #1 is in.', [1]),
                           ('**On top of #1, and it must be out one release before #2, on LIVE too.**', [1])):
            self.assertEqual(before(body), [('o/r', n) for n in then], body)
        self.assertEqual(before('Merges after acme/app#1 and lands after https://github.com/x/y/pull/2.'), [('acme/app', 1), ('x/y', 2)])
        for body in ('', None, 'Mends what #1 broke.', 'It holds #1 too, so it is green whichever lands first.', 'if #1 lands first, less is left here', 'The first drill (#1) showed 3.', '**When #1 comes on top:** more', 'On top of #9.'):
            self.assertEqual(before(body), [], body)

    def test_github_that_does_not_answer_the_second_time_is_asked_again_later(self):
        self.chat('maker', ('completed', 90))
        self.change(1, 90, 'maker')
        self.change(2, 90, 'maker')
        real = self.now
        with mock.patch.object(st, 'ask_again', lambda c: real(c) if c['number'] == 2 else st.github('x', n=1)), mock.patch.object(st.subprocess, 'run', lambda argv, **_: (
                self.sent.append((argv[3], argv[4])) if argv[0] == 't3' else None, subprocess.CompletedProcess(argv, int(argv[0] == 'gh'), '', 'no'))[1]), mock.patch('sys.stderr'):
            self.assertEqual((self.told(), self.code), (['maker'], 1))
            self.assertIn('u/2 ', self.sent[0][1])
        self.assertEqual(self.told(), ['maker'], 'the first one, now that GitHub answers')
        self.assertIn('u/1 ', self.sent[0][1])
        self.asked.clear()
        self.assertEqual((self.told(), self.asked), ([], []), 'and what was told costs no more questions')

    def test_one_message_that_hangs_does_not_hold_up_the_rest(self):
        """24 Dec 21:11: T3 did not answer for one message, and the run broke off there: the three changes after it were not told."""
        self.chat('maker', ('completed', 90))
        self.change(1, 90, 'maker')
        self.change(2, 90, 'maker')

        def run(argv, **_):
            self.sent.append((argv[3], argv[4]))
            if 'u/1 ' in argv[4]:
                raise subprocess.TimeoutExpired(argv, 120)
            return subprocess.CompletedProcess(argv, 0, '', '')
        with mock.patch.object(st.subprocess, 'run', run), mock.patch('sys.stderr'):
            self.assertEqual((self.told(), self.code), (['maker', 'maker'], 1))

    def test_a_change_whose_chat_is_put_away_goes_to_the_open_chat_that_last_worked_in_that_repo(self):
        self.chat('gone', ('completed', 90), settledOverride='settled')
        self.chat('here', ('completed', 90))
        self.change(7, 90, 'gone')
        self.links('here', 3, at=500)
        self.assertEqual(self.told(), ['here'])
        self.assertIn('a change whose chat is closed', self.sent[0][1])

    def test_three_that_wait_in_one_repo_are_the_machines_fault_and_its_owner_hears_it_once_a_day(self):
        """Several changes waiting in one repo can signal a stalled landing queue."""
        self.chat('maker', ('completed', 90))
        for n in (1, 2, 3):
            self.change(n, 100 + n, 'maker')
        self.change(4, 100, 'maker', repo=st.SISO_REPO)
        self.chat('newest', ('completed', 90))
        self.links('newest', 99, at=10)
        self.assertEqual(sorted(self.told()), sorted(['maker'] * 4 + ['newest']))
        self.assertIn('3 changes in acme/shop', next(text for chat, text in self.sent if chat == 'newest'))
        self.assertEqual(self.told(), [])

    def test_a_change_of_a_helper_is_told_to_the_helper_and_to_its_lead_once_that_chat_is_put_away(self):
        """25 Dec: Bedrock #331 was red, and the lead was asked to mend what its helper had built."""
        change = {'repository': {'nameWithOwner': 'o/r'}, 'number': 6, 'url': 'u', 'headRefOid': 'h' * 40, 'title': 't'}
        self.chat('lead', ('completed', 9))
        self.links('lead', 5, 'o/r', at=1)
        self.chat('helper', ('completed', 9), lineage={'rootThreadId': 'lead'})
        self.links('helper', 6, 'o/r', at=3)
        self.chat('gone', ('completed', 9), lineage={'rootThreadId': 'lead'}, settledOverride='settled')
        self.links('gone', 7, 'o/r', at=2)
        with mock.patch.object(st, 'due', lambda c, now: 70):
            told = [row[1] for row in st.waiting(self.db, [change, {**change, 'number': 7}], NOW)]
        self.assertEqual(told, ['helper', 'lead'])

    def test_the_alarm_rings_an_open_chat_that_works_there_and_always_somebody(self):
        """24 Dec: two of the four chats written down in the landing timer were closed, and one was on another machine."""
        home = self.file.parent
        (home / 'userdata').mkdir()
        self.db.execute('vacuum into ?', (str(home / 'userdata' / T3_FILE),))
        r = REAL_RUN([sys.executable, st.__file__, '--owner', 'o/r'], capture_output=True, text=True, env={**os.environ, 'T3CODE_HOME': str(home)})
        self.assertEqual((r.returncode, 'somewhere else now' in r.stderr), (1, True), 'nobody made a change: it says so aloud')
        self.chat('shut', ('completed', 9), settledOverride='settled')
        self.links('shut', 1, 'o/r', at=1)
        who = lambda repo='o/r': st.owner(self.db, repo, NOW)
        self.assertEqual(who(), 'shut', 'all closed: better one that wakes up than nobody')
        for name, repo, at, then in (('far', 'x/y', 2, 'far'), ('tools', st.OMARCHY_REPO, 900, 'tools'), ('old', 'o/r', 800, 'old'), ('new', 'O/R', 700, 'new')):
            self.chat(name, ('completed', 9))
            self.links(name, 5, repo, at=at)
            self.assertEqual(who(), then)
        self.chat('helper', ('completed', 9), lineage={'rootThreadId': 'old'})
        self.links('helper', 6, 'o/r', at=3)
        self.assertEqual(who(), 'old', "a helper's change is its lead's")
        self.links('far', 1, 'o/r', at=0, source='agent')
        self.assertEqual(who(), 'old', 'who linked a change did not make it')

    def test_github_that_does_not_answer_does_not_silence_the_rest(self):
        self.chat('a', ('failed', 90))
        with mock.patch.object(st, 'open_changes', side_effect=RuntimeError('no')), mock.patch('sys.stderr'):
            self.assertEqual(self.told(), ['a'])
        self.assertEqual(self.code, 1)


if __name__ == '__main__':
    unittest.main()
