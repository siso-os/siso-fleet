#!/usr/bin/env python3
"""Score how ready each house's codebase is for agents, with the published agent-compatibility scanner.

Usage: agent-ready.py
Read-only on the checkouts. Runs the scanner once per house, one at a time (parallel npx runs corrupt
its cache), and writes factory/agent-ready.json: score, level, each pillar, the top problems, per day.
"""
import json, os, subprocess, sys
from datetime import datetime as D, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'agent-ready.json')
H = os.path.expanduser
HOUSES = {
    **{house: H(path) for house, path in fleet_overlay.load('agent-ready').get('houses', {}).items()},
    'SISO': H('~/SISO_Workspace/_data/worktrees/siso/main'),  # a sparse checkout: CI and build may read low
}
data = json.load(open(OUT)) if os.path.exists(OUT) else {}
day = D.now(timezone.utc).strftime('%Y-%m-%d')
for house, path in HOUSES.items():
    r = subprocess.run(['npx', '-y', 'agent-compatibility@latest', '--json', path],
                       capture_output=True, text=True, timeout=600)
    if r.returncode != 0:
        print(f'{house}: BLOCKED ({r.stderr.strip()[-200:]})')
        continue
    s = json.loads(r.stdout)
    data.setdefault(house, {})[day] = {
        'score': s['overallScore'], 'level': s['maturity'],
        'pillars': {p['name']: p['score'] for p in s['pillars']},
        'problems': [x['title'] for x in s['recommendations'][:5]]}
    print(f"{house}: {s['overallScore']}/100, weakest {min(s['pillars'], key=lambda p: p['score'])['name']}")
json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
print(OUT)
