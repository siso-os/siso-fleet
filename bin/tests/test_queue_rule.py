"""Tests for bin/siso-queue-rule. Run: python3 -m unittest discover -s bin/tests -p 'test_queue_rule.py'. No network: `gh` is a pretend one."""
import contextlib, copy, importlib.machinery, importlib.util, io, json, os, subprocess, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader('siso_queue_rule', os.path.join(HERE, '..', 'siso-queue-rule'))
_s = importlib.util.spec_from_loader('siso_queue_rule', _l)
qr = importlib.util.module_from_spec(_s)
_l.exec_module(qr)


def ruleset(name, strategy='ALLGREEN', app=None, minutes=30):
    checks = [{'context': c, **({'integration_id': app} if app else {})} for c in ('fast', 'certified')]
    return {'id': 7, 'name': name, 'target': 'branch', 'enforcement': 'active', 'conditions': {'ref_name': {'include': [name]}}, 'bypass_actors': [], 'node_id': 'x',
            'rules': [{'type': 'deletion'}, {'type': 'required_status_checks', 'parameters': {'strict_required_status_checks_policy': False, 'required_status_checks': checks}},
                      {'type': 'merge_queue', 'parameters': {'grouping_strategy': strategy, 'max_entries_to_build': 5, 'check_response_timeout_minutes': minutes}}]}


class Hub:
    def __init__(self, line=(), **now):
        self.line, self.set, self.down, self.deaf, self.puts = list(line), ruleset('main', **now), None, False, []

    def __call__(self, argv, input=None, **_):
        words = ' '.join(argv[1:])
        lost = self.down and self.down in words
        if 'PUT' in argv:
            self.puts.append(json.loads(input))
            if not self.deaf:
                self.set = {**self.set, **json.loads(input)}
        said = self.answer(words)
        return subprocess.CompletedProcess(argv, 1 if lost else 0, '' if lost else json.dumps(said), 'error connecting' if lost else '')

    def answer(self, words):
        if 'mergeQueue(' in words:
            return {'data': {'repository': {'mergeQueue': self.line if self.line is None else {'entries': {'nodes': [{'pullRequest': {'number': n}} for n in self.line]}}}}}
        if 'rules/branches/' in words:
            return [{**r, 'ruleset_id': 7} for r in self.set['rules']]
        return self.set


class Rule(unittest.TestCase):
    def do(self, hub, *args):
        said = io.StringIO()
        with mock.patch.object(qr.subprocess, 'run', hub), contextlib.redirect_stdout(said):
            code = qr.main(list(args))
        return code, said.getvalue()

    def refused(self, hub, why, puts=0):
        code, said = self.do(hub, 'headgreen')
        self.assertEqual((code, len(hub.puts)), (1, puts), said)
        self.assertRegex(said, f'^refused: .*{why}')

    def test_an_empty_queue_is_switched_and_nothing_else_in_the_ruleset_moves(self):
        hub = Hub()
        old = copy.deepcopy(hub.set)
        self.assertEqual(self.do(hub, 'headgreen'), (0, 'main was changed and says HEADGREEN, 60 minutes now\n'))
        want = {k: old[k] for k in qr.KEEP}
        want['rules'][2]['parameters']['grouping_strategy'] = 'HEADGREEN'
        want['rules'][2]['parameters']['check_response_timeout_minutes'] = 60
        for c in want['rules'][1]['parameters']['required_status_checks']:
            c['integration_id'] = 15368
        self.assertEqual(hub.puts, [want])

    def test_one_change_in_the_queue_and_it_refuses(self):
        self.refused(Hub(line=[311]), 'the queue of main is not empty: #311')

    def test_a_queue_that_cannot_be_read_is_not_an_empty_one(self):
        hub = Hub()
        hub.line = None
        self.refused(hub, 'did not say what is in the queue')
        hub = Hub()
        hub.down = 'mergeQueue('
        self.refused(hub, 'did not answer')

    def test_a_rule_that_did_not_change_is_said_so(self):
        hub = Hub()
        hub.deaf = True
        self.refused(hub, 'main still says ALLGREEN', puts=1)

    def test_an_answer_lost_on_the_change_itself_is_settled_by_reading_the_rule(self):
        hub = Hub()
        hub.down = 'PUT'
        self.assertEqual(self.do(hub, 'headgreen')[0], 0)
        hub = Hub()
        hub.down, hub.deaf = 'PUT', True
        self.refused(hub, 'still says ALLGREEN.*error connecting', puts=1)

    def test_a_check_any_app_may_answer_is_not_yet_switched(self):
        hub = Hub(strategy='HEADGREEN', minutes=60)
        self.assertEqual(self.do(hub, 'headgreen')[0], 0)
        self.assertEqual(len(hub.puts), 1)

    def test_nor_is_a_queue_that_still_waits_30_minutes(self):
        hub = Hub(strategy='HEADGREEN', app=15368)
        self.assertEqual(self.do(hub, 'headgreen')[0], 0)
        self.assertEqual(hub.set['rules'][2]['parameters']['check_response_timeout_minutes'], 60)

    def test_what_it_cannot_put_back_whole_it_leaves(self):
        hub = Hub()
        del hub.set['bypass_actors']
        self.refused(hub, 'bypass_actors')

    def test_no_queue_or_two_or_no_check_is_a_refusal(self):
        for rules in ([], [2, 2, 1], [2]):
            hub = Hub()
            hub.set['rules'] = [hub.set['rules'][i] for i in rules]
            self.refused(hub, 'not one|asks for no check')

    def test_back_to_allgreen_goes_with_a_full_queue(self):
        hub = Hub(line=[1, 2], strategy='HEADGREEN', app=15368, minutes=60)
        self.assertEqual(self.do(hub, 'allgreen')[0], 0)
        self.assertEqual(hub.set['rules'], ruleset('main', app=15368, minutes=60)['rules'])

    def test_asked_twice_it_changes_once(self):
        hub = Hub()
        self.do(hub, 'headgreen')
        self.assertEqual(self.do(hub, 'headgreen'), (0, 'main had it already: HEADGREEN\n'))
        self.assertEqual(len(hub.puts), 1)

    def test_show_changes_nothing_and_a_trial_has_a_branch_of_its_own(self):
        hub = Hub(line=[4])
        self.assertEqual(self.do(hub, 'show'), (0, 'main: ALLGREEN, 30 minutes; checks fast from any app, certified from any app; in the queue: [4]\n'))
        self.assertRegex(self.do(hub, 'headgreen', '--branch', 'queue-trial')[1], 'the queue of queue-trial is not empty')
        for bad in ([], ['both'], ['headgreen', 'now'], ['headgreen', '--branch'], ['headgreen', '--branch', 'a"b']):
            self.assertEqual(self.do(hub, *bad)[0], 1, bad)
        self.assertEqual(hub.puts, [])


if __name__ == '__main__':
    unittest.main()
