#!/usr/bin/env python3
"""factory row decisions|dumb "<cells after the number, separated by ' | '>"
Adds one row with the next free number, then commits and pushes that one file. Prints the number.
Why: rows numbered by hand collided twice on 1 Dec (two 13s in DECISIONS, two 25s in the register)."""
import pathlib, re, subprocess, sys
R = pathlib.Path(__file__).resolve().parent.parent
FILES = {'decisions': ('factory/DECISIONS.md', 6), 'dumb': ('DUMB-THINGS.md', 7)}
if len(sys.argv) != 3 or sys.argv[1] not in FILES:
    sys.exit(__doc__)
rel, want = FILES[sys.argv[1]]
cells = [c.strip() for c in sys.argv[2].strip().strip('|').split(' | ')]
if len(cells) != want:
    sys.exit(f"{rel} takes {want} cells after the number, got {len(cells)}. Header: " +
             next(l for l in (R / rel).read_text().split('\n') if re.match(r'\| *# *\|', l)))
git = lambda *a: subprocess.run(['git', '-C', str(R), *a], capture_output=True, text=True)
for attempt in range(3):
    git('fetch', '-q'); git('merge', '-q', '--no-edit', 'origin/main')
    p = R / rel
    lines = p.read_text().split('\n')
    rows = [(i, int(m.group(1))) for i, l in enumerate(lines) if (m := re.match(r'\| (\d+) \|', l))]
    n = max(v for _, v in rows) + 1
    lines.insert(max(i for i, _ in rows) + 1, f"| {n} | " + ' | '.join(cells) + ' |')
    p.write_text('\n'.join(lines))
    git('add', rel)
    git('commit', '-q', '-m', f"{rel}: row {n}\n\nCo-Authored-By: Claude Fable 5.2 <noreply@anthropic.com>", '--', rel)
    if git('push', '-q').returncode == 0:
        print(n); sys.exit(0)
    git('reset', '-q', '--soft', 'HEAD~1'); git('restore', '--staged', '--worktree', '--', rel)
sys.exit('push failed three times; nothing written')
