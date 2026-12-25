#!/usr/bin/env python3
"""The same thing fixed twice, per house, from GitHub. Read-only.

Usage: fixed-twice.py [days]   (default 30)
A fix is a landed PR whose title says fix, hotfix, revert, repair, restore or rollback. It re-fixes when it
touches a code file that an earlier fix touched in the 14 days before it (tests, docs, lockfiles and generated files
don't count: they change with every fix, and neither do hub files that more than 3% of all landed PRs touch: two
different bugs in one big file are not one bug fixed twice). Writes factory/fixed-twice.json with every fix, its files and the earlier
fixes it overlaps, so the rule can be re-cut later. Prints the share of fixes that were re-fixes, per house.
"""
import json, os, re, subprocess, sys
from datetime import datetime as D, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'fixed-twice.json')
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 30
NOW = D.now(timezone.utc)
REPOS = {**fleet_overlay.load('fixed-twice').get('repos', {}), 'SISO': 'sisodias/siso'}
FIX = re.compile(r'\b(fix(es|ed)?|hotfix|revert|repair|restore|roll ?back)\b', re.I)
NOISE = re.compile(r'(^|/)(tests?|__tests__|docs?|fixtures?|snapshots?)/|\.(test|spec)\.|\.(md|lock|snap|json)$|'
                   r'(^|/)(package-lock|pnpm-lock|yarn\.lock|bun\.lockb?)|CHANGELOG', re.I)
p = lambda s: D.fromisoformat(s.replace('Z', '+00:00'))


def prs(repo, since):
    """Landed PRs with their files, a day per call (GitHub's query 502s on a busy repo's week), three tries each."""
    out, day = {}, since.date()
    while day <= NOW.date():
        for attempt in range(3):
            r = subprocess.run(['gh', 'pr', 'list', '--repo', repo, '--state', 'merged', '--limit', '500', '--search',
                                f'merged:{day}', '--json', 'number,title,mergedAt,files'],
                               capture_output=True, text=True, timeout=300)
            if r.returncode == 0 and r.stdout.strip():
                break
        else:
            raise RuntimeError(f'{day}: ' + r.stderr.strip()[:200])
        for x in json.loads(r.stdout):
            out[x['number']] = x
        day += timedelta(days=1)
    return sorted(out.values(), key=lambda x: x['mergedAt'])


data = {'measured_at': NOW.strftime('%Y-%m-%dT%H:%MZ'), 'days': DAYS, 'houses': {}}
for house, repo in REPOS.items():
    try:
        all_prs = prs(repo, NOW - timedelta(days=DAYS + 14))
    except Exception as e:
        print(f'{house}: BLOCKED ({e})')
        continue
    touched = {}
    for x in all_prs:
        for f in {f['path'] for f in x.get('files') or []}:
            touched[f] = touched.get(f, 0) + 1
    hubs = {f for f, n in touched.items() if n > max(3, 0.03 * len(all_prs))}
    fixes = []
    for x in all_prs:
        if not FIX.search(x['title']):
            continue
        files = sorted({f['path'] for f in x.get('files') or [] if not NOISE.search(f['path']) and f['path'] not in hubs})
        at = p(x['mergedAt'])
        earlier = [f for f in fixes if at - p(f['merged']) <= timedelta(days=14) and set(f['files']) & set(files)]
        fixes.append({'pr': x['number'], 'merged': x['mergedAt'], 'title': x['title'][:90], 'files': files,
                      'refixes': [f['pr'] for f in earlier],
                      'shared': sorted(set().union(*(set(f['files']) & set(files) for f in earlier)))[:5] if earlier else []})
    window = [f for f in fixes if NOW - p(f['merged']) <= timedelta(days=DAYS)]
    again = [f for f in window if f['refixes']]
    hot = {}
    for f in again:
        for path in f['shared']:
            hot[path] = hot.get(path, 0) + 1
    top = sorted(hot.items(), key=lambda kv: -kv[1])[:3]
    data['houses'][house] = {'repo': repo, 'landed': sum(NOW - p(x['mergedAt']) <= timedelta(days=DAYS) for x in all_prs),
                             'fixes': window, 'refixed': len(again), 'top_files': top,
                             'hubs': sorted(hubs)}
    share = f'{round(100 * len(again) / len(window))}%' if window else 'n/a'
    print(f"{house}: {len(again)} of {len(window)} fixes in {DAYS} d re-fixed code an earlier fix touched ({share}); "
          f"most re-fixed: {', '.join(f'{k} ({v})' for k, v in top) or 'none'}")
json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False)
print(OUT)
