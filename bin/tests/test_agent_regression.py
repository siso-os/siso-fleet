"""A PASS must cover real work (DUMB-THINGS #46, tasks.py fix 3c8e4cd)."""
import io
import json
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import mock_open, patch

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]), *sys.path]):
    import tasks


class LeadSelection(unittest.TestCase):
    def test_unfiltered_check_requires_at_least_one_lead(self):
        for data in ({'leads': []}, {}):
            with (
                self.subTest(data=data),
                patch.object(tasks, 'open', mock_open(read_data=json.dumps(data)), create=True),
                patch.object(tasks, 'LEADS', []),
                patch.object(tasks.pulse, 'connect', return_value=None) as connect,
                redirect_stdout(io.StringIO()) as output,
            ):
                code = tasks.main(['--check'])
                self.assertEqual(code, 1, output.getvalue())
                self.assertNotIn('PASS', output.getvalue())
                self.assertIn('no leads', output.getvalue())
                connect.assert_not_called()

    def check_lead(self, selector):
        lead = {'name': 'Atlas', 'record': 'agent-system.md'}
        healthy = {'name': lead['name'], 'flags': [], 'rows': [], 'unlisted': []}
        output = io.StringIO()
        fleet = mock_open(read_data=json.dumps({'leads': [lead]}))
        with (
            patch.object(tasks, 'open', fleet, create=True),
            patch.object(tasks, 'LEADS', []),
            patch.object(tasks.pulse, 'connect', return_value=None),
            patch.object(tasks, 'read_lead', return_value=healthy),
            redirect_stdout(output),
        ):
            code = tasks.main([selector, '--check'])
        return code, output.getvalue()

    def test_record_stem_matching_no_lead_cannot_pass(self):
        # On 4 Dec the record filename was mistaken for a lead name. No lead was checked.
        code, output = self.check_lead('agent-system')
        self.assertEqual(code, 1, output)
        self.assertNotIn('PASS', output.splitlines())
        self.assertIn('agent-system', output)

    def test_matching_healthy_lead_can_pass(self):
        code, output = self.check_lead('atlas')
        self.assertEqual(code, 0, output)
        self.assertIn('Atlas', output)
        self.assertIn('PASS', output.splitlines())


if __name__ == "__main__":
    unittest.main()
