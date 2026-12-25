"""Tests for tools/control_plane/pins.py. Run: python3 -m unittest discover -s bin/tests -p 'test_kit_pins.py'. No network: GitHub is pretended."""
import base64, importlib.machinery, importlib.util, json, os, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
_l = importlib.machinery.SourceFileLoader('siso_kit_rollout_pins', os.path.join(HERE, '..', 'siso-kit-rollout'))
_s = importlib.util.spec_from_loader('siso_kit_rollout_pins', _l)
kr = importlib.util.module_from_spec(_s)
_l.exec_module(kr)
pins = kr.pins

PIN = '{\n  "repo": "e/e",\n  "ref": "' + 'a' * 40 + '",\n  "tag": "v3.19.0",\n  "migrationCutoff": "20261210172159",\n  "tools": { "pgfence": "0.9.0" }\n}\n'
CONF = {'engine': 'e/e', 'pins': [{'repo': 'client/os', 'file': 'bedrock.json', 'every_hours': 24}]}
DONE = [json.dumps({'tag': t, 'repo': 'o/ours', 'step': s}) for t, s in (('v3.9.0', 'done'), ('v3.31.2', 'done'), ('v3.32.1', 'held'))]


class Client:
    """The client's repo on GitHub, in memory. Any call it does not know fails the test."""

    def __init__(self): self.pin, self.pulls, self.wrote, self.branches = PIN, [], [], []

    def __call__(self, *a):
        path, sent = next(x for x in a if x.startswith('repos/')), dict(a[i + 1].split('=', 1) for i, x in enumerate(a) if x == '-f')
        if path.startswith('repos/e/e/commits/v'): return json.dumps({'sha': 'b' * 40})
        path = path.removeprefix('repos/client/os/')
        if 'DELETE' in a: self.branches.remove(path.removeprefix('git/refs/heads/')); return ''
        if 'PUT' in a: self.wrote.append((path, sent['branch'], base64.b64decode(sent['content']).decode())); return '{}'
        if path.startswith('contents/bedrock.json'): return json.dumps({'content': base64.b64encode(self.pin.encode()).decode(), 'sha': 'blob'})
        if path == 'git/ref/heads/main': return json.dumps({'object': {'sha': 'c' * 40}})
        if path.startswith('git/matching-refs/'): return json.dumps(self.branches)
        if path == 'git/refs': self.branches.append(sent['ref'].removeprefix('refs/heads/')); return '{}'
        if path.startswith('pulls?'): return json.dumps(self.pulls[::-1])
        if path == 'pulls':
            self.pulls.append({'number': len(self.pulls) + 1, 'state': 'open', 'title': sent['title'], 'merged_at': None, 'created_at': kr.now(), 'body': sent['body']})
            return json.dumps(self.pulls[-1])
        raise AssertionError(a)

    def close(self, hours, merged):
        self.pulls[-1].update(state='closed', merged_at='x' if merged else None, created_at=f'2026-12-{25 - hours // 24:02}T00:00:00Z')


class Pins(unittest.TestCase):
    def look(self, client, state, lines=DONE):
        for row in state.get('pins', {}).values(): row.pop('looked', None)
        self.assertEqual(pins.tick(client, CONF, state, lines, kr.minutes, kr.Failed), [])
        return state['pins']['client/os']

    def test_it_opens_one_change_to_the_newest_proven_release_and_touches_only_the_pin(self):
        client, state = Client(), {}
        row = self.look(client, state)
        self.assertEqual((row['step'], row['pr']), ('open', 1))
        (path, branch, text), = client.wrote
        self.assertEqual((path, branch), ('contents/bedrock.json', pins.BRANCH))
        self.assertEqual(text, PIN.replace('a' * 40, 'b' * 40).replace('v3.19.0', 'v3.31.2'))
        self.look(client, state)
        self.assertEqual(len(client.pulls), 1, 'an open one is theirs: nothing is pushed to it and no second one is made')
        self.assertIn('client/os: its own pin, v3.19.0, open #1', pins.status(state)[0])

    def test_after_a_landed_one_the_next_waits_its_hours(self):
        client, state = Client(), {}
        self.look(client, state)
        client.pulls[-1].update(state='closed', merged_at='x')
        self.assertEqual(self.look(client, state)['step'], 'resting')
        client.close(48, merged=True)
        self.assertEqual((self.look(client, state)['step'], len(client.pulls), client.branches), ('open', 2, [pins.BRANCH]))

    def test_a_release_they_closed_does_not_come_again_and_the_next_one_does(self):
        client, state = Client(), {}
        self.look(client, state)
        client.close(48, merged=False)
        self.assertEqual((self.look(client, state)['step'], len(client.pulls)), ('refused', 1))
        newer = [*DONE, json.dumps({'tag': 'v3.33.0', 'repo': 'o/ours', 'step': 'done'})]
        self.assertEqual((self.look(client, state, newer)['step'], client.pulls[-1]['title']), ('open', 'Bedrock v3.19.0 to v3.33.0'))

    def test_a_pin_that_is_new_enough_or_no_proven_release_changes_nothing(self):
        client = Client()
        self.assertEqual(self.look(client, {}, [])['step'], 'has it')
        client.pin = PIN.replace('v3.19.0', 'v3.32.0')
        self.assertEqual(self.look(client, {})['step'], 'has it')
        self.assertEqual((client.pulls, client.branches), ([], []))

    def test_a_pin_it_cannot_read_is_said_and_never_written(self):
        client = Client()
        client.pin = PIN.replace('"ref"', '"commit"')
        said = pins.tick(client, CONF, {}, DONE, kr.minutes, kr.Failed)
        self.assertIn('"ref" stands 0 times', said[0])
        self.assertEqual((client.wrote, client.branches), ([], []))


if __name__ == '__main__':
    unittest.main()
