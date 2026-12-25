import io
import os
import runpy
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

CLI = Path(__file__).resolve().parents[1] / 'siso-wait'
WAIT = runpy.run_path(str(CLI))


class WaitTest(unittest.TestCase):
    def measure(self, args, trigger, planted=False):
        # Time the armed wait, excluding interpreter startup and teardown.
        stamps = []

        def fire():
            stamps.append(time.monotonic())
            trigger()

        timer = threading.Timer(.05, fire)
        timer.start()
        try:
            end = time.monotonic() + 3
            if planted:
                timer.join()
                time.sleep(.25)
            elif args[0] == 'pid':
                WAIT['wait_pid'](int(args[1]), end)
            else:
                WAIT['wait_path'](Path(args[1]), args[-1], end)
            woke = time.monotonic()
        finally:
            timer.join()
        elapsed = woke - stamps[0]
        print(args[0], 'sleep' if planted else 'kernel', round(elapsed * 1000, 2), 'ms')
        self.assertGreaterEqual(elapsed, 0)
        # CI checks the mechanism. Opt into the 100 ms benchmark on an idle host.
        if os.getenv('SISO_WAIT_BENCH') == '1' and elapsed >= .1:
            self.fail('latency exceeded 100 ms')

    @patch('time.sleep', side_effect=AssertionError('unexpected polling'))
    def test_pid(self, sleep):
        with subprocess.Popen(['cat'], stdin=subprocess.PIPE) as child:
            def stop():
                child.stdin.close()
                child.wait()
            self.measure(['pid', str(child.pid)], stop)

    @patch('time.sleep', side_effect=AssertionError('unexpected polling'))
    def test_path(self, sleep):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / 'target'
            for event, trigger in [('create', p.touch), ('modify', lambda: p.write_text('x')),
                                   ('delete', p.unlink)]:
                self.measure(['path', str(p), '--event', event], trigger)

    def test_sleep_mutant(self):
        with patch.dict(os.environ, SISO_WAIT_BENCH='1'), self.assertRaisesRegex(AssertionError, 'latency'):
            self.measure(['path'], lambda: None, planted=True)

    def test_timeout(self):
        for args in [['pid', str(os.getpid())], ['path', __file__, '--event', 'delete']]:
            result = subprocess.run([sys.executable, str(CLI), *args, '--timeout', '.05'], timeout=3)
            self.assertEqual(result.returncode, 124)

    def test_etag(self):
        response = io.BytesIO(b'{"status":"queued"}')
        response.headers = {'ETag': '"abc"'}
        unchanged = urllib.error.HTTPError('url', 304, '', {}, None)
        with patch('urllib.request.urlopen', side_effect=[response, unchanged]) as fetch:
            cache = {}
            for _ in range(2):
                data = WAIT['request']('route', cache, '', time.monotonic() + 1)
                self.assertEqual(data['status'], 'queued')
            self.assertEqual(fetch.call_args.args[0].get_header('If-none-match'), '"abc"')

    def test_github(self):
        pr = dict(head=dict(sha='abc'), merged=True, html_url='url')
        for command, until, replies in [
            ('gh-pr', 'merged', [pr]),
            ('gh-run', None, [dict(status='queued')]*2 + [dict(status='completed')]),
            ('gh-pr', 'checks', [pr, dict(check_runs=[], total_count=0),
                                 dict(state='pending', total_count=0), pr,
                                 dict(check_runs=[dict(status='completed', conclusion='failure')],
                                      total_count=1), dict(state='pending', total_count=0)])]:
            args = SimpleNamespace(command=command, until=until, repo='org/repo', number=1)
            with patch.dict(os.environ, GH_TOKEN='test'), patch('time.sleep') as sleep, \
                    patch.dict(WAIT['github'].__globals__, request=lambda *a: replies.pop(0)), \
                    patch('sys.stdout', new_callable=io.StringIO) as out:
                WAIT['github'](args, time.monotonic() + 5)
                self.assertFalse(replies)
                self.assertTrue(out.getvalue())
                if command == 'gh-run':
                    self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 1.5])


if __name__ == "__main__":
    unittest.main()
