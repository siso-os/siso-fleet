"""Tests for bin/tailnet.py. Run: python3 -m unittest discover -s bin/tests -p 'test_tailnet.py'. No network: the
tailscale status, the T3 links and the probe are injected."""
import importlib.util, os, sys, unittest
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location('tailnet', os.path.join(HERE, '..', 'tailnet.py'))
tailnet = importlib.util.module_from_spec(spec); spec.loader.exec_module(tailnet)
NOW = datetime(2026, 12, 3, 0, 0, tzinfo=timezone.utc)

STATUS = {
    'MagicDNSSuffix': 'tail1234.ts.net',
    'Self': {'HostName': 'laptop', 'DNSName': 'laptop.tail1234.ts.net.', 'OS': 'linux', 'Online': True,
             'UserID': 1},
    'User': {'1': {'LoginName': 'owner@'}, '2': {'LoginName': 'tagged-devices'}},
    'Peer': {
        'a': {'HostName': 'Alice’s MacBook Pro', 'DNSName': 'alices-macbook-pro.tail1234.ts.net.', 'OS': 'macOS',
              'Online': True, 'UserID': 1},
        'b': {'HostName': 'Office Mac mini', 'DNSName': 'office-mac-mini.tail1234.ts.net.', 'OS': 'macOS',
              'Online': True, 'UserID': 1},
        'c': {'HostName': 'siso-vps', 'DNSName': 'siso-vps.tail1234.ts.net.', 'OS': 'linux', 'Online': False,
              'LastSeen': '2026-10-10T01:00:00Z', 'UserID': 1},
        'd': {'HostName': 'Bob’s Mac mini', 'DNSName': 'bobs-mac-mini.tail5678.ts.net.', 'OS': 'macOS',
              'Online': True, 'UserID': 2},
    }}
LINKS = ({'alicesmacbookpro': {'status': 'unreachable', 'expires': '2026-12-19T00:00:00Z'},
          'officemacmini': {'status': 'reachable', 'expires': '2027-01-01T00:00:00Z'},
          'bobsmacmini': {'status': 'reachable', 'expires': '2027-01-01T12:00:00Z'}},
         {'alicesmacbookpro': '2027-01-01T00:00:00Z'})
ROSTER = {'ssh_alias': {'alices-macbook-pro': 'alice-mac'}}


def fake_probe(seen):
    def probe(p, alias):
        seen.append((p['name'], alias))
        if not (p['self'] or p['shared_in'] or not p['online']):
            p.update(t3_port=None, ssh_alias=alias or p['name'], ssh='refused (publickey)')
        return p
    return probe


class Network(unittest.TestCase):
    def setUp(self):
        self.seen = []
        self.d = tailnet.network(ROSTER, STATUS, LINKS, fake_probe(self.seen), NOW)
        self.by = {p['name']: p for p in self.d['devices']}

    def test_every_device_one_line_self_first_shared_last(self):
        names = [p['name'] for p in self.d['devices']]
        self.assertEqual(names[0], 'laptop')
        self.assertEqual(names[-1], 'bobs-mac-mini.tail5678.ts.net')
        lines = tailnet.render(self.d)
        self.assertEqual(lines[0], 'network: 4 of 5 tailnet devices online')
        self.assertEqual(len(lines), 6)

    def test_links_match_by_label_both_ways(self):
        alice = self.by['alices-macbook-pro']
        self.assertEqual(alice['t3_out']['status'], 'unreachable')
        self.assertEqual(alice['t3_out']['days'], 16.0)
        self.assertEqual(alice['t3_in']['days'], 29.0)
        line = tailnet.line(alice)
        self.assertIn('→ unreachable, 16.0 d; ← 29.0 d', line)
        self.assertIn('ssh alice-mac: refused (publickey)', line)
        self.assertEqual(self.by['siso-vps']['t3_out'], 'none')

    def test_shared_in_and_offline_are_not_probed(self):
        shared = self.by['bobs-mac-mini.tail5678.ts.net']
        self.assertTrue(shared['shared_in'])
        self.assertNotIn('ssh', shared)
        self.assertIn('shared in (tagged-devices), not probed', tailnet.line(shared))
        self.assertIn('offline since 2026-10-10', tailnet.line(self.by['siso-vps']))
        self.assertNotIn('ssh', self.by['siso-vps'])

    def test_roster_alias_used_else_tailnet_name(self):
        self.assertIn(('alices-macbook-pro', 'alice-mac'), self.seen)
        self.assertIn(('office-mac-mini', None), self.seen)
        self.assertEqual(self.by['office-mac-mini']['ssh_alias'], 'office-mac-mini')

    def test_unreadable_sources_say_so(self):
        d = tailnet.network(ROSTER, False, (None, None), fake_probe([]), NOW)
        self.assertFalse(d['tailnet_read']); self.assertIn('could not be read', tailnet.render(d)[0])
        d = tailnet.network(ROSTER, STATUS, (None, None), fake_probe([]), NOW)
        self.assertIn('(T3 links unread)', tailnet.render(d)[0])
        self.assertIn('T3 unread', tailnet.line(d['devices'][1]))


class Norm(unittest.TestCase):
    def test_names_match(self):
        self.assertEqual(tailnet.norm('Alice’s MacBook Pro'), tailnet.norm('alices-macbook-pro.tail1234.ts.net.'))


if __name__ == '__main__':
    unittest.main()
