"""bin/daily.py (Agent OS v2 step 2, INV-11): an input the morning page cannot read shows UNKNOWN with its age or why,
never zero or "none seen"; and the cost-per-clean-PR block renders pr-cost's --json, UNKNOWN cells included.
Fixture factory folder, no network, no model call: pulse, disks, corrections, fleet and pr-cost are stubbed."""
import importlib.util, json, os, shutil, tempfile, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('daily', os.path.join(os.path.dirname(HERE), 'daily.py'))
daily = importlib.util.module_from_spec(spec)
with mock.patch.dict(os.environ, SISO_OVERLAY=os.path.join(HERE, 'fixtures', 'overlay')):   # its own houses, not the fleet's
    spec.loader.exec_module(daily)

COST = {'not_read': "the Mini's transcripts and Gemini (unpriced); laptop seats only",
        'retired_from': 'factory/fleet.json `retired`',
        'houses': {'ACME': {'claude_active': {'v': 100.0, 'tag': 'MEASURED'}, 'claude_retired': {'v': 5.0, 'tag': 'MEASURED'}},
                   'SISO': {'claude_active': {'unknown': 'ledger missing at /x'},
                            'claude_retired': {'unknown': 'ledger missing at /x'}}},
        'rows': [{'label': 'ACME', 'house': 'ACME', 'merged': {'v': 21, 'tag': 'MEASURED'},
                  'clean': {'v': 20, 'tag': 'MEASURED'}, 'median_lines': {'v': 227, 'tag': 'MEASURED'},
                  'per_clean': {'v': 5.0, 'tag': 'MEASURED'}, 'per_clean_with_codex': {'v': 5.2, 'tag': 'PROXY'}},
                 {'label': 'SISO: siso', 'house': 'SISO', 'merged': {'v': 9, 'tag': 'MEASURED'},
                  'clean': {'v': 9, 'tag': 'MEASURED'}, 'median_lines': {'v': 51, 'tag': 'MEASURED'},
                  'per_clean': {'unknown': 'ledger missing at /x'},
                  'per_clean_with_codex': {'unknown': 'ledger missing at /x'}},
                 {'label': 'SISO: siso-omarchy', 'house': 'SISO', 'merged': {'v': 4, 'tag': 'MEASURED'},
                  'clean': {'unknown': 'not measured'}, 'median_lines': {'v': 8, 'tag': 'MEASURED'},
                  'per_clean': {'na': 'per house'}, 'per_clean_with_codex': {'na': 'per house'}}]}

OWNERS = [{'house': 'ACME', 'repo': 'o/acme', 'thread': 'h'}, {'house': 'Beta', 'repo': 'o/d', 'thread': 'd'}]
LAND = {'ACME': {'merged': 5, 'ready': 21, 'drafts': 20, 'idle_min': 130},
        'Beta': {'merged': 0, 'ready': 1, 'drafts': 0, 'idle_min': 0}}


class Page(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.dir, 'factory', 'lanes'))
        at = (daily.NOW - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        houses = {n: {'live': {}, 'releases': [], 'broke': [], 'not_live_yet': []} for n in ('ACME', 'Beta', 'SISO')}
        self.write('releases.json', {'measured_at': at, 'houses': houses})
        self.write('asks.json', {'measured_at': at, 'houses': {n: {'days': {}} for n in houses},
                                 'calls_to_agent_zero': {}})
        self.saved = {k: getattr(daily, k) for k in ('R', 'stopped_line', 'corrections_line',
                                                     'mini_disk_line', 'laptop_disk_line', 'down_line', 'access_line', 'red_merges_line', 'fleet_block', 'cost_block',
                                                     'landing_block', 'read_quota', 'backlog_line')}
        daily.R = self.dir
        self.saved['INTENT'] = daily.INTENT
        daily.INTENT = os.path.join(self.dir, 'intent.json')
        daily.read_quota = lambda: ([], 'agy not run in tests')
        daily.backlog_line = lambda: '- **Review backlog:** stub'   # the real one runs bin/siso-reap on the live backlog
        daily.stopped_line = lambda: '0 of 3 at 03:00Z'
        daily.corrections_line = lambda: '- corrections: stub'
        daily.mini_disk_line = daily.laptop_disk_line = daily.down_line = daily.access_line = daily.red_merges_line = lambda: []
        daily.fleet_block = lambda: ['## The fleet', '']
        cost = self.saved['cost_block']
        daily.cost_block = lambda: cost(get=lambda: COST)
        land = self.saved['landing_block']
        daily.landing_block = lambda: land(get=lambda o: LAND[o['house']], owners=OWNERS)

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(daily, k, v)
        shutil.rmtree(self.dir)

    def write(self, name, d):
        json.dump(d, open(os.path.join(self.dir, 'factory', name), 'w'), ensure_ascii=False)

    def intent(self, d, raw=None):
        open(daily.INTENT, 'w', encoding='utf-8').write(raw if raw is not None else json.dumps(d))

    def waits(self, md=None):
        md = md or daily.page()
        return md.split('## Waits on you')[1].split('\n## ')[0]

    def test_waits_lists_only_on_the_owner_with_cost_and_the_wider_count(self):
        self.intent({'waitingOnlyOnRobin': [{'id': 'DEC-3', 'type': 'physical', 'cost': '$0', 'ask': 'Tap **Enable**'},
                                            {'id': 'DEC-4', 'type': 'later', 'ask': 'Do not lift'}],
                     'waitingOnRobin': [{'id': 'DEC-3', 'title': 't'}, {'id': 'DEC-4', 'title': 'u'}, {'id': 'X', 'title': 'v'}]})
        w = self.waits()
        self.assertIn('- **DEC-3 · physical:** Tap Enable [$0]', w)
        self.assertIn('- **DEC-4 · later:** Do not lift\n', w)
        self.assertIn('3 wait on the wider list', w)
        self.assertNotIn('Nothing', w)

    def test_waits_falls_back_to_the_wider_list_alone(self):
        self.intent({'waitingOnRobin': [{'id': 'A', 'title': 'Pick a price'}]})
        w = self.waits()
        self.assertIn('- **A:** Pick a price', w)
        self.assertNotIn('on the wider list', w)

    def test_waits_says_nothing_only_when_read_and_empty(self):
        self.intent({'waitingOnlyOnRobin': [], 'waitingOnRobin': []})
        w = self.waits()
        self.assertIn('Nothing', w)
        self.assertNotIn('UNKNOWN', w)

    def test_waits_missing_file_is_unknown_and_names_the_file(self):
        w = self.waits()
        self.assertIn('UNKNOWN', w)
        self.assertIn(daily.INTENT, w)
        self.assertNotIn('Nothing (', w)

    def test_waits_malformed_file_is_unknown_not_nothing(self):
        for raw in ('{not json', '[]', '{"waitingOnlyOnRobin": "x"}', '{"other": 1}'):
            self.intent(None, raw)
            w = self.waits()
            self.assertIn('UNKNOWN', w, raw)
            self.assertIn(daily.INTENT, w, raw)
            self.assertNotIn('Nothing (', w, raw)

    def test_waits_keeps_the_lane_file_needs_beside_the_list(self):
        self.intent({'waitingOnlyOnRobin': [{'id': 'A', 'ask': 'x'}]})
        open(os.path.join(self.dir, 'factory', 'lanes', 'siso-x.md'), 'w').write('Next: n\nNeeds: Robin: sign this\n')
        w = self.waits()
        self.assertIn('- **A:** x', w)
        self.assertIn('**sign this** (siso-x, lane file)', w)

    def test_what_is_down_opens_the_overnight_block(self):
        daily.down_line = lambda: ['- **Down now:** stub']
        daily.access_line = lambda: ['- **Logins agents cannot use:** stub']
        self.assertIn('## Overnight\n\n- **Down now:** stub\n- **Logins agents cannot use:** stub\n', daily.page())

    def test_all_inputs_read_gives_no_unknown_in_the_house_blocks(self):
        md = daily.page()
        self.assertNotIn('UNKNOWN (releases.json', md)
        self.assertIn('- **Broke LIVE:** none seen.', md)
        self.assertIn("- **Calls sent to Agent Zero that were a lane's own:** 0 yesterday", md)

    def test_a_removed_input_says_unknown_not_none_or_zero(self):
        os.remove(os.path.join(self.dir, 'factory', 'releases.json'))
        os.remove(os.path.join(self.dir, 'factory', 'asks.json'))
        md = daily.page()
        self.assertIn('- **Reached LIVE:** UNKNOWN (releases.json missing).', md)
        self.assertIn('- **Broke LIVE:** UNKNOWN (releases.json missing).', md)
        self.assertIn('- **Merged, not LIVE yet:** UNKNOWN (releases.json missing).', md)
        self.assertIn('- **Asks that reached you:** UNKNOWN (asks.json missing).', md)
        self.assertIn("lane's own:** UNKNOWN (asks.json missing) yesterday", md)
        self.assertNotIn('none seen', md)
        self.assertNotIn('Reached LIVE:** 0', md)

    def test_ci_limiting_factor_line_per_house(self):
        at = (daily.NOW - timedelta(hours=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
        o = {'sampled': 40, 'limiting': "the biggest step is 'check apps/box/sites' at 28% of runner minutes",
             'wall_p50': 140.4, 'runs_per_landed': 1.8}
        self.write('ci-profile.json', {'measured_at': at, 'repos': {'example-org/app': {'2026-12-05': {}, '2026-12-06': o}}})
        md = daily.page()
        self.assertIn("- **CI's limiting factor:** the biggest step is 'check apps/box/sites' at 28% of runner minutes "
                      "(1.8 workflow runs per landed PR).", md)
        self.assertIn("- **CI's limiting factor:** UNKNOWN (ci-profile.json has no sisodias/siso).", md)

    def test_ci_limiting_factor_unknown_when_missing(self):
        md = daily.page()
        self.assertIn("- **CI's limiting factor:** UNKNOWN (ci-profile.json missing).", md)

    def test_a_stale_input_says_unknown_with_its_age(self):
        old = (daily.NOW - timedelta(hours=40)).strftime('%Y-%m-%dT%H:%M:%SZ')
        self.write('releases.json', {'measured_at': old, 'houses': {}})
        md = daily.page()
        self.assertIn('- **Reached LIVE:** UNKNOWN (releases.json is 40 h old).', md)

    def test_page_carries_the_ultra_line_unknown_when_agy_gave_nothing(self):
        self.assertIn('- **Ultra plan (Neon) left:** UNKNOWN (agy not run in tests).', daily.page())

    def test_cost_block_shows_tags_and_unknowns(self):
        md = daily.page()
        self.assertIn('## Cost per clean PR (7 days)', md)
        self.assertIn('- **ACME:** $5.00 MEASURED per clean PR (20 MEASURED clean of 21 MEASURED merged; active Claude '
                      '$100.00 MEASURED, retired $5.00 MEASURED); with Codex $5.20 PROXY; median 227 MEASURED lines.', md)
        self.assertIn('- **SISO: siso:** UNKNOWN (ledger missing at /x) per clean PR', md)
        self.assertIn('- **SISO: siso-omarchy:** 4 MEASURED merged, UNKNOWN (not measured) clean', md)

    def test_cost_block_when_pr_cost_cannot_run(self):
        def boom():
            raise OSError('no')
        self.assertIn('- UNKNOWN (pr-cost failed: OSError)', self.saved['cost_block'](get=boom))

    def test_landing_block_one_line_per_house_above_cost(self):
        md = daily.page()
        self.assertIn('- **ACME:** landed 5 in 24 h · 21 ready · 20 drafts · owner idle 2 h', md)
        self.assertIn('- **Beta:** landed 0 in 24 h · 1 ready · 0 drafts · owner busy', md)
        self.assertLess(md.index('## Landing (last 24 h)'), md.index('## Cost per clean PR'))

    def test_landing_block_unreadable_repo_is_unknown(self):
        def boom(o):
            raise RuntimeError('gh failed: HTTP 404')
        md = self.saved['landing_block'](get=boom, owners=OWNERS[:1])
        self.assertIn('- **ACME:** UNKNOWN (RuntimeError: gh failed: HTTP 404)', md)
        self.assertNotIn('landed', '\n'.join(md))


WK, H5 = daily.WEEK, 'Gemini Models / Five Hour Limit Remaining'
# `agy usage` on the laptop, 6 Dec 09:02Z
USAGE = ("Gemini Models\tWeekly Limit Remaining\t71%\t2026-12-12T21:52:38Z\n"
         "Gemini Models\tFive Hour Limit Remaining\t94%\t2026-12-06T13:38:05Z\n"
         "Claude and GPT models\tWeekly Limit Remaining\t0%\t2026-12-12T16:39:42Z\n"
         "Claude and GPT models\tFive Hour Limit Remaining\tdisabled\t\n")


def reading(at, wk, h5=90, resets='2026-12-12T21:52:38Z'):
    return {'at': at, 'limits': {WK: {'left': wk, 'resets': resets}, H5: {'left': h5, 'resets': '2026-12-06T13:38:05Z'}}}


class DownLine(unittest.TestCase):
    """The page is the only place a person sees keep-check since zero-wake went off on 15 Dec 2026."""

    def line(self, *items, raw=None):
        rows = [dict(kind=k, machine='mini', name=n, ok=ok, seen=seen, held=held) for k, n, ok, seen, held in items]
        return daily.down_line(read=lambda: raw if raw is not None else json.dumps({'items': rows}))

    def test_names_what_is_down_and_is_quiet_when_all_is_up(self):
        up, off = ('launchd', 'com.a', True, 'running', False), ('unit', 'b.timer', False, 'inactive', False)
        self.assertEqual(self.line(up), [])
        self.assertEqual(self.line(up, off), ['- **Down now:** 1 of 2 things people rely on: b.timer on the mini (inactive). '
                                              '`bin/keep-check` says who each one hurts.'])
        self.assertIn('state.json on the mini (90 min old)', self.line(('fresh', '~/x/state.json', False, '90 min old', False))[0])

    def test_off_on_purpose_is_quiet_and_found_on_is_not(self):
        self.assertEqual(self.line(('unit', 'c.timer', True, 'off, held', True)), [])
        self.assertIn('c.timer', self.line(('unit', 'c.timer', False, 'active while held', True))[0])

    def test_disk_space_has_its_own_line(self):
        self.assertEqual(self.line(('disk', 'Mini free disk', False, '11 GiB free', False)), [])

    def test_a_long_list_is_cut_and_counted(self):
        text = self.line(*[('unit', f'u{n}.timer', False, 'inactive', False) for n in range(9)])[0]
        self.assertIn('9 of 9', text)
        self.assertIn('u5.timer', text)
        self.assertNotIn('u6.timer', text)
        self.assertIn('and 3 more', text)

    def test_unread_is_said_never_left_out(self):
        self.assertIn('0 of 1 things people rely on: 1 not read', self.line(('launchd', 'com.a', None, 'no answer', False))[0])
        self.assertIn('could not look', self.line(raw='')[0])


class AccessLine(unittest.TestCase):
    def test_a_broken_login_is_named_and_working_ones_are_quiet(self):
        good = 'ok   github: works\n-    groq: no key on this machine\n'
        self.assertEqual(daily.access_line(read=lambda: good), [])
        self.assertEqual(daily.access_line(read=lambda: good + 'FAIL cloudflare: wrangler is not on this machine\n\n1 broken: cloudflare.'),
                         ['- **Logins agents cannot use:** cloudflare: wrangler is not on this machine. '
                          '`siso access <name>` shows how each should work.'])

    def test_no_answer_is_said_never_left_out(self):
        self.assertIn('could not look', daily.access_line(read=lambda: '')[0])


class RedMergesLine(unittest.TestCase):
    NOW = datetime(2026, 12, 22, 19, 0, tzinfo=timezone.utc)

    def line(self, **merges):
        def read(repo):
            return json.dumps({'merges': merges.get(repo.split('/')[1].replace('-', '_'), [])})
        return daily.red_merges_line(read=read, now=self.NOW)

    def merge(self, n, at='2026-12-22T12:00:00Z', failing=(), missing=()):
        return {'number': n, 'merged_at': at, 'failing': list(failing), 'missing': list(missing), 'red': bool(failing or missing)}

    def test_names_yesterdays_red_merges_only(self):
        self.assertEqual(self.line(siso=[self.merge(1)], acme=[self.merge(2, '2026-12-21T12:00:00Z', ['test'])]), [])
        self.assertEqual(self.line(siso=[self.merge(3, failing=['test'])], acme_v3=[self.merge(4, missing=['fast'])]),
                         ['- **Merged without a green check, last day:** siso 1 (#3); acme-v3 1 (#4). `factory audit-merges <repo>` says which check.'])
        self.assertIn('siso 6 (#1, #2, #3, #4 and 2 more)', self.line(siso=[self.merge(n, failing=['test']) for n in range(1, 7)])[0])

    def test_a_repo_it_cannot_read_is_said(self):
        text = daily.red_merges_line(read=lambda repo: '', now=self.NOW)[0]
        self.assertIn('could not read siso-omarchy, siso, siso-ecosystem, acme, acme-v3', text)


class UltraQuota(unittest.TestCase):
    """The Ultra plan line (designs/land-os/SPEC.md §5b): every Neon thread runs on it, and its 5-hour window ran dry
    on 6 Dec morning with no warning."""
    def test_parses_agy_usage_and_leaves_disabled_out(self):
        got = daily.parse_usage(USAGE)
        self.assertEqual(got[WK], {'left': 71, 'resets': '2026-12-12T21:52:38Z'})
        self.assertEqual(got['Claude and GPT models / Weekly Limit Remaining']['left'], 0)   # a real 0 stays 0
        self.assertNotIn('Claude and GPT models / Five Hour Limit Remaining', got)          # 'disabled' is not 0

    def test_pace_from_two_readings_of_one_window(self):
        # 10 points in 10 h, 60 left: 60 h to go
        self.assertEqual(daily.pace(reading('2026-12-06T00:00:00Z', 70), reading('2026-12-06T10:00:00Z', 60)), 60.0)

    def test_no_pace_across_a_reset_or_without_use(self):
        a = reading('2026-12-06T00:00:00Z', 20, resets='2026-12-06T05:00:00Z')
        self.assertIsNone(daily.pace(a, reading('2026-12-06T10:00:00Z', 90)))       # a new window, not a gain
        self.assertIsNone(daily.pace(reading('2026-12-06T00:00:00Z', 71), reading('2026-12-06T10:00:00Z', 71)))
        self.assertIsNone(daily.pace(None, reading('2026-12-06T10:00:00Z', 71)))

    def test_line_says_when_it_runs_dry_before_the_reset(self):
        rs = [reading('2026-12-05T21:52:38Z', 100), reading('2026-12-06T09:02:38Z', 71, 94)]
        line = daily.quota_line(rs, None)
        self.assertIn('weekly 71%, resets 12 Dec 21:52Z; 5-hour 94%', line)
        self.assertIn('runs dry 07 Dec', line)                      # 29 points in 11 h 10 min: about 27 h more
        self.assertIn('before it resets', line)

    def test_line_is_quiet_when_the_pace_lasts_the_week(self):
        rs = [reading('2026-12-06T00:00:00Z', 72), reading('2026-12-07T00:00:00Z', 71)]
        self.assertNotIn('runs dry', daily.quota_line(rs, None))

    def test_no_pace_from_readings_minutes_apart(self):
        # 6 Dec: 71% at 09:02Z and 70% at 09:08Z would say 'dry by 16:38Z'; 1% steps over 6 min are noise
        rs = [reading('2026-12-06T09:02:20Z', 71), reading('2026-12-06T09:08:20Z', 70)]
        self.assertNotIn('runs dry', daily.quota_line(rs, None))
        rs.insert(0, reading('2026-12-05T21:52:38Z', 100))           # an hour-old reading gives the pace
        self.assertIn('runs dry 07 Dec', daily.quota_line(rs, None))

    def test_unknown_not_zero_when_nothing_was_read(self):
        self.assertIn('UNKNOWN (agy usage showed no limits)', daily.quota_line([], 'agy usage showed no limits'))
        self.assertIn('UNKNOWN (no reading)', daily.quota_line([], None))

class Backlog(unittest.TestCase):
    """The review-backlog line (`siso-reap stats --json`): counts only, and UNKNOWN when it cannot be read."""
    REV = {'slug': 'r', 'title': 'The T3 database has no backup', 'items': 233, 'open': 226, 'claimed': 4, 'partly': 2,
           'done': 5, 'dropped': 1, 'open_by_priority': {'P1': 94, 'P2': 103}, 'needs_robin_open': 67,
           'next': [{'item': 'CR-01', 'title': 'The T3 database has no backup'}]}

    def test_counts_what_is_not_closed_and_what_needs_him(self):
        line = daily.backlog_line(get=lambda: {'reviews': [self.REV, dict(self.REV, items=10, done=3, dropped=2,
                                                                      open_by_priority={}, needs_robin_open=1)]})
        self.assertIn('232 findings open (94 top priority); 68 need you', line)
        self.assertNotIn('robin-word', line)
        self.assertNotIn('your word', line)

    def test_no_item_title_or_id_reaches_the_page(self):
        line = daily.backlog_line(get=lambda: {'reviews': [self.REV]})
        self.assertNotIn('database', line)
        self.assertNotIn('CR-01', line)

    def test_unreadable_is_unknown_never_left_out_or_zero(self):
        def boom():
            raise OSError('siso-reap: not found')
        for get in (boom, lambda: {}, lambda: {'reviews': [{'items': 'many', 'done': 0, 'dropped': 0, 'needs_robin_open': 0}]},
                    lambda: {'reviews': [dict(self.REV, needs_robin_open=None)]}, lambda: {'reviews': 'none'},
                    lambda: {'reviews': [dict(self.REV, done=500)]}):
            line = daily.backlog_line(get=get)
            self.assertIn('Review backlog: UNKNOWN', line, line)
            self.assertNotIn(' 0 findings', line)

    def test_none_published_and_broken_folders_are_said(self):
        self.assertEqual(daily.backlog_line(get=lambda: {'reviews': []}), '- Review backlog: no review is published.')
        line = daily.backlog_line(get=lambda: {'reviews': [self.REV], 'broken': [{'review': 'x', 'why': 'y'}]})
        self.assertIn('1 review folder could not be read', line)
        only_broken = daily.backlog_line(get=lambda: {'reviews': [], 'broken': [{'review': 'x'}, {'review': 'y'}]})
        self.assertIn('Review backlog: UNKNOWN** (2 review folders could not be read)', only_broken)
        self.assertNotIn('0 findings', only_broken)

    def test_the_real_tool_answers_in_the_shape_this_reads(self):
        home = tempfile.mkdtemp(prefix='daily-reap-')
        self.addCleanup(shutil.rmtree, home, True)
        self.addCleanup(os.environ.pop, 'SISO_REAP_HOME', None)
        os.environ['SISO_REAP_HOME'] = home
        self.assertEqual(daily.backlog_line(), '- Review backlog: no review is published.')


class DetachedNumbers(unittest.TestCase):
    def test_detached_metrics_survive_cleanup_and_failed_collection(self):
        from pathlib import Path
        from unittest.mock import patch
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            out = root / 'results'
            for name in ('bin', 'factory', 'tools'):
                (root/name).mkdir()
            collector = root / 'bin/factory'
            collector.write_text("#!/bin/sh\ncd \"$(dirname \"$0\")/..\"\necho '{\"result\":23}' > factory/releases.json\n")
            collector.chmod(0o700)
            (root / 'factory/releases.json').write_text('{"result":2}')
            def render(*_):
                return str(daily.read('releases.json')[0]['result'])
            with patch.object(daily, 'R', str(root)), patch.object(daily, 'git') as git:
                git.return_value.stdout = 'HEAD'
                opts = dict(out_dir=str(out), page_fn=render, timer_fn=lambda: {})
                self.assertEqual(daily.run_daily(['--no-publish'], **opts), 0)
                self.assertEqual((out/'daily-latest.md').read_text(), '23')
                self.assertEqual(daily.read('releases.json')[0]['result'], 2)
                original = root / 'factory/releases.json'
                victim = root / 'outside'
                original.rename(victim)
                original.symlink_to(victim)
                self.assertEqual(daily.run_daily(['--no-publish'], **opts), 1)
                self.assertEqual(daily.run_daily(['--no-publish','--no-measure'], **opts), 1)
                self.assertEqual(victim.read_text(), '{"result":2}')
                original.unlink()
                victim.rename(original)
                collector.write_text('#!/bin/sh\nexit 1\n')
                self.assertEqual(daily.run_daily(['--no-publish'], **opts), 1)
                self.assertEqual(daily.run_daily(['--no-publish','--no-measure'], **opts), 0)
                self.assertEqual((out/'daily-latest.md').read_text(), '23')
                self.assertEqual((out/'measurements.json').stat().st_mode & 0o077, 0)
                cached = out/'measurements.json'
                cached.rename(out/'original')
                cached.symlink_to('original')
                self.assertEqual(daily.run_daily(['--no-publish','--no-measure'], **opts), 1)
                self.assertEqual((out/'daily-latest.md').read_text(), '23')
                self.assertTrue(all(c.args[0] == 'rev-parse' for c in git.call_args_list))

    def test_closed_lanes_cannot_contribute_overnight_notes_or_tasks(self):
        from pathlib import Path
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as td, patch.object(daily, 'R', td):
            lanes = Path(td)/'factory/lanes'
            lanes.mkdir(parents=True)
            (lanes/'old.md').write_text('Status: closed yesterday\nNext: obsolete\nNight: outdated\n')
            (lanes/'current.md').write_text('Next: useful\nNight: current\n')
            self.assertEqual([r['lane'] for r in daily.lanes()], ['current'])

    def test_unreachable_owner_does_not_hide_measured_counts(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        merged = CompletedProcess([], 0, json.dumps([{}] * 4))
        opened = CompletedProcess([], 0, json.dumps([dict(isDraft=draft) for draft in (False, True, True)]))
        missing = CompletedProcess([], 1, "", "PRIVATE")
        with patch.object(daily.subprocess, "run", side_effect=[merged, opened, missing]):
            rows = daily.landing_block(owners=OWNERS[:1])
        self.assertNotIn("PRIVATE", str(rows))
        self.assertIn("landed 4 in 24 h · 1 ready · 2 drafts · owner status UNKNOWN", rows[2])
        annotated = dict(OWNERS[0], thread_status='deleted')
        with patch.object(daily.subprocess, "run", side_effect=[merged, opened, missing]):
            rows2 = daily.landing_block(owners=[annotated])
        self.assertIn("owner status UNKNOWN (deleted thread)", rows2[2])

    def test_outcome_receipt_written_and_verified_in_status_and_tamper_rejected(self):
        from pathlib import Path
        from unittest.mock import patch
        import contextlib, io
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            root = Path(td)
            out = root / 'results'
            (root / 'factory' / 'lanes').mkdir(parents=True)
            (root / 'factory' / 'lanes' / 'machines.md').write_text(
                'Status: closed 2 Dec\nNight: old line\n'
            )
            with patch.object(daily, 'R', str(root)), patch.object(daily, 'git') as git:
                git.return_value.stdout = 'HEAD'
                rc = daily.run_daily(
                    ['--no-measure', '--no-publish'],
                    out_dir=str(out),
                    page_fn=lambda *_: '## Landing (last 24 h)\n\n- **Beta:** landed 1 in 24 h · 0 ready · 0 drafts · owner status UNKNOWN (deleted thread)\n',
                    timer_fn=lambda: {'status': 'ok'},
                )
            self.assertEqual(rc, 0)
            st = json.loads((out / 'status.json').read_text())
            receipt = st['outcome_receipt']
            self.assertEqual(receipt['schema'], 'factory-outcome-receipt/1')
            self.assertEqual(receipt['checks']['night_line'], 'missing')
            self.assertEqual(receipt['checks']['beta_owner'], 'unknown')
            self.assertEqual(daily.verify_outcome_receipt(receipt), (True, 'ok'))
            self.assertFalse(daily.verify_outcome_receipt({**receipt, 'ok': False})[0])
            # Closed lane stale night line produces explicit diagnostic while preserving 'no night line'.
            with patch.object(daily, 'R', str(root)):
                stale = daily.closed_night_count()
                self.assertEqual(stale, 1)
                nlines = daily.night_lines(daily.lanes(), closed_stale=stale)
                self.assertIn('no night line', nlines[0])
                self.assertIn('1 closed lane', nlines[0])
                self.assertEqual(daily.night_lines([]), ['- no night line'])

    def test_cost_block_passes_active_root_fixed_twice_path_to_pr_cost(self):
        from unittest.mock import patch
        from subprocess import CompletedProcess
        with tempfile.TemporaryDirectory() as td, patch.object(daily, 'R', td):
            captured = {}
            def fake_run(argv, **kw):
                captured['argv'] = list(argv)
                return CompletedProcess(argv, 0, json.dumps({'rows': [], 'houses': {}, 'not_read': '', 'retired_from': ''}), '')
            with patch.object(daily.subprocess, 'run', side_effect=fake_run):
                daily.cost_block()
            self.assertEqual(
                captured['argv'][-2:],
                ['--fixed', os.path.join(td, 'factory', 'fixed-twice.json')],
            )

    def test_outcome_receipt_verifies_and_run_daily_restores_out_dir(self):
        from pathlib import Path
        from unittest.mock import patch
        import contextlib, io
        built = daily.build_outcome_receipt(
            day='2026-12-20',
            cutoff='2026-12-21T06:30:00Z',
            recorded_at='2026-12-21T06:49:00Z',
            stages={'measure': {'status': 'ok'}, 'render': {'status': 'ok'}, 'publish': {'status': 'ok'}},
            failed_stage=None,
            error=None,
        )
        self.assertEqual(daily.verify_outcome_receipt(built), (True, 'ok'))
        orig_out = daily.OUT_DIR
        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()), \
                patch.object(daily, 'R', td), patch.object(daily, 'git') as git:
            git.return_value.stdout = 'HEAD'
            out = Path(td) / 'results'
            daily.run_daily(['--no-measure', '--no-publish'], out_dir=str(out), page_fn=lambda *_: 'ok', timer_fn=lambda: {})
        self.assertEqual(daily.OUT_DIR, orig_out)

    @unittest.skipUnless(os.path.isdir(os.path.join(HERE, '..', '..', 'factory')), 'no factory/ in a public copy')
    def test_scheduled_transition_spec_is_prepared_not_activated(self):
        repo_root = os.path.dirname(os.path.dirname(HERE))
        from pathlib import Path
        spec_path, = Path(repo_root, 'factory', 'scheduled-transitions').glob('*-ome-libretranslate-helium.json')
        with open(spec_path, encoding='utf-8') as fh:
            spec = json.load(fh)
        self.assertFalse(spec['activated'])
        self.assertEqual(spec['status'], 'prepared_not_activated')
        self.assertRegex(spec['short_id'], r'^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$')   # the id stays in factory/
        self.assertEqual(spec['task_id'], 'scheduled-task:' + spec['short_id'])
        self.assertEqual(spec_path.name.split('-')[0], spec['short_id'].split('-')[0])
        self.assertEqual(spec['deadline_utc'], '2026-12-28T07:00:00.000Z')
        self.assertEqual(spec['current_model_selection']['model'], 'claude-opus-5-5')
        self.assertEqual(spec['target_model_selection']['model'], 'gemini-helium')
        self.assertEqual(spec['target_model_selection']['instanceId'], 'antigravityTrillions')


def messages(**groups):
    """200 labelled messages, oldest first, with this many corrections for each cause."""
    rows = [{'ts': f'2026-12-20T00:{i % 60:02d}:00Z', 'day': '2026-12-20', 'bucket': 'none', 'group': None, 'summary': ''} for i in range(200)]
    at = iter(range(200))
    for group, count in groups.items():
        for _ in range(count):
            rows[next(at)].update(bucket='A', group=group, summary=f'{group} case, token sk-{"a" * 20}')
    return rows


class RepeatedMistake(unittest.TestCase):
    """The morning count hands its biggest cause to an agent, one at a time."""
    def hand_on(self, rows, seen=()):
        calls = []

        def gh(*a):
            calls.append(a)
            return json.dumps(list(seen)) if a[1] == 'list' else 'https://github.com/sisodias/siso-omarchy/issues/9\n'
        return daily.hand_on_mistake(rows, gh), calls[1:]

    def issue(self, group, state='OPEN', closed=None):
        return {'number': 7, 'title': f'Repeated mistake: {daily.learn_score().GROUP_LABELS[group]}', 'state': state, 'closedAt': closed}

    def test_the_biggest_cause_becomes_one_issue_without_secrets(self):
        line, calls = self.hand_on(messages(asked_instead_of_acting=9, claimed_done_or_wrong_facts=20))
        self.assertIn('Claimed done when broken, or wrong facts, 20 of the last 200 messages', line)
        self.assertEqual([c[:2] for c in calls], [('issue', 'create')])
        text = calls[0][-1]
        self.assertIn('claimed_done_or_wrong_facts case', text)
        self.assertNotIn('sk-a', text)

    def test_an_open_one_gets_todays_count_and_no_second_one_opens(self):
        line, calls = self.hand_on(messages(asked_instead_of_acting=9, claimed_done_or_wrong_facts=20), [self.issue('asked_instead_of_acting')])
        self.assertIn('9 of the last 200 messages (siso-omarchy #7)', line)
        self.assertEqual([c[:3] for c in calls], [('issue', 'edit', '7')])

    def test_a_cause_just_fixed_gives_way_to_the_next(self):
        day = daily.NOW.strftime('%Y-%m-%dT00:00:00Z')
        rows = messages(asked_instead_of_acting=9, claimed_done_or_wrong_facts=20)
        line, _ = self.hand_on(rows, [self.issue('claimed_done_or_wrong_facts', 'CLOSED', day)])
        self.assertIn('Asked instead of just doing it, 9 of', line)

    def test_says_nothing_or_unknown_plainly(self):
        self.assertIn('nothing, no cause came up five times', self.hand_on(messages(asked_instead_of_acting=4))[0])
        self.assertIn('too few messages', self.hand_on(messages()[:20])[0])
        self.assertIn('unknown', daily.hand_on_mistake(messages(asked_instead_of_acting=9), lambda *a: 1 / 0))

    def test_the_score_is_found_while_a_run_measures_in_a_copy(self):
        # 22 Dec: the copy holds bin, factory and tools; the score had moved to kit/, so every morning would have said "not counted"
        with tempfile.TemporaryDirectory() as td:
            saved, daily.R = daily.R, td
            try:
                self.assertNotIn('failed', daily.corrections_line(run=False))
            finally:
                daily.R = saved


if __name__ == '__main__':
    unittest.main()
