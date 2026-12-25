"""Tests for bin/t3-link-renew. Run: python3 -m unittest discover -s bin/tests -p 'test_t3_link_renew.py'.
No network: a fake `t3` on PATH reads its links from a JSON file, and the "local T3 server" is a loopback HTTP
server in this process that slides a link when it gets the forwarded t3_environment_read, as T3 does."""
import http.server, json, os, shutil, subprocess, sys, tempfile, threading, unittest
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import inproc  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, '..', 't3-link-renew')
TOKEN = 'tok_' + 'ab12' * 10
CODE = 'PAIRCODE7XQ2'


def read(path):
    with open(path) as f:
        return f.read()


def write(path, text):
    with open(path, 'w') as f:
        f.write(text)


at = lambda days: (datetime.now(timezone.utc) + timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S.000Z')

FAKE_T3 = r'''#!/usr/bin/env python3
import json, os, sys
state = os.environ['FAKE_T3_STATE']
d = json.load(open(state))
a = sys.argv[1:]
with open(state + '.calls', 'a') as f:
    f.write(' '.join(a) + '\n')
if a[:3] == ['environment', 'list', '--json']:
    print(json.dumps(d['links']))
elif a[:4] == ['auth', 'session', 'list', '--json']:
    print(json.dumps(d['sessions']))
elif a[:3] == ['auth', 'session', 'issue']:
    print(json.dumps({'sessionId': 'sess-1', 'token': d['token'], 'subject': 'mcp-client',
                      'pairingCode': d['code'], 'expiresAt': '2099-01-01T00:00:00Z'}))
elif a[:3] == ['auth', 'session', 'revoke']:
    print('Revoked ' + a[3])
else:
    print('unknown ' + ' '.join(a), file=sys.stderr); sys.exit(1)
'''


class FakeServer(http.server.BaseHTTPRequestHandler):
    state = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['content-length'])))
        assert self.headers['authorization'] == 'Bearer ' + TOKEN
        reply = {'jsonrpc': '2.0', 'id': body.get('id'), 'result': {}}
        if body.get('method') == 'tools/call':
            env = body['params']['arguments']['environmentId']
            d = json.loads(read(self.state))
            for link in d['links']:
                if link['environmentId'] == env and link.get('slides', True):
                    link['expiresAt'] = at(30)
            write(self.state, json.dumps(d))
            reply['result'] = {'content': [{'type': 'text', 'text': f'environment {env} token {TOKEN}'}]}
        self.reply(reply)

    def do_GET(self):   # the far side's public descriptor
        self.reply({'label': 'far', 'serverVersion': '0.1.11-nightly.20261117.4825'})

    def reply(self, reply):
        out = json.dumps(reply).encode()
        self.send_response(200)
        self.send_header('content-type', 'application/json')
        self.send_header('mcp-session-id', 'mcp-1')
        self.send_header('content-length', str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def link(env, label, days, status='reachable', slides=True):
    return {'environmentId': env, 'label': label, 'urls': ['http://x:3773'], 'access': 'full-access',
            'expiresAt': at(days), 'status': status, 'slides': slides}


class T3LinkRenewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.bin = os.path.join(self.tmp, 'bin'); os.makedirs(self.bin)
        self.state = os.path.join(self.tmp, 'fake.json')
        fake = os.path.join(self.bin, 't3')
        write(fake, FAKE_T3); os.chmod(fake, 0o755)
        self.server = http.server.HTTPServer(('127.0.0.1', 0), type('H', (FakeServer,), {'state': self.state}))
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        userdata = os.path.join(self.tmp, '.t3', 'userdata'); os.makedirs(userdata)
        write(os.path.join(userdata, 'server-runtime.json'),
              json.dumps({'origin': f'http://127.0.0.1:{self.server.server_port}'}))
        self.outputs = []

    def tearDown(self):
        self.server.shutdown(); self.server.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)
        for out in self.outputs:   # no run ever shows a token-like value the fake printed
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(CODE, out)

    def run_it(self, links, *args, sessions=(), path=True, started=False):
        for l in links:
            l['urls'] = [f'http://127.0.0.1:{self.server.server_port}']
        write(self.state, json.dumps({'links': links, 'sessions': list(sessions), 'token': TOKEN, 'code': CODE}))
        env = {'PATH': (self.bin + ':' if path else '') + '/usr/bin:/bin', 'HOME': self.tmp,
               'T3CODE_HOME': os.path.join(self.tmp, '.t3'), 'FAKE_T3_STATE': self.state}
        p = (subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env, timeout=120) if started
             else inproc.run([SCRIPT, *args], text=True, env=env, deep=True))
        saved_path = os.path.join(self.tmp, '.local/state/t3-link-renew/last.json')
        saved = read(saved_path) if os.path.exists(saved_path) else ''
        self.outputs += [p.stdout, p.stderr, saved]
        return p.returncode, p.stdout.strip().splitlines(), json.loads(saved) if saved else None

    def test_twenty_days_is_fine(self):
        code, lines, saved = self.run_it([link('e1', 'Mini', 20)], started=True)
        self.assertEqual(code, 0)
        self.assertIn('→ Mini: 20.0 days left, fine', lines[0])
        self.assertEqual(lines[-1], 'PASS')
        self.assertEqual(saved['links'][0]['action'], 'fine')
        self.assertNotIn('issue', read(self.state + '.calls'))

    def test_five_days_reachable_is_renewed(self):
        code, lines, saved = self.run_it([link('e1', 'Sam', 5)])
        self.assertEqual(code, 0, lines)
        self.assertEqual(saved['links'][0]['action'], 'renewed')
        self.assertGreaterEqual(saved['links'][0]['days'], 29.9)
        self.assertRegex(lines[0], r'^→ Sam: 5\.0 days left before, (29\.9|30\.0) after, renewed$')
        calls = read(self.state + '.calls')
        self.assertIn('auth session revoke sess-1', calls)   # the bearer never outlives the run
        self.assertEqual(lines[-1], 'PASS')

    def test_five_days_unreachable_is_skipped(self):
        code, lines, saved = self.run_it([link('e1', 'Sam', 5, status='unreachable')])
        self.assertEqual(lines[0], '→ Sam: 5.0 days left, skipped: unreachable')
        self.assertEqual(code, 0)
        self.assertNotIn('issue', read(self.state + '.calls'))

    def test_peer_too_old_to_slide_is_failed(self):
        code, lines, saved = self.run_it([link('e1', 'Alex', 5, slides=False)])
        self.assertEqual(saved['links'][0]['action'], 'not extended on use (T3 0.1.11-nightly.20261117.4825): '
                                                      'needs a new pairing code there')
        self.assertEqual(code, 1)
        self.assertTrue(lines[-1].startswith('FAIL: Alex has 5.0 days left'))

    def test_renew_named_link_now_prints_before_and_after(self):
        code, lines, saved = self.run_it([link('e1', 'Owner’s Mac mini', 20), link('e2', 'Sam', 5)],
                                         '--renew', "owner's mac mini")
        self.assertRegex(lines[0], r"^→ Owner’s Mac mini: 20\.0 days left before, (29\.9|30\.0) after, renewed$")
        self.assertEqual(len(saved['links']), 1)   # only the named one
        self.assertIn('auth session revoke sess-1', read(self.state + '.calls'))

    def test_renew_within_a_day_of_thirty_is_not_due(self):
        code, lines, _ = self.run_it([link('e1', 'Mini', 29.6, slides=False)], '--renew', 'all')
        self.assertEqual(lines[0], '→ Mini: 29.6 days left before, 29.6 after, '
                                   'not due: T3 extends a link once it is 1+ day short of 30 days')
        self.assertEqual(code, 0)

    def test_an_attempt_outlives_a_later_run_of_another_link(self):
        links = [link('e1', 'Mini', 20), link('e2', 'Alex', 16, slides=False)]
        self.run_it(links, '--renew', 'Alex')
        self.run_it(links, '--renew', 'Mini')
        _, _, saved = self.run_it(links, '--check')
        self.assertTrue(saved['attempts']['out Alex']['action'].startswith('not extended on use'))
        self.assertEqual(saved['attempts']['out Mini']['action'], 'renewed')
        env = {**os.environ, 'HOME': self.tmp}
        line = subprocess.run([sys.executable, '-c', 'from importlib.machinery import SourceFileLoader as L; '
                               f'm = L("m", {SCRIPT!r}).load_module(); print(m.summary([{{"machine": "Alex", '
                               '"direction": "out", "days": 16.0, "action": "fine"}]))'],
                              capture_output=True, text=True, env=env).stdout.strip()
        self.assertTrue(line.startswith('links: → Alex has 16.0 days left, not extended on use'), line)

    def test_renew_unknown_machine_is_blocked(self):
        code, lines, _ = self.run_it([link('e1', 'Mini', 20)], '--renew', 'Nobody')
        self.assertEqual((code, lines[-1]), (2, 'BLOCKED: no linked machine named Nobody'))

    def test_dry_run_renews_nothing(self):
        code, lines, saved = self.run_it([link('e1', 'Sam', 5)], '--dry-run')
        self.assertEqual(lines[0], '→ Sam: 5.0 days left, would renew')
        self.assertNotIn('issue', read(self.state + '.calls'))

    def test_check_two_days_fails(self):
        code, lines, saved = self.run_it([link('e1', 'Mini', 20), link('e2', 'Sam', 2)], '--check')
        self.assertEqual(code, 1)
        self.assertEqual(lines[-1], 'FAIL: Sam has 2.0 days left')
        self.assertNotIn('issue', read(self.state + '.calls'))
        self.assertEqual(saved['verdict'], lines[-1])

    def test_check_counts_incoming_links(self):
        sessions = [{'sessionId': 's9', 'subject': 'mcp-client', 'client': {'label': 'T3 Code · Sam'},
                     'expiresAt': at(1)},
                    {'sessionId': 's8', 'subject': 'mcp-client', 'client': {'label': 't3 thread cli'},
                     'expiresAt': at(1)}]
        code, lines, _ = self.run_it([link('e1', 'Mini', 20)], '--check', sessions=sessions)
        self.assertIn('← Sam: 1.0 days left, low: renews when that machine next uses it', lines)
        self.assertEqual(lines[-1], 'FAIL: Sam has 1.0 days left')

    def test_cli_missing_is_blocked(self):
        code, lines, saved = self.run_it([link('e1', 'Mini', 20)], '--check', path=False)
        self.assertEqual(code, 2)
        self.assertTrue(lines[-1].startswith('BLOCKED: t3 CLI not found'))
        self.assertEqual(saved['exit'], 2)

    def test_json_output_parses(self):
        code, lines, saved = self.run_it([link('e1', 'Mini', 20)], '--json', '--check')
        doc = json.loads('\n'.join(lines))
        self.assertEqual(doc['verdict'], 'PASS')

    def test_already_expired_peer_warns_in_renew_and_fails_in_check(self):
        links = [link('e1', 'Mini', 20), link('e2', 'Sam', -1.9, status='expired')]
        # Automated renew timer stays green when renewable links are healthy, while surfacing expired peer clearly.
        code, lines, saved = self.run_it(links)
        self.assertEqual(code, 0, lines)
        self.assertIn('WARN: Sam expired (needs manual re-pairing); renewable links healthy', lines[-1])
        self.assertEqual(saved['expiredPeers'], ['Sam'])
        # Explicit --check still exits 1 so audits never silently hide an expired peer.
        code_chk, lines_chk, _ = self.run_it(links, '--check')
        self.assertEqual(code_chk, 1, lines_chk)
        self.assertEqual(lines_chk[-1], 'FAIL: Sam has -1.9 days left')
        # Negative control: an expired peer NEVER masks a real renewal failure on another reachable peer.
        code_bad, lines_bad, _ = self.run_it(
            [link('e1', 'Alex', 5, slides=False), link('e2', 'Sam', -1.9, status='expired')]
        )
        self.assertEqual(code_bad, 1, lines_bad)
        self.assertTrue(lines_bad[-1].startswith('FAIL: Alex has 5.0 days left'))


class SummaryTest(unittest.TestCase):
    """The morning page's one line, from the module's own summary() and daily.py's fleet block."""

    @classmethod
    def setUpClass(cls):
        from importlib.machinery import SourceFileLoader
        cls.m = SourceFileLoader('t3_link_renew', SCRIPT).load_module()
        cls.m.STATE = os.path.join(tempfile.mkdtemp(), 'none.json')

    def row(self, machine, days, action='fine', direction='out'):
        return {'machine': machine, 'direction': direction, 'days': days, 'action': action}

    def test_all_fine_names_the_soonest(self):
        line = self.m.summary([self.row('Mini', 29.4), self.row('Sam', 16.5), self.row('Sam', 30.0, direction='in')])
        self.assertEqual(line, 'links: 3 fine, soonest → Sam in 16.5 days')

    def test_not_extended_link_is_named(self):
        line = self.m.summary([self.row('Mini', 29.4), self.row('Alex', 16.8, 'not extended on use (T3 0.1.11)')])
        self.assertEqual(line, 'links: → Alex has 16.8 days left, not extended on use (T3 0.1.11)')

    def test_low_link_is_named(self):
        line = self.m.summary([self.row('Mini', 2.0), self.row('Sam', 20)])
        self.assertEqual(line, 'links: → Mini has 2.0 days left, fine')

    def test_unreadable_is_could_not_look_never_zero(self):
        real, self.m.outgoing = self.m.outgoing, lambda: (_ for _ in ()).throw(self.m.Blocked('t3 CLI not found'))
        try:
            self.assertEqual(self.m.summary(), 'links: could not look (t3 CLI not found)')
        finally:
            self.m.outgoing = real
        self.assertEqual(self.m.summary([]), 'links: could not look (no links listed)')

    def test_daily_fleet_block_carries_the_line(self):
        sys.path.insert(0, os.path.join(HERE, '..'))
        import daily
        md = daily.fleet_block(get=lambda: (_ for _ in ()).throw(RuntimeError('x')),
                               links=lambda: 'links: 3 fine, soonest → Sam in 16.5 days')
        self.assertIn('links: 3 fine, soonest → Sam in 16.5 days', md)
        self.assertNotIn('links:', ' '.join(daily.fleet_block(get=lambda: (_ for _ in ()).throw(RuntimeError('x')))))
        real = daily.os.path.join
        daily.os.path.join = lambda *a: '/nonexistent/t3-link-renew' if a[-1] == 't3-link-renew' else real(*a)
        try:
            self.assertTrue(daily.links_line().startswith('links: could not look'))
        finally:
            daily.os.path.join = real


class MiniGuidance(unittest.TestCase):
    @unittest.skipUnless(os.path.exists(os.path.join(HERE, '..', '..', 'agents', 'machine-profile.md')),
                         'private repo file absent in public export')
    def test_astra_route_and_seat_writes(self):
        root = os.path.abspath(os.path.join(HERE, "..", ".."))
        model = "gpt-6.3-astra"
        names = [n[len("machine-profile-"):-len(".md")] for n in os.listdir(os.path.join(root, "agents")) if n.startswith("machine-profile-")]
        [other] = set(names) - {"mini"}
        profile, mini, worker = (read(os.path.join(root, "agents", f"machine-profile{n}.md")) for n in ("", "-mini", f"-{other}"))
        self.assertLessEqual(max(len(t.encode()) for t in (profile, mini, worker)), 800)  # every seat loads it on every call
        for text in (profile, mini, worker): self.assertNotIn("Never merge on red", text)  # the stack profile states it, once per seat
        for text in (profile, mini): self.assertRegex(text, rf"(?i)long jobs (go )?to {other}\b")
        for text in (mini, worker): self.assertIn("Never send work to the laptop", text)
        # How to hand work over is the skill's job, which the seat text names; the profile only says where work goes.
        reach = read(os.path.join(root, "kit/skills/machine-reach/SKILL.md"))
        for term in ("delegate_task", "t3_environment_links"):
            self.assertIn(term, reach)
        for path in ("bin/siso-owner-status", "kit/skills/siso-platform-owner/SKILL.md"):
            self.assertIn(model, read(os.path.join(root, path)))

if __name__ == '__main__':
    unittest.main()
