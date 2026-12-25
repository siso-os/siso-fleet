"""Whose fault is a red answer, and who goes again. proofs/again-core holds that rule in Rattle, proved; `answers.bin` is its answer to every question
there is, and tools/control_plane/again.py reads only that. The proof runs with siso-ecosystem's packages/formal/prove-core.sh.
The second test puts mends that this rule needed, of 15 to 25 December 2026, to it again: what the code did then must not be what it says."""
import hashlib
import os
from pathlib import Path
import platform
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'tools'))
from control_plane.again import ANSWERS, AUTHOR, LATER, LEAVE, NOW, PERSON, SOON, WHEN_MAIN_MOVES, again  # noqa: E402

PROVED = '73ef51309720fb7f5f079a7834a3a908ab7243c5b7958a49a21a5d122a44e640'
# prove-core.sh puts programs with a planted mistake here: this file must then be red.
PROGRAM = os.environ.get('PROGRAM') or (
    ROOT / 'proofs/again-core/again-linux-x64' if (sys.platform, platform.machine()) == ('linux', 'x86_64') else None)

# commit, what happened, the facts, what the code did, what the rule says
MENDS = [
    ('f5a83c9', 'two different tests fell, one after the other', dict(said='own check', patient=True, same=False), AUTHOR, LATER),
    ('ee2fba3', 'one check stalled on a busy machine, the release was thrown out for good', dict(said='own check', doubt=True), AUTHOR, NOW),
    ('03c4646', 'the door was shut for a red main', dict(said='main is red', red=True), LATER, WHEN_MAIN_MOVES),
    ('03c4646', 'the box did not answer', dict(said='machine'), LATER, SOON),
    ('64517e5', 'red on main, green on the pull request, the same files', dict(said='own check', doubt=True, most=1), AUTHOR, NOW),
    ('577c93f', 'another change landed in the last second', dict(said='main moved'), LATER, NOW),
    ('e53c26a', 'it clashed with one ahead of it in the queue', dict(said='clashes in the queue', most=1), LEAVE, WHEN_MAIN_MOVES),
    ('9a0c08a', 'a person had taken it out', dict(said='machine', theirs=True, most=1), NOW, LEAVE),
    ('5e9be4f', 'another change fell with the same words', dict(said='own check', without='fails too', most=1), AUTHOR, WHEN_MAIN_MOVES),
    ('48bc500', 'the runner went away', dict(said='machine', most=1), LEAVE, NOW),
    ('9126fed', 'it conflicts with main, and the machine failed too', dict(said='conflicts with main', most=1), NOW, AUTHOR),
    ('e4cd551', 'nothing passed and nobody was to blame', dict(said='machine'), NOW, SOON),
    ('4207651', 'the lander said nothing', dict(said='nothing'), AUTHOR, LATER),
    ('d3ac869', 'main red on a test that falls now and then', dict(said='own check', doubt=True, most=1), PERSON, NOW),
    ('7d2a219', 'the change ahead had not passed that job either', dict(said='own check', without='nobody can tell'), AUTHOR, PERSON),
    ('3605670', 'somebody stopped the check', dict(said='machine', most=1), AUTHOR, NOW),
    ('client 536e755', 'the same box failed it without the change too', dict(said='own check', without='fails too'), AUTHOR, WHEN_MAIN_MOVES),
    ('client ef6a86b', 'it could not be tried without the change', dict(said='own check', without='nobody can tell'), AUTHOR, PERSON),
    ('client e728a47', 'a test that is red on main as well', dict(said='own check', without='fails too'), AUTHOR, WHEN_MAIN_MOVES),
]


class AgainProof(unittest.TestCase):
    def test_the_table_is_the_proved_programs(self):
        self.assertEqual(hashlib.sha256(ANSWERS).hexdigest(), PROVED)
        if PROGRAM:
            said = subprocess.run([str(PROGRAM)], capture_output=True, timeout=20, check=True).stdout
            self.assertEqual(len(said), len(ANSWERS))
            self.assertEqual([i for i, (x, y) in enumerate(zip(said, ANSWERS)) if x != y][:5], [], 'these questions have another answer')

    def test_what_went_wrong_cannot_be_answered_again(self):
        for commit, what, facts, did, says in MENDS:
            with self.subTest(commit, what=what):
                self.assertEqual(again(**facts), says)
                self.assertNotEqual(did, says)

    def test_each_fact_is_asked_in_its_own_place(self):
        """The table is read by place: two facts that changed places would give a proved answer to another question."""
        for facts, says in ((dict(said='own check', same=True, patient=True), AUTHOR), (dict(said='own check', patient=True), LATER),
                            (dict(said='own check', doubt=True), NOW), (dict(said='own check', doubt=True, gone=1), AUTHOR),
                            (dict(said='main is red', red=None), SOON), (dict(said='main is red'), NOW),
                            (dict(said='clashes in the queue', moved=True), NOW), (dict(said='clashes in the queue', moved=True, red=True), WHEN_MAIN_MOVES),
                            (dict(said='machine', gone=2, most=3), NOW), (dict(said='machine', gone=3, most=2), PERSON), (dict(said='machine', gone=9, most=3), PERSON),
                            (dict(said='own check', without='passes'), AUTHOR), (dict(said='conflicts with main', theirs=True), LEAVE)):
            with self.subTest(**facts):
                self.assertEqual(again(**facts), says)
        for wrong in (dict(most=4), dict(gone=-1), dict(without='perhaps')):
            with self.assertRaises(ValueError):
                again('machine', **wrong)


if __name__ == '__main__':
    unittest.main()
