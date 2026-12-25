"""How fast work lands: the measure (bin/ship-times.py) and the table on the morning page (bin/daily.py). No network."""
import importlib.util, json, os, unittest
from datetime import datetime as D, timedelta
from unittest import mock

BIN = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(BIN, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


with mock.patch.dict(os.environ, SISO_OVERLAY=os.path.join(BIN, 'tests', 'fixtures', 'overlay')):   # its own houses, not the fleet's
    ship, daily = load('ship_times', 'ship-times.py'), load('daily_speed', 'daily.py')
WINDOW = ['2026-12-21', '2026-12-20']


class Measure(unittest.TestCase):
    def setUp(self):
        self.asked = []

        def gh(*a):
            self.asked.append(a)
            if a[:2] == ('pr', 'list'):
                return json.dumps([
                    {'number': 1, 'createdAt': '2026-12-20T09:00:00Z', 'mergedAt': '2026-12-21T10:00:00Z', 'headRefOid': 'a'},   # a draft until 09:40
                    {'number': 2, 'createdAt': '2026-12-21T10:00:00Z', 'mergedAt': '2026-12-21T10:06:00Z', 'headRefOid': 'b'}])  # never a draft
            if a[:2] == ('api', 'graphql'):
                return '1\t2026-12-21T09:40:00Z\n'
            return 'completed\tsuccess\t2026-12-21T09:00:00Z\t2026-12-21T09:07:00Z\ncompleted\tcancelled\t2026-12-21T09:00:00Z\t2026-12-21T09:01:00Z\n' if 'created=2026-12-21' in a[1] else ''
        ship.gh, self.real = gh, ship.gh
        self.addCleanup(setattr, ship, 'gh', self.real)

    def test_a_draft_counts_from_the_moment_it_was_ready(self):
        day = ship.measure('o/r', 'verify.yml', WINDOW)['2026-12-21']
        self.assertEqual((day['landed'], day['ready_mins'], day['hours']), (2, [6.0, 20.0], [0.1, 25.0]))
        self.assertEqual((day['ci_runs'], day['ci_cancelled'], day['ci_mins']), (2, 1, [7.0]))

    def test_every_repo_we_ship_from_is_measured(self):
        self.assertLessEqual({'example-org/app-v3', 'siso-os/siso-ecosystem', 'example-org/app', 'sisodias/siso'}, {h['repo'] for h in ship.HOUSES.values()})


class Page(unittest.TestCase):
    def table(self, days, why=None):
        return '\n'.join(daily.speed_block('2026-12-21', {'houses': {'ACME v3': {'days': days}}}, why))

    def test_yesterday_stands_beside_the_week_before(self):
        d = {'landed': 10, 'ready_mins': [float(n) for n in range(1, 11)], 'ci_runs': 8, 'ci_cancelled': 3, 'ci_mins': [2.0, 4.0, 60.0]}
        old = {(D(2026, 12, 21) - timedelta(days=n)).strftime('%Y-%m-%d'): {'ready_mins': [40.0 if n < 8 else 900.0]} for n in range(1, 10)}
        self.assertIn('| ACME v3 | 10 | 6 min | 9 min | 40 min | 4 min | 3 of 8 |', self.table({'2026-12-21': d, **old}))
        self.assertIn('| ACME v3 | 2 | 3.5 h | 5.0 h | - | - | - |', self.table({'2026-12-21': {'landed': 2, 'ready_mins': [120.0, 300.0], 'ci_runs': 0, 'ci_cancelled': 0, 'ci_mins': []}}))

    def test_a_quiet_day_is_zero_and_a_missing_one_is_unknown(self):
        self.assertIn('| ACME v3 | 0 | - | - | - | - | - |', self.table({'2026-12-21': {'landed': 0, 'ready_mins': [], 'ci_runs': None, 'ci_mins': None}}))
        self.assertIn('| ACME v3 | UNKNOWN (not measured)', self.table({'2026-12-21': {'landed': 4}}))   # a day from before this was measured
        self.assertIn('| ACME v3 | UNKNOWN (not measured)', self.table({}))
        self.assertIn('UNKNOWN (ship-times.json is 283 h old)', self.table({}, 'ship-times.json is 283 h old'))


if __name__ == '__main__':
    unittest.main()
