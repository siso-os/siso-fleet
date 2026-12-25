"""A change was turned away. Whose fault is that, and does it go again? The one place that says so, for everything here that lands a change.

The rule is proofs/again-core, proved in Rattle: nobody is blamed for main, the machine or somebody else's change; what goes again by itself has a
reason and an end. `answers.bin` is that program's answer to every question there is, so nothing here can answer otherwise. Its test holds the two
together. The caller brings the facts and does what the answer says."""
from pathlib import Path

ANSWERS = (Path(__file__).resolve().parents[2] / 'proofs/again-core/answers.bin').read_bytes()
SAID = ('nothing', 'own check', 'machine', 'main is red', 'main moved', 'clashes in the queue', 'conflicts with main')
WITHOUT = ('not looked', 'passes', 'fails too', 'nobody can tell')
NOW, SOON, LATER, WHEN_MAIN_MOVES, AUTHOR, PERSON, LEAVE = 'now', 'soon', 'later', 'when main moves', 'its author', 'a person', 'leave it'
WORDS = (LEAVE, NOW, SOON, LATER, WHEN_MAIN_MOVES, AUTHOR, PERSON)


def again(said, without='not looked', *, theirs=False, same=False, patient=False, doubt=False, red=False, moved=False, gone=0, most=0):
    """`said`: what turned it away. `without`: does the same fail without this change? `theirs`: a person closed it, pushed to it or took it out.
    `same`: it failed the same way before. `patient`: another fault than last time gets another go here. `doubt`: one red is not believed alone.
    `red`: main now, None when nobody can say. `moved`: main, or the queue, is another one since. `gone`: how often it went again already for a
    fault not its own, of at `most` so many (3 is the highest, 0 is no end)."""
    if not 0 <= most <= 3 or gone < 0:
        raise ValueError(f'gone {gone} of at most {most}')
    at = 0
    for value, size in ((SAID.index(said), 7), (WITHOUT.index(without), 4), (bool(theirs), 2), (bool(same), 2), (bool(patient), 2), (bool(doubt), 2),
                        (2 if red is None else int(bool(red)), 3), (bool(moved), 2), (min(gone, 3), 4), (most, 4)):
        at = at * size + value
    return WORDS[ANSWERS[at]]
