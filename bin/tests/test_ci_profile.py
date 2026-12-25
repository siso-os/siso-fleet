"""Tests for bin/ci-profile.py's check rounds and 60-second table. Run: python3 -m unittest discover -s bin/tests -p test_ci_profile.py"""
import importlib.util, unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location('ci_profile', Path(__file__).resolve().parents[1] / 'ci-profile.py')
cp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cp)


def run(sha, start, end, conclusion='success', event='pull_request'):
    at = lambda s: f'2026-12-22T10:{s // 60:02d}:{s % 60:02d}Z'
    return {'id': 1, 'head_sha': sha, 'event': event, 'status': 'completed', 'conclusion': conclusion,
            'created_at': at(start), 'updated_at': at(end)}


class Rounds(unittest.TestCase):
    def test_one_commit_waits_for_its_slowest_workflow(self):
        self.assertEqual(cp.rounds([run('a', 0, 30), run('a', 5, 200)]), [200])

    def test_a_skipped_workflow_neither_adds_time_nor_counts(self):
        self.assertEqual(cp.rounds([run('a', 0, 30), run('a', 0, 500, 'skipped')]), [30])
        self.assertEqual(cp.rounds([run('a', 0, 1, 'skipped')]), [])

    def test_a_red_cancelled_or_unfinished_round_is_not_called_fast(self):
        for bad in ('failure', 'cancelled', None):
            self.assertEqual(cp.rounds([run('a', 0, 30), run('a', 0, 2, bad)]), [], bad)

    def test_the_merge_queue_is_its_own_round_and_a_push_to_main_is_none(self):
        self.assertEqual(sorted(cp.rounds([run('a', 0, 30), run('a', 100, 140, event='merge_group'),
                                           run('a', 0, 900, event='push')])), [30, 40])


class Table(unittest.TestCase):
    def test_slowest_first_with_the_step_to_cut(self):
        slow = {'check_rounds': 3, 'check_p50_s': 480, 'check_p90_s': 700, 'top_steps': [{'name': 'npm test', 'share': .5}]}
        lines = cp.scoreboard({'o/fast': {'check_rounds': 9, 'check_p50_s': 60, 'check_p90_s': 90}, 'o/none': {}, 'o/slow': slow})
        self.assertIn('o/slow', lines[1])
        self.assertIn('OVER 8.0x; cut first: npm test (50% of runner time)', lines[1])
        self.assertTrue(lines[2].startswith('o/fast') and lines[2].endswith('  OK'), lines[2])
        self.assertIn('no green pull request round to time', lines[3])

    def test_profile_carries_the_rounds(self):
        o = cp.profile([run('a', 0, 45), run('b', 0, 75)], {}, 1, 1)
        self.assertEqual((o['check_rounds'], o['check_p90_s']), (2, 75))


if __name__ == '__main__':
    unittest.main()
