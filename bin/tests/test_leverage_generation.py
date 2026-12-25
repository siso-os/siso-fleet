"""A long-lived stdio client must see an Atlas upgrade without losing other tools."""
import json
import os
from pathlib import Path
import selectors
import shutil
import subprocess
import sys
import tempfile
import unittest


REPO = Path(__file__).resolve().parents[2]


class AtlasGeneration(unittest.TestCase):
    def test_same_client_across_upgrade_and_incomplete_install(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            package = root / 'tools' / 'control_plane'
            shutil.copytree(REPO / 'tools' / 'control_plane', package,
                            ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
            (root / 'bin').mkdir()
            command = root / 'bin' / 'siso-control-mcp'
            shutil.copyfile(REPO / 'bin' / command.name, command)
            module = package / 'leverage.py'
            original = module.read_bytes()
            # The earlier reader assumed every benchmark was measurable.
            old = b"""class LeverageError(Exception): pass
def benchmark_map(domain=None):
    return {'status': 'ok', 'epoch': 'A'}
def next_actions(limit=8):
    return {'status': 'ok', 'value':float(None)}
idea_pool = check_graveyard = benchmark_map
"""
            module.write_bytes(old)
            namespace = root / 'atlas'
            namespace.mkdir()
            # The caller controls the data location, never the installed reader.
            (namespace / 'leverage.py').write_text("raise AssertionError('not an Atlas data file')")
            row = dict(id='BM-PROBE', domain='token-burn', title='test fixture', unit='s',
                       direction='lower_is_better', baseline=10, current=None, physics_ceiling=1,
                       estimate_status='unmeasured')
            (namespace / 'benchmarks.jsonl').write_text(json.dumps(row) + '\n')
            env = dict(HOME=td, PATH=os.defpath, SISO_LEVERAGE_DIR=str(namespace))
            with subprocess.Popen([sys.executable, str(command)], cwd=td, env=env,
                                  text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
                seq = 0

                def request(method, name=None):
                    nonlocal seq
                    seq += 1
                    msg = dict(jsonrpc='2.0', id=seq, method=method, params={'name': name, 'arguments': {}})
                    child.stdin.write(json.dumps(msg) + '\n')
                    child.stdin.flush()
                    with selectors.DefaultSelector() as selector:
                        selector.register(child.stdout, selectors.EVENT_READ)
                        self.assertTrue(selector.select(timeout=6), 'stdio response timed out')
                    response = json.loads(child.stdout.readline())
                    self.assertEqual(response['id'], seq)
                    return response['result']

                def call(name, error=False):
                    result = request('tools/call', name)
                    self.assertEqual(result['isError'], error, result)
                    return json.loads(result['content'][0]['text'])

                try:
                    self.assertIn('serverInfo', request('initialize'))
                    self.assertEqual(call('leverage_map')['epoch'], 'A')
                    # Same byte count and mtime can reuse stale interpreter bytecode.
                    st = module.stat()
                    module.write_bytes(old.replace(b"'A'", b"'B'"))
                    os.utime(module, ns=(st.st_atime_ns, st.st_mtime_ns))
                    self.assertEqual(call('leverage_map')['epoch'], 'B')
                    self.assertEqual(call('leverage_map')['epoch'], 'B')
                    module.write_bytes(original)
                    self.assertEqual(call('leverage_map')['benchmarks'][0]['band'], 'unmeasured')
                    self.assertEqual(len(call('leverage_next')['unmeasured_benchmarks']), 1)
                    # An install in progress must neither serve a stale success nor poison the stream.
                    module.write_text('invalid python PRIVATE_FIXTURE')
                    failure = call('leverage_map', error=True)
                    self.assertNotIn('PRIVATE_FIXTURE', json.dumps(failure))
                    self.assertEqual(request('ping'), {})
                    module.write_bytes(b"class LeverageError(Exception): pass\n")
                    call('leverage_next', error=True)
                    module.unlink()
                    call('leverage_next', error=True)
                    self.assertIn('tools', request('tools/list'))
                    module.write_bytes(original)
                    self.assertEqual(call('leverage_pool')['status'], 'ok')
                    self.assertEqual(call('leverage_graveyard')['status'], 'ok')
                    self.assertEqual(len(call('leverage_next')['unmeasured_benchmarks']), 1)
                finally:
                    child.stdin.close()
                    child.wait(timeout=6)
                self.assertEqual(child.returncode, 0)


if __name__ == '__main__':
    unittest.main()
