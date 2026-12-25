import hashlib
import io
import runpy
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

PACK = runpy.run_path(str(Path(__file__).resolve().parents[1] / 'siso-blood-pack'))


class PackTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = PACK['main'].__globals__
        changes = patch.dict(self.env, BIN=self.root / 'bin', STATE=self.root / 'state')
        changes.start()
        self.addCleanup(changes.stop)

    def test_pins(self):
        self.assertEqual(len(PACK['PINS']), 13)
        for pin in PACK['PINS'].values():
            for arch in ['macos-arm64', 'linux-x64']:
                self.assertRegex(pin[arch][1], '^[a-f0-9]{64}$')

    def test_tamper(self):
        with patch('urllib.request.urlopen', return_value=io.BytesIO(b'tampered')):
            with self.assertRaisesRegex(ValueError, 'SHA256 mismatch'):
                PACK['install']('uq', 'url', '0'*64)
        self.assertFalse(list(self.root.iterdir()))

    def test_wrapper(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode='w:gz') as tar:
            info = tarfile.TarInfo('nested/detect-secrets')
            script = b'#!/bin/sh\necho "$@"\n'
            info.size = len(script)
            tar.addfile(info, io.BytesIO(script))
        expected = hashlib.sha256(archive.getvalue()).hexdigest()
        archive.seek(0)
        with patch('urllib.request.urlopen', return_value=archive):
            PACK['install']('bloody-secrets', 'url', expected)
        self.assertTrue(PACK['check']('bloody-secrets', expected))
        wrapper = self.root / 'bin/siso-bloody-secrets'
        self.assertEqual(subprocess.check_output([wrapper, 'scan', 'file']), b'scan -n file\n')
        wrapper.write_text('changed')
        self.assertFalse(PACK['check']('bloody-secrets', expected))

    def test_skip_and_preview(self):
        for system, machine, flags in [('Darwin', 'x86_64', []), ('Linux', 'x86_64', ['--dry-run'])]:
            with patch('platform.system', return_value=system), patch('platform.machine', return_value=machine), \
                    patch('sys.argv', ['pack', '--install', 'uq', *flags]), patch('urllib.request.urlopen') as fetch:
                self.assertEqual(PACK['main'](), 0)
                fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
