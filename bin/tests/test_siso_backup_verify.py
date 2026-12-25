"""Tests for bin/siso-backup-verify (reap SM-37). Fake siso-backup/client-backup/mini-state scripts stand in for the real ones,
so no restic, no network and no real backup is touched.
Run: python3 -m unittest bin/tests/test_siso_backup_verify.py"""
import json, os, shutil, subprocess, sys, tempfile, unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'siso-backup-verify')
CLIENT = 'acme-backup'   # the check is named after its setting, SBV_ACME_BACKUP


class SisoBackupVerify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='sbv-test-')
        self.status = f'{self.tmp}/estate/backup-verify.json'
        self.meminfo = f'{self.tmp}/meminfo'
        with open(f'{self.tmp}/bin-siso-backup-verify.json', 'w') as f:   # its own client, not the fleet's
            json.dump({'checks': {CLIENT: '~/absent'}, 'left_out': ''}, f)
        self.mem(8)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def mem(self, gib):
        with open(self.meminfo, 'w') as f:
            f.write(f'MemTotal: 16000000 kB\nMemAvailable: {int(gib * 1024 * 1024)} kB\n')

    def fake(self, name, rc=0, out='verify: identical (x)'):
        p = f'{self.tmp}/{name}'
        with open(p, 'w') as f:
            f.write(f'#!/bin/sh\necho "$0 $@" >> {self.tmp}/calls\necho "{out}"\nexit {rc}\n')
        os.chmod(p, 0o755)
        return p

    def tool(self, *args, **env):
        e = dict(os.environ, SBV_STATUS=self.status, SBV_MEMINFO=self.meminfo, PYTHONDONTWRITEBYTECODE='1', SISO_OVERLAY=self.tmp,
                 SBV_SISO_BACKUP=self.fake('siso-backup'), SBV_ACME_BACKUP=self.fake('client-backup'),
                 SBV_MINI_STATE=f'{self.tmp}/absent')
        e.update({k: str(v) for k, v in env.items()})
        return subprocess.run([sys.executable, SCRIPT, *args], env=e, capture_output=True, text=True)

    def record(self):
        with open(self.status) as f:
            return json.load(f)

    def test_all_pass_writes_ok_true(self):
        r = self.tool('run')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rec = self.record()
        self.assertIs(rec['ok'], True)
        self.assertRegex(rec['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertEqual(sorted(rec['checks']), sorted([CLIENT, 'mini-state', 'siso-backup']))
        self.assertTrue(rec['checks']['siso-backup']['ok'])
        self.assertEqual(rec['checks']['mini-state']['skipped'], 'not installed here')
        self.assertIn('verify: identical', rec['checks'][CLIENT]['tail'][-1])
        with open(f'{self.tmp}/calls') as f:
            self.assertEqual(sorted(l.split()[-1] for l in f), ['verify', 'verify'], 'both are called with verify, nothing else')

    def test_one_failure_makes_ok_false_and_exit_1(self):
        r = self.tool('run', SBV_ACME_BACKUP=self.fake('client-fail', rc=1, out='restic: snapshot not found'))
        self.assertEqual(r.returncode, 1)
        rec = self.record()
        self.assertIs(rec['ok'], False)
        self.assertTrue(rec['checks']['siso-backup']['ok'])
        self.assertFalse(rec['checks'][CLIENT]['ok'])
        self.assertIn('snapshot not found', rec['checks'][CLIENT]['tail'][-1])

    def test_missing_backup_tool_is_a_failure(self):
        r = self.tool('run', SBV_SISO_BACKUP=f'{self.tmp}/nope')
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.record()['checks']['siso-backup']['ok'])

    def test_low_memory_skips_cleanly_and_keeps_the_last_real_result(self):
        self.assertEqual(self.tool('run').returncode, 0)
        before = self.record()
        self.mem(1.2)
        r = self.tool('run', SBV_SISO_BACKUP=self.fake('boom', rc=1))
        self.assertEqual(r.returncode, 0, 'a skip is not a failure')
        self.assertIn('skipped', r.stdout)
        after = self.record()
        self.assertIs(after['ok'], True)
        self.assertEqual(after['at'], before['at'], 'the last real drill time is kept, not replaced by the skip')
        self.assertIn('1.2 GiB', after['skip_reason'])

    def test_skip_without_a_prior_run_is_not_ok(self):
        self.mem(0.5)
        self.assertEqual(self.tool('run').returncode, 0)
        self.assertIs(self.record()['ok'], False)

    def test_force_runs_even_when_memory_is_short(self):
        self.mem(0.5)
        self.assertEqual(self.tool('run', '--force').returncode, 0)
        self.assertIs(self.record()['ok'], True)

    def test_status_reports_stale_and_failing(self):
        self.assertEqual(self.tool('run').returncode, 0)
        self.assertEqual(self.tool('status').returncode, 0)
        rec = self.record()
        rec['at'] = '2020-01-01T00:00:00Z'
        with open(self.status, 'w') as f:
            json.dump(rec, f)
        s = self.tool('status')
        self.assertEqual(s.returncode, 1)
        self.assertIn('FAIL', s.stdout)

    def test_timeout_is_a_failure(self):
        slow = f'{self.tmp}/slow'
        with open(slow, 'w') as f:
            f.write('#!/bin/sh\nsleep 5\n')
        os.chmod(slow, 0o755)
        r = self.tool('run', SBV_SISO_BACKUP=slow, SBV_TIMEOUT_SECS=1)
        self.assertEqual(r.returncode, 1)
        self.assertIn('timed out', self.record()['checks']['siso-backup']['error'])

    def test_mini_state_without_an_archive_is_skipped_not_failed(self):
        ms = self.fake('mini', rc=1, out='mini-state-backup verify: no local archive; run pull first')
        r = self.tool('run', SBV_MINI_STATE=ms)
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.record()['checks']['mini-state']['skipped'], 'no Mini archive pulled yet')

    def test_mini_state_failure_after_a_pull_fails_the_drill(self):
        r = self.tool('run', SBV_MINI_STATE=self.fake('mini', rc=1, out='decrypt/unpack failed'))
        self.assertEqual(r.returncode, 1)
        self.assertFalse(self.record()['checks']['mini-state']['ok'])


if __name__ == '__main__':
    unittest.main()
