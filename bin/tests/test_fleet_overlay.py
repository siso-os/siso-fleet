"""bin/fleet_overlay.py: where a public script finds its private values, and what happens when there are none."""
import json, os, sys, tempfile, unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'bin'))
import fleet_overlay  # noqa: E402


class Overlay(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def load(self, place):
        with mock.patch.dict(os.environ, SISO_OVERLAY=str(place)):
            return fleet_overlay.load('daily')

    def test_a_file_a_folder_of_files_and_a_checkout_all_work(self):
        inner = self.dir / 'checkout/factory/overlay'
        inner.mkdir(parents=True)
        (inner / 'bin-daily.json').write_text('{"houses": ["ACME"]}')
        for place in (inner / 'bin-daily.json', inner, self.dir / 'checkout'):
            self.assertEqual(self.load(place), {'houses': ['ACME']}, place)

    def test_no_file_or_switched_off_is_empty(self):
        for place in (self.dir, self.dir / 'missing', '', '0', 'none', 'False', os.devnull):
            self.assertEqual(self.load(place), {}, place)

    def test_a_broken_file_is_an_error_not_an_empty_overlay(self):
        (self.dir / 'bin-daily.json').write_text('{')
        with self.assertRaisesRegex(ValueError, 'bin-daily.json is not valid JSON'):
            self.load(self.dir)

    def test_unset_means_this_checkouts_own_files(self):
        env = {k: v for k, v in os.environ.items() if k != 'SISO_OVERLAY'}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(fleet_overlay, 'ROOT', str(self.dir)):
            self.assertEqual(fleet_overlay.load('daily'), {})
            (self.dir / 'factory/overlay').mkdir(parents=True)
            (self.dir / 'factory/overlay/bin-daily.json').write_text('{"a": 1}')
            self.assertEqual(fleet_overlay.load('daily'), {'a': 1})

    def test_every_overlay_here_is_an_object_for_a_script_that_exists(self):
        names = {p.name.rsplit('.', 1)[0] if p.suffix in ('.py', '.mjs') else p.name for p in (ROOT / 'bin').iterdir()}
        for p in ROOT.glob('factory/overlay/bin-*.json'):
            self.assertIsInstance(json.loads(p.read_text(encoding='utf-8')), dict, p.name)
            self.assertIn(p.stem[len('bin-'):], names)


if __name__ == '__main__':
    unittest.main()
