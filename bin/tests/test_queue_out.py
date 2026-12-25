"""Tests for bin/siso-queue-out. Run: python3 -m unittest discover -s bin/tests -p 'test_queue_out.py'. No network: `gh` is a pretend one."""
import contextlib, importlib.machinery, importlib.util, io, json, os, subprocess, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader('siso_queue_out', os.path.join(HERE, '..', 'siso-queue-out'))
_s = importlib.util.spec_from_loader('siso_queue_out', _l)
out = importlib.util.module_from_spec(_s)
_l.exec_module(out)

FLOW = '''name: verify
on:
  merge_group:
jobs:
  plan:
    runs-on: x
  mutants:
    needs: [plan]
  score:
    needs: [plan, mutants] # both
  fast:
    runs-on: x
  tests:
    needs: plan
  paper:
    needs: [plan]
  certified:
    needs: [fast, tests, score]
    if: always()
'''
GREEN = {'plan': 'success', 'mutants (1/2)': 'success', 'mutants (2/2)': 'success', 'score': 'success', 'fast': 'success', 'tests (1/2)': 'success',
         'tests (2/2)': 'success', 'paper': 'success', 'certified': 'success'}


class Hub:
    """GitHub: #1 is first, on main; #2 stands on it. `runs`: (id, commit, jobs)."""

    def __init__(self, second=None, first=None, main=None):
        self.line, self.lost = [(1, 'n1', 'a' * 40, '0' * 40), (2, 'n2', 'b' * 40, 'a' * 40)], False
        self.runs = [(5, '0' * 40, {**GREEN, **(main or {})}), (10, 'a' * 40, {**GREEN, **(first or {})}), (20, 'b' * 40, {**GREEN, **(second or {})})]
        self.down, self.calls, self.moves, self.flow, self.rules = None, [], False, FLOW, ['fast', 'certified']

    def __call__(self, argv, **_):
        words = ' '.join(argv[1:])
        self.calls.append(words)
        if self.lost and 'mutation' in words:
            self.lost(self)
            raise subprocess.TimeoutExpired(argv, 30)
        if self.down and self.down in words:
            # gh can print a whole answer and still say it failed
            return subprocess.CompletedProcess(argv, 1, '' if '/contents/' in words else json.dumps(self.answer(words)), 'error connecting to api.github.com')
        if '/contents/' in words:
            return subprocess.CompletedProcess(argv, 0, self.flow, '')
        return subprocess.CompletedProcess(argv, 0, json.dumps(self.answer(words)), '')

    def answer(self, words):
        if 'dequeuePullRequest' in words:
            return {'data': {'dequeuePullRequest': {'mergeQueueEntry': {'id': 'x'}}}}
        if 'mergeQueue(' in words:
            nodes = [{'headCommit': c and {'oid': c}, 'baseCommit': b and {'oid': b}, 'pullRequest': {'number': n, 'id': i}} for n, i, c, b in self.line]
            if self.moves:
                self.line = [(n, i, 'c' * 40, b) for n, i, _, b in self.line]
            return {'data': {'repository': {'mergeQueue': {'entries': {'nodes': nodes}}}}}
        if '/rules/' in words:
            return [{'type': 'merge_queue'}, {'type': 'required_status_checks', 'parameters': {'required_status_checks': [{'context': c} for c in self.rules]}}]
        if '/jobs' in words:
            jobs = next(j for i, _, j in self.runs if f'/runs/{i}/' in words)
            return {'total_count': len(jobs), 'jobs': [{'name': n, 'conclusion': c} for n, c in jobs.items()]}
        commit = words.split('head_sha=')[1][:40]
        return {'workflow_runs': [{'id': i, 'path': out.FLOW, 'head_sha': c} for i, c, _ in self.runs if c == commit]}


def do(hub, *args):
    said = io.StringIO()
    with mock.patch.object(out.subprocess, 'run', hub), contextlib.redirect_stdout(said):
        try:
            code = out.main(list(args) or ['2'])
        except SystemExit as e:
            code = e.code
    changed = [c for c in hub.calls if 'mutation' in c]
    return code, said.getvalue(), changed


class QueueOut(unittest.TestCase):
    def stays(self, hub, because, *args):
        code, said, changed = do(hub, *args)
        self.assertEqual((code, changed), (1, []), said)
        self.assertIn(because, said)

    def test_its_own_red_takes_it_out_and_nothing_else_happens(self):
        for job in ('fast', 'tests (2/2)', 'mutants (1/2)', 'plan'):  # a job that only a needed job needs counts too
            code, said, changed = do(Hub(second={job: 'failure', 'certified': None}))
            self.assertEqual((code, len(changed)), (0, 1), said)
            self.assertIn('dequeuePullRequest', changed[0])
            self.assertTrue(changed[0].endswith('id=n2'), changed)
            self.assertNotRegex(changed[0].lower(), r'merge(pull|branch)|enqueue')
            self.assertIn(job, said)

    def test_the_first_in_the_queue_is_held_against_main(self):
        code, _, changed = do(Hub(first={'fast': 'timed_out'}), '1')
        self.assertEqual((code, len(changed)), (0, 1))
        for said in ('failure', None, 'skipped'):
            self.stays(Hub(first={'fast': 'failure'}, main={'fast': said}), 'may come from there', '1')
        hub = Hub(first={'fast': 'failure'})
        hub.runs.pop(0)  # main has no run of its own
        self.stays(hub, 'may come from there', '1')

    def test_certified_that_is_red_because_a_job_was_stopped_says_nothing(self):
        """24 Dec, #235: plan and the others were cancelled, `certified` ended red, and the change landed later."""
        for stopped in ({'fast': 'cancelled'}, {'plan': 'cancelled', 'tests (1/2)': 'cancelled', 'fast': 'cancelled'}, {'mutants (1/2)': 'cancelled', 'score': 'cancelled'},
                        {'mutants (1/2)': 'cancelled', 'score': 'skipped'}):
            self.stays(Hub(second={**stopped, 'certified': 'failure'}), 'no job that counts is red')
        code, said, _ = do(Hub(second={'fast': 'cancelled', 'tests (1/2)': 'failure', 'tests (2/2)': 'cancelled', 'certified': 'failure'}))
        self.assertEqual(code, 0, 'one that really failed counts, also beside stopped ones')
        self.assertIn('red: tests (1/2)\n', said)
        self.assertIn('red: mutants (2/2)\n', do(Hub(second={'mutants (2/2)': 'failure', 'score': 'skipped', 'certified': 'failure'}))[1])
        self.assertEqual(do(Hub(second={'certified': 'failure'}))[0], 0, 'all it waits for is green: its own verdict')
        self.assertEqual(do(Hub(second={'fast': 'failure', 'certified': 'failure'}, first={'fast': 'failure', 'certified': 'success'}))[0], 1)

    def test_green_stays(self):
        self.stays(Hub(), 'no job that counts is red')

    def test_still_running_stays(self):
        self.stays(Hub(second={'tests (1/2)': None, 'certified': None}), 'still going')

    def test_stopped_by_somebody_is_no_red(self):
        self.stays(Hub(second={'fast': 'cancelled'}), 'no job that counts is red')

    def test_a_red_job_nobody_asks_for_stays(self):
        self.stays(Hub(second={'paper': 'failure'}), 'no job that counts is red')

    def test_red_in_an_older_group_stays(self):
        hub = Hub()
        hub.runs.append((15, 'd' * 40, {**GREEN, 'fast': 'failure'}))
        self.stays(hub, 'no job that counts is red')

    def test_a_red_that_was_run_again_counts_as_the_newest_run_says(self):
        hub = Hub(second={'fast': 'failure'})
        hub.runs.append((21, 'b' * 40, GREEN))
        self.stays(hub, 'no job that counts is red')

    def test_its_neighbours_red_is_not_its_own(self):
        for ahead in ('failure', None, 'cancelled', 'skipped'):
            self.stays(Hub(second={'fast': 'failure'}, first={'fast': ahead}), 'may come from there')
        code, said, _ = do(Hub(second={'fast': 'failure', 'tests (1/2)': 'failure'}, first={'fast': 'failure'}))
        self.assertEqual(code, 0)  # one red is its own
        self.assertNotIn('fast', said)

    def test_no_answer_stays(self):
        for part in ('mergeQueue(', '/rules/', '/contents/', '/actions/runs?', '/jobs'):
            hub = Hub(second={'fast': 'failure'})
            hub.down = part
            self.stays(hub, 'GitHub did not')
        hub = Hub(second={'fast': 'failure'})
        hub.down = 'dequeuePullRequest'  # it asked, and GitHub said no: then it does not say `out`
        code, said, _ = do(hub)
        self.assertEqual(code, 1)
        self.assertIn('stays in the queue', said)

    def test_an_unknown_answer_stays(self):
        hub = Hub(second={'fast': 'failure'})
        with mock.patch.object(hub, 'answer', lambda words: {'message': 'something new'}):
            self.stays(hub, 'GitHub did not say what is in the queue')
        real = hub.answer
        with mock.patch.object(hub, 'answer', lambda words: {'message': 'new'} if '/jobs' in words else real(words)):
            self.stays(hub, 'something unknown')

    def test_no_group_not_queued_or_no_rule_stays(self):
        hub = Hub(second={'fast': 'failure'})
        self.stays(hub, 'not in the queue', '7')
        hub.rules = []
        self.stays(hub, 'names no required check')
        for i, c, b in ((0, None, '0' * 40), (1, None, 'a' * 40), (1, 'b' * 40, None), (0, 'a' * 40, None)):
            hub = Hub(second={'fast': 'failure'})
            hub.line[i] = (*hub.line[i][:2], c, b)
            self.stays(hub, 'not built its group', str(i + 1))

    def test_a_workflow_it_cannot_read_stays(self):
        for was, new in (('[fast, tests, score]', ''), ('certified:', 'renamed:')):
            hub = Hub(second={'fast': 'failure'})
            hub.flow = FLOW.replace(was, new)
            self.stays(hub, 'read' if not new else 'no job `certified`')

    def test_a_group_that_is_not_built_on_the_change_ahead_stays(self):
        hub = Hub(second={'fast': 'failure'})
        hub.line[1] = (2, 'n2', 'b' * 40, '0' * 40)
        self.stays(hub, 'not built its group')

    def test_when_the_answer_to_the_call_itself_is_lost_the_queue_is_asked(self):
        def after(happened):
            hub = Hub(second={'fast': 'failure'})
            hub.lost = happened
            code, said, _ = do(hub)
            return code, said.split(':')[0]
        self.assertEqual(after(lambda hub: hub.line.pop()), (0, 'out'))
        self.assertEqual(after(lambda hub: None), (1, 'refused'))
        self.assertEqual(after(lambda hub: setattr(hub, 'down', 'mergeQueue(')), (1, 'unknown'))

    def test_a_group_built_again_while_it_looked_stays(self):
        hub = Hub(second={'fast': 'failure'})
        hub.moves = True
        self.stays(hub, 'changed just now')

    def test_looking_changes_nothing_and_it_takes_one_number(self):
        code, said, changed = do(Hub(second={'fast': 'failure'}), '2', '--look')
        self.assertEqual((code, changed), (0, []))
        self.assertIn('would take out', said)
        for args in (['1', '2'], ['--all'], ['2', '--force']):
            code, _, changed = do(Hub(second={'fast': 'failure'}, first={'tests (1/2)': 'failure'}), *args)
            self.assertEqual((code, changed), (1, []))


if __name__ == '__main__':
    unittest.main()
