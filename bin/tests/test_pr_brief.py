import importlib.util, os, unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location('pr_brief', os.path.join(HERE, 'pr-brief.py'))
pb = importlib.util.module_from_spec(spec); spec.loader.exec_module(pb)
act = lambda secs, name='gate', conclusion='FAILURE': {
    'name': name, 'conclusion': conclusion, 'detailsUrl': 'https://github.com/o/r/actions/runs/1/job/2',
    'startedAt': '2026-12-02T00:43:00Z', 'completedAt': f'2026-12-02T00:43:{secs:02d}Z',
}
OPEN = {'state': 'OPEN', 'isDraft': False, 'mergeable': 'MERGEABLE', 'baseRefName': 'main', 'reviewDecision': ''}


class Brief(unittest.TestCase):
    def test_fast_actions_failure_next_to_success_fails_closed(self):
        # 6 s genuine lint failure (and 2-3 s failures) must stay FAILURE, never downclassified by duration.
        for secs in (2, 3, 6):
            pr = dict(OPEN, statusCheckRollup=[
                act(secs, name='lint', conclusion='FAILURE'),
                {'name': 'build', 'conclusion': 'SUCCESS', 'detailsUrl': 'https://github.com/o/r/actions/runs/1/job/1',
                 'startedAt': '2026-12-02T00:43:00Z', 'completedAt': '2026-12-02T00:45:00Z'},
            ])
            cs = pb.checks(pr)
            self.assertEqual(cs, [('lint', 'FAILURE'), ('build', 'SUCCESS')])
            self.assertEqual(pb.waits_on(pr, cs), 'a fix: lint failed')

    def test_real_actions_failure_counts(self):
        pr = dict(OPEN, statusCheckRollup=[act(45)])
        self.assertEqual(pb.waits_on(pr, pb.checks(pr)), 'a fix: gate failed')

    def test_other_bad_conclusions_fail_closed_regardless_of_duration(self):
        for conclusion in ('STARTUP_FAILURE', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED', 'ERROR', 'STALE'):
            pr = dict(OPEN, statusCheckRollup=[
                act(2, name='gate', conclusion=conclusion),
                {'context': 'land/verdict', 'state': 'SUCCESS'},
            ])
            cs = pb.checks(pr)
            self.assertEqual(cs[0], ('gate', conclusion))
            self.assertEqual(pb.waits_on(pr, cs), 'a fix: gate failed')

    def test_zero_execution_cases_stay_distinct(self):
        empty = dict(OPEN, statusCheckRollup=[])
        self.assertEqual(pb.waits_on(empty, pb.checks(empty)), 'a verdict: it has no checks at all')

        only_skipped = dict(OPEN, statusCheckRollup=[act(1, name='docs', conclusion='SKIPPED')])
        cs = pb.checks(only_skipped)
        self.assertEqual(cs, [('docs', 'SKIPPED')])
        self.assertEqual(pb.waits_on(only_skipped, cs), 'a verdict: no check has passed or failed yet')

        skipped_with_pass = dict(OPEN, statusCheckRollup=[
            act(1, name='docs', conclusion='SKIPPED'),
            {'context': 'ci/unit', 'state': 'SUCCESS'},
        ])
        self.assertEqual(pb.waits_on(skipped_with_pass, pb.checks(skipped_with_pass)), 'nothing: ready to merge')

    def test_green_checks_are_not_ready_while_github_would_refuse_the_merge(self):
        green = dict(OPEN, statusCheckRollup=[{'context': 'ci/unit', 'state': 'SUCCESS'}])
        for change, waits in (
            ({'mergeable': 'UNKNOWN', 'mergeStateStatus': 'UNKNOWN'}, 'GitHub: it has not worked out yet whether this merges; ask again'),
            ({'mergeable': 'UNKNOWN', 'mergeStateStatus': 'DIRTY'}, 'a rebase: conflicts with main'),
            ({'mergeStateStatus': 'BLOCKED'}, 'a branch rule: GitHub blocks the merge (a required check, review or conversation)'),
            ({'mergeStateStatus': 'CLEAN'}, 'nothing: ready to merge'),
            ({'mergeStateStatus': 'UNSTABLE'}, 'nothing: ready to merge'),
        ):
            pr = dict(green, **change)
            self.assertEqual(pb.waits_on(pr, pb.checks(pr)), waits)

    def test_unknown_and_incomplete_conclusions_fail_closed_distinct_from_pending(self):
        for check in (
            {'name': 'mystery', 'status': 'COMPLETED', 'conclusion': None},
            {'name': 'mystery'},
            {'name': 'mystery', 'conclusion': 'UNRECOGNIZED_STATE'},
        ):
            pr = dict(OPEN, statusCheckRollup=[check, {'context': 'ci/unit', 'state': 'SUCCESS'}])
            cs = pb.checks(pr)
            self.assertEqual(pb.waits_on(pr, cs), 'a verdict: mystery status unknown')

        pending = dict(OPEN, statusCheckRollup=[
            {'name': 'lint', 'status': 'IN_PROGRESS', 'conclusion': None},
            {'context': 'ci/unit', 'state': 'SUCCESS'},
        ])
        self.assertEqual(pb.waits_on(pending, pb.checks(pending)), 'checks still running: lint')

    def test_mixed_statuses_prioritize_failure_over_pending_unknown_and_success(self):
        pr = dict(OPEN, statusCheckRollup=[
            {'name': 'build', 'conclusion': 'SUCCESS'},
            {'name': 'e2e', 'status': 'QUEUED', 'conclusion': None},
            {'name': 'weird', 'status': 'COMPLETED', 'conclusion': None},
            act(6, name='lint', conclusion='FAILURE'),
        ])
        cs = pb.checks(pr)
        self.assertEqual(cs[0], ('lint', 'FAILURE'))
        self.assertEqual(pb.waits_on(pr, cs), 'a fix: lint failed')

    def test_parse_forms(self):
        self.assertEqual(pb.parse(['sisodias/siso#12']), ('sisodias/siso', '12'))
        self.assertEqual(pb.parse(['https://github.com/a/b/pull/7']), ('a/b', '7'))
        self.assertEqual(pb.parse(['7', '-R', 'a/b']), ('a/b', '7'))


if __name__ == '__main__':
    unittest.main()
