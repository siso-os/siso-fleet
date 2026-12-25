#!/usr/bin/env python3
"""Yesterday's CI in a few numbers per repo, kept on the Mini for the house's status command: runner hours, the share thrown away, the wait
for a runner, a green round's time, and what landed. Read-only on GitHub.

Usage: ci-yesterday.py [YYYY-MM-DD]   (default yesterday, UTC)
       ci-yesterday.py dearest        the ten checks that took most machine time in Bedrock and the box repo that day, and who is on each
Counting is bin/ci-profile.py's and bin/ship-times.py's; this only keeps the answers. Writes one file per day and
newest.json in ~/.local/state/ci-yesterday. Run each morning by files/mini/com.siso.ci-yesterday.plist. The laptop's
daily page (bin/daily.py) counts the same things, but nothing can ask the laptop while it is shut.
A repo that can't be read is written down with why, never as zero. The box repo's (`box_repo` in the overlay) full proof runs on our own boxes and leaves
no run on GitHub, so its CI hours read "none on GitHub", beside what landed.
"""
import importlib.util, json, os, re, sys
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime as D, timedelta, timezone
from pathlib import Path
from statistics import median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_overlay  # noqa: E402

HERE = Path(__file__).resolve().parent
OUT = Path.home() / '.local/state/ci-yesterday'
CONFIG = fleet_overlay.load('ci-yesterday')
BEDROCK, BOX_REPO = 'siso-os/siso-ecosystem', CONFIG.get('box_repo')   # BOX_REPO: the repo checked on our own test box
REPOS = [*CONFIG.get('repos', []), BEDROCK, 'sisodias/siso-omarchy']
BOX = Path.home() / '.local/state/ci-boxes/checks.jsonl'  # what each part of BOX_REPO's check took on its box
SAMPLE = 60   # runs read job by job, as bin/ci-profile.py does


def tool(name):
    spec = importlib.util.spec_from_file_location(name.replace('-', '_'), HERE / f'{name}.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def one(repo, day, ci, ship):
    """The day's numbers for one repo, or {'error': why}."""
    try:
        runs, jobs, _, meta = ci.fetch(repo, [day], SAMPLE)
        o = ci.profile(runs, jobs, 0, 1)
        ready = ship.measure(repo, None, [day])[day]
        return {'runs': o['runs'], 'by_result': o['by_result'], 'runner_h': round(o['runner_min_day'] / 60, 1),
                'thrown_away': o['thrown_away_share'], 'wait_min': o['wait_p50'], 'round_s': o['check_p50_s'],
                'landed': ready['landed'], 'ready_min': round(median(ready['ready_mins']), 1) if ready['ready_mins'] else None,
                'capped': meta['capped'],
                'jobs': {j['name']: round(o['runner_min_day'] * 60 * j['share']) for j in o['top_jobs']}}
    except Exception as e:
        return {'error': f'{type(e).__name__}: {e}'[:200]}


def on_the_box(lines, day):
    """{part: seconds} of one day of the box repo's checks. A check stopped before its parts were known is not in it."""
    took = Counter()
    for r in map(json.loads, lines):
        if D.fromtimestamp(r['at'], timezone.utc).strftime('%Y-%m-%d') == day:
            took.update(r.get('parts', {}))
    return dict(took)


def dearest(took, open_prs):
    """The ten that took most time of {repo: {check: seconds}}, dearest first, each with the open pull requests that name it."""
    rows = sorted(((s, repo, name) for repo, checks in took.items() for name, s in checks.items()), reverse=True)[:10]
    names = lambda title, name: re.search(rf'(?<![\w-]){re.escape(name)}(?![\w-])', title, re.I)
    return [{'check': name, 'repo': repo, 'machine_s': s, 'on_it': [n for n, title in open_prs.get(repo, []) if names(title, name)]} for s, repo, name in rows]


def show(doc):
    print(f"The ten dearest checks of {doc['day']}, in machine seconds (elapsed on the machine, not processor time):")
    for i, r in enumerate(doc['dearest'], 1):
        print(f"{i:3}. {r['machine_s']:7} s  {r['check']:18} {r['repo'].split('/')[1]:15} " + (', '.join(f'#{n}' for n in r['on_it']) or 'nobody'))


def main(argv):
    if argv == ['dearest']:
        show(json.loads((OUT / 'newest.json').read_text(encoding='utf-8')))
        return 0
    day = argv[0] if argv else (D.now(timezone.utc) - timedelta(days=1)).strftime('%Y-%m-%d')
    ci, ship = tool('ci-profile'), tool('ship-times')
    with ThreadPoolExecutor(len(REPOS)) as pool:
        got = dict(zip(REPOS, pool.map(lambda r: one(r, day, ci, ship), REPOS)))
    took = {BEDROCK: got[BEDROCK].get('jobs', {})}
    if BOX_REPO:
        took[BOX_REPO] = on_the_box(BOX.read_text().splitlines(), day) if BOX.exists() else {}
    titles = lambda repo: [(p['number'], p['title']) for p in json.loads(ci.gh('pr', 'list', '-R', repo, '--limit', '100', '--json', 'number,title'))]
    doc = {'schema': 'ci-yesterday/1', 'day': day, 'at': D.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'repos': got,
           'dearest': dearest(took, {repo: titles(repo) for repo in took})}
    OUT.mkdir(parents=True, exist_ok=True)
    for name in [f'{day}.json'] + ([] if argv else ['newest.json']):
        tmp = OUT / f'.{name}.{os.getpid()}'
        tmp.write_text(json.dumps(doc, indent=1) + '\n', encoding='utf-8')
        tmp.replace(OUT / name)
    print(json.dumps(doc, indent=1))
    return 1 if all('error' in v for v in got.values()) else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
