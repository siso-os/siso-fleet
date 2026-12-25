#!/usr/bin/env python3
"""Measure how long each repo takes to ship, from GitHub history. Read-only on GitHub.

Usage: ship-times.py [days]   (default 14)
Writes factory/ship-times.json: one entry per repo (`houses`) per UTC day. bin/daily.py shows it as "How fast work lands". Each run re-measures the last
`days` days and keeps older days, so a missed day fills in on the next run. No timer is needed.

Per day: PRs landed, hours from PR opened to landed, minutes from ready (opened, or no longer a draft) to landed,
CI runs, CI runs thrown away (cancelled), and CI wall minutes for each run that finished. The raw lists are kept so any
window can be re-cut later.
"""
import json, os, statistics as st, subprocess, sys
from datetime import datetime as D, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'ship-times.json')
# ci: the workflow file whose runs count as "the CI run"; None when the house's tests don't reach GitHub (its suite is
# then read from its release rows by bin/releases.py). A full proof that runs on our own box leaves no run here either.
HOUSES = {
    **fleet_overlay.load('ship-times').get('houses', {'SISO': {'repo': 'sisodias/siso', 'ci': 'checks.yml'}}),
    'Bedrock': {'repo': 'siso-os/siso-ecosystem', 'ci': 'verify.yml'},
}
READY = '''query($q: String!, $endCursor: String) {
  search(query: $q, type: ISSUE, first: 100, after: $endCursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { number timelineItems(itemTypes: READY_FOR_REVIEW_EVENT, last: 1) {
      nodes { ... on ReadyForReviewEvent { createdAt } } } } } } }'''
p = lambda s: D.fromisoformat(s.replace('Z', '+00:00'))


def gh(*args):
    r = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout


def ready_at(repo, since):
    """When each landed PR last stopped being a draft, by number. One that never was a draft is not in it."""
    rows = gh('api', 'graphql', '--paginate', '-f', f'query={READY}', '-f', f'q=repo:{repo} is:pr is:merged merged:>={since}', '--jq',
              '.data.search.nodes[] | select(.timelineItems.nodes | length > 0) | [.number, .timelineItems.nodes[-1].createdAt] | @tsv')
    return {int(n): at for n, at in (line.split('\t') for line in rows.splitlines())}


def measure(repo, ci, window):
    since = window[-1]
    prs = json.loads(gh('pr', 'list', '--repo', repo, '--state', 'merged', '--search', f'merged:>={since}',
                        '--limit', '1000', '--json', 'number,createdAt,mergedAt'))
    ready = ready_at(repo, since)
    out = {d: {'landed': 0, 'hours': [], 'ready_mins': []} for d in window}
    for x in prs:
        d = x['mergedAt'][:10]
        if d in out:
            out[d]['landed'] += 1
            out[d]['hours'].append((p(x['mergedAt']) - p(x['createdAt'])).total_seconds() / 3600)
            out[d]['ready_mins'].append((p(x['mergedAt']) - p(ready.get(x['number'], x['createdAt']))).total_seconds() / 60)
    jq = '.workflow_runs[] | [.status, (.conclusion // ""), .created_at, .updated_at] | @tsv'
    for d in window:
        mins, runs, cancelled = [], 0, 0
        path = f'/repos/{repo}/actions/workflows/{ci}/runs?created={d}&per_page=100'
        for line in (gh('api', path, '--paginate', '--jq', jq).splitlines() if ci else []):
            status, concl, created, updated = line.split('\t')
            runs += 1
            cancelled += concl == 'cancelled'
            if status == 'completed' and concl in ('success', 'failure'):
                mins.append((p(updated) - p(created)).total_seconds() / 60)
        h = sorted(round(x, 2) for x in out[d]['hours'])
        out[d].update(
            ready_mins=sorted(round(m, 1) for m in out[d]['ready_mins']), hours=h, median_h=round(st.median(h), 2) if h else None,
            ci_runs=runs if ci else None, ci_cancelled=cancelled if ci else None,
            ci_mins=sorted(round(m, 1) for m in mins) if ci else None)
    return out


def main(days):
    today = D.now(timezone.utc).date()
    window = [(today - timedelta(days=i)).isoformat() for i in range(days)]
    data = json.load(open(OUT)) if os.path.exists(OUT) else {'houses': {}}
    for house, cfg in HOUSES.items():
        try:
            fresh = measure(cfg['repo'], cfg['ci'], window)
        except Exception as e:  # a house we can't read is reported, never guessed
            print(f'{house}: BLOCKED ({e})')
            continue
        h = data['houses'].setdefault(house, {'days': {}})
        h.update(repo=cfg['repo'], ci=cfg['ci'])
        h['days'].update(fresh)
        h['days'] = dict(sorted(h['days'].items()))
        last7 = [fresh[d] for d in window[:7]]
        print(f"{house}: last 7 days landed {sum(x['landed'] for x in last7)}, "
              f"CI runs {sum(x['ci_runs'] or 0 for x in last7)}, thrown away {sum(x['ci_cancelled'] or 0 for x in last7)}")
    data['measured_at'] = D.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ')
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False)
    print(OUT)


if __name__ == '__main__':
    main(int(sys.argv[1]) if len(sys.argv) > 1 else 14)
