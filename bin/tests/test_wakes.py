"""bin/wakes.py (Agent OS v1, INV-05): --lead counts the lead's own sessions only, and a T3 update notice or a zero-wake
ping is never counted as the owner. Three tiny fixture transcripts: two lead sessions and one delegate child."""
import json, os, re, shutil, subprocess, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
WAKES = os.path.join(os.path.dirname(HERE), 'wakes.py')
FIX = os.path.join(HERE, 'fixtures', 'wakes')
NOTICES = os.path.join(HERE, 'fixtures', 'wakes-notices')   # one line per T3 trouble notice and the desk's wait ping
NOW = '2026-12-05T03:00:00Z'


def run(*extra, folder=FIX, zero_wake=('[Machine: Alpha is waiting',), owner=None):
    """zero_wake is the overlay's list of the desk's pings; None runs without an overlay. owner is the name it gives."""
    with tempfile.TemporaryDirectory() as d:
        if zero_wake is not None:
            with open(os.path.join(d, 'bin-wakes.json'), 'w', encoding='utf-8') as f:
                json.dump({'zero_wake': zero_wake}, f)
        if owner:
            with open(os.path.join(d, 'bin-fleet_overlay.json'), 'w', encoding='utf-8') as f:
                json.dump({'owner': owner}, f)
        env = dict(os.environ, SISO_OVERLAY='0' if zero_wake is None else d)
        r = subprocess.run([sys.executable, '-I', WAKES, '--now', NOW, *extra, folder], capture_output=True, text=True, env=env)
    return r.returncode, r.stdout, r.stderr


def table(out):
    """kind -> (turns, calls, cache-read) from the per-kind block."""
    rows = {}
    for line in out.split('## Per kind')[1].split('```')[1].splitlines():
        m = re.match(r'^(\S+)\s+(\d+)\s+(\d+)\s+[\d,]+\s+[\d,]+\s+[\d,]+\s+([\d,]+)', line)
        if m:
            rows[m.group(1)] = (int(m.group(2)), int(m.group(3)), int(m.group(4).replace(',', '')))
    return rows


class Wakes(unittest.TestCase):
    def test_default_counts_every_session_in_the_folder(self):
        code, out, _ = run()
        self.assertEqual(code, 0)
        self.assertIn('Scanned 3 transcript files', out)
        t = table(out)
        self.assertEqual(t['TOTAL'][:2], (8, 8))
        self.assertEqual(t['agent-message'][:2], (1, 1))
        self.assertEqual(t['owner'][:2], (3, 3))   # two in the lead's sessions, one in the child's
        self.assertNotIn('Lead sessions only', out)

    def test_update_notices_and_zero_wake_pings_are_not_the_owner(self):
        t = table(run()[1])
        self.assertEqual(t['t3-update'], (3, 3, 2000 + 4000 + 5000))
        self.assertEqual(t['zero-wake'], (1, 1, 3000))

    def test_every_t3_trouble_notice_and_the_desk_wait_ping_are_not_the_owner(self):
        code, out, _ = run(folder=NOTICES)
        self.assertEqual(code, 0)
        t = table(out)
        # stopped, rolled back, FAILED, gave up, not started (behind T3's tool line)
        self.assertEqual(t['t3-update'], (5, 5, 100 + 200 + 300 + 400 + 500))
        self.assertEqual(t['zero-wake'], (1, 1, 600))     # [Machine: Alpha is waiting
        self.assertEqual(t['machine'], (1, 1, 700))       # [Machine: keep-check stays its own kind
        self.assertEqual(t['owner'], (0, 0, 0))

    def test_without_an_overlay_only_the_machine_check_is_a_zero_wake(self):
        code, out, err = run(folder=NOTICES, zero_wake=None)
        self.assertEqual((code, err), (0, ''))
        t = table(out)
        self.assertEqual((t['zero-wake'][0], t['machine'][0], t['owner'][0]), (0, 1, 1))   # the desk's ping is one only the overlay knows
        self.assertEqual(table(run(zero_wake=None)[1])['zero-wake'], (1, 1, 3000))

    def test_the_owners_kind_carries_the_name_the_overlay_gives(self):
        named, plain = table(run(owner='Robin')[1]), table(run()[1])
        self.assertEqual(named.pop('robin'), plain.pop('owner'))
        self.assertEqual(named, plain)

    def test_lead_counts_only_its_sessions_and_takes_a_prefix(self):
        leads = ('11111111-1111-4111-8111-111111111111', '22222222-2222-4222-8222-222222222222')
        with tempfile.TemporaryDirectory() as folder:   # the two lead sessions under these ids, then the delegate child
            for session, name in zip((*leads, 'child'), sorted(os.listdir(FIX)), strict=True):
                shutil.copy(os.path.join(FIX, name), os.path.join(folder, session + '.jsonl'))
            code, out, _ = run('--lead', leads[0], '--lead', '22222222', folder=folder)
        self.assertEqual(code, 0)
        self.assertIn('Scanned 2 transcript files', out)
        self.assertIn(f'22222222 -> {leads[1]}', out)
        t = table(out)
        self.assertEqual(t['TOTAL'][:2], (6, 6))
        self.assertEqual(t['TOTAL'][2], 1000 + 2000 + 3000 + 4000 + 5000 + 6000)
        self.assertEqual(t['agent-message'][:2], (0, 0))
        self.assertEqual(t['owner'], (2, 2, 1000 + 6000))

    def test_a_lead_id_that_matches_no_file_says_so(self):
        code, out, _ = run('--lead', 'ffff9999')
        self.assertEqual(code, 0)
        self.assertIn('ffff9999 -> NO FILE', out)
        self.assertIn('Scanned 0 transcript files', out)

    def test_the_default_report_keeps_its_shape(self):
        out = run()[1]
        for heading in ('# Agent Zero wake forensics (72 h)', '## Per kind', '## Machine wakes: keep-check names (top 10)',
                        '## Per model'):
            self.assertIn(heading, out)
        self.assertEqual(run('--lead')[0], 2)


if __name__ == '__main__':
    unittest.main()
