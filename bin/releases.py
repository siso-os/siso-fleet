#!/usr/bin/env python3
"""Each house's release line: when a landed change reached LIVE, which releases broke LIVE, and how long LIVE took to
come back. Read-only everywhere.

Usage: releases.py [days]   (default 30)
Writes factory/releases.json. Raw rows are kept (every release, every change's landed and LIVE times) so any window
can be re-cut later. Times, shas, counts and labels only: no client data.

Which house has which source, and where, is in factory/overlay/bin-releases.json (private). The three kinds of source:
  box-logs     a box's releases.log (one row per release: time, sha, outcome) and the LIVE lines of its walks.log (a walk
               FAIL and the machine's walk-back), over ssh, read-only.
  row-file     a daily copy of the release rows on this machine (PASS/FAIL, sha, time; SUITE rows with start and end).
               Missing file = BLOCKED, never guessed.
  lane-reflog  the `live` lane that a box and its agents run from: each HEAD move in its reflog is one release (decided
               1 Dec: no deploy job or deployment record exists, and this is where a merged change starts running), over
               ssh, read-only.
A change's LIVE time is the first forward release whose GitHub compare from the release before it contains the
change's merge commit. LIVE moving backward (compare says "behind") counts as the release before it breaking LIVE.
"""
import json, os, re, subprocess, sys
from datetime import datetime as D, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'releases.json')
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 30
NOW = D.now(timezone.utc)
SINCE = NOW - timedelta(days=DAYS)
p = lambda s: D.fromisoformat(s.replace('Z', '+00:00'))
iso = lambda t: t.strftime('%Y-%m-%dT%H:%M:%SZ')

# Outcome words. OK: LIVE now runs this sha. BROKE: LIVE ran it and a machine had to put the last one back.
# Anything else (refused, guard-refused, host-install-failed, kept:<who>, ...) never swapped LIVE.
OK = {'ok', 'PASS'}
BROKE = {'api-unhealthy', 'api-rolled-back', 'api-rollback-failed', 'FAIL-ROLLED-BACK'}


def sh(cmd, timeout=60):
    env = dict(os.environ, GIT_PAGER='cat', PAGER='cat', LESS='-FRX')
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL, env=env)
    if r.returncode != 0:
        raise RuntimeError((r.stderr or r.stdout).strip()[:300])
    return r.stdout


def gh_json(path):
    return json.loads(sh(['gh', 'api', path]))


def box_logs(house, cfg):
    ssh = ['ssh', '-T', '-o', 'ConnectTimeout=10', '-o', 'BatchMode=yes', cfg['ssh']]
    rel = sh(ssh + [f"export GIT_PAGER=cat PAGER=cat LESS=-FRX; sudo -n cat {cfg['folder']}/releases.log"])
    walks = sh(ssh + [f"export GIT_PAGER=cat PAGER=cat LESS=-FRX; sudo -n grep 'walk-gate LIVE box' {cfg['folder']}/walks.log"])
    rows = []
    for line in rel.splitlines():
        f = line.split()
        if len(f) >= 3 and re.fullmatch(r'[0-9a-f]{7,40}', f[1]):
            rows.append({'at': f[0], 'sha': f[1], 'outcome': f[2]})
    # The walk-gate's own verdicts on LIVE: a FAIL, then the time LIVE was walked back.
    events = []
    for line in walks.splitlines():
        m = re.match(r'(\S+) walk-gate LIVE box ([0-9a-f]+): (walk FAIL|walked back to ([0-9a-f]+))', line)
        if m:
            events.append({'at': m.group(1), 'sha': m.group(2),
                           'kind': 'walk-fail' if m.group(3) == 'walk FAIL' else 'walked-back', 'to': m.group(4)})
    return rows, events


def row_file(house, cfg):
    path = os.path.expanduser(cfg['path'])
    if not os.path.exists(path):
        raise RuntimeError(f"no {path}: {cfg['written_by']} writes it")
    rows, suites = [], []
    for line in open(path, encoding='utf-8'):
        f = line.split()
        if f[:1] == ['SUITE'] and len(f) >= 5:  # SUITE <sha> <start> <end> PASS|FAIL (start includes queue wait)
            suites.append({'sha': f[1][:10], 'start': f[2], 'end': f[3], 'outcome': f[4] if len(f) > 4 else None,
                           'mins': round((p(f[3]) - p(f[2])).total_seconds() / 60, 1)})
            continue
        # PASS released <sha> <utc> (...) | PASS deployed <sha> <utc> | FAIL <sha> <utc>: ... ROLLED BACK ...
        m = re.match(r'(PASS|FAIL)\b.*?\b([0-9a-f]{7,40})\b.*?(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)', line)
        if m:
            out = m.group(1)
            row = {'at': m.group(3), 'sha': m.group(2), 'outcome': out}
            if out == 'FAIL' and 'ROLLED BACK' in line:
                row['outcome'] = 'FAIL-ROLLED-BACK'
                secs = re.search(r'ROLLED BACK (\d+)s', line)  # absent before 1 Dec
                if secs:
                    row['restore_min'] = round(int(secs.group(1)) / 60, 1)
            rows.append(row)
    data.setdefault('suites', {})[house] = suites
    return sorted(rows, key=lambda r: r['at']), []


def lane_reflog(house, cfg):
    out = sh(['ssh', '-T', '-o', 'ConnectTimeout=10', '-o', 'BatchMode=yes', cfg['ssh'],
              f'export GIT_PAGER=cat PAGER=cat LESS=-FRX; git -C {cfg["lane"]} reflog --date=iso-strict --format="%gd %H"'])
    rows = []
    for line in out.splitlines():
        m = re.match(r'HEAD@\{(\S+)\} ([0-9a-f]{40})', line)
        if m:
            rows.append({'at': p(m.group(1)).astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                         'sha': m.group(2)[:10], 'outcome': 'ok'})
    return sorted(rows, key=lambda r: r['at']), []


def shipped(repo, base, head, cache):
    """GitHub compare base...head: (status, [commit shas]). Cached forever: a pair of shas never changes."""
    key = f'{base}...{head}'
    if key not in cache:
        shas, status, page = [], None, 1
        while True:
            try:
                c = gh_json(f'/repos/{repo}/compare/{key}?per_page=100&page={page}')
            except RuntimeError as e:
                cache[key] = {'status': 'unknown', 'error': str(e)[:120], 'shas': []}
                return cache[key]
            status = c['status']
            shas += [x['sha'] for x in c['commits']]
            if len(c['commits']) < 100 or len(shas) >= c['total_commits']:
                break
            page += 1
        cache[key] = {'status': status, 'shas': shas}
    return cache[key]


def measure(house, repo, rows, events, cache):
    rows = [r for r in rows if p(r['at']) >= SINCE - timedelta(days=3)]  # a little earlier, for the first base
    prs = json.loads(sh(['gh', 'pr', 'list', '--repo', repo, '--state', 'merged', '--search',
                         f'merged:>={(SINCE - timedelta(days=3)).date()}', '--limit', '2000',
                         '--json', 'number,mergedAt,mergeCommit'], timeout=240))
    by_commit = {x['mergeCommit']['oid']: x for x in prs if x.get('mergeCommit')}
    live, broke, prev = {}, [], None
    for r in rows:
        if r['outcome'] in BROKE:
            # The release script put LIVE back itself; when the swap began isn't logged, so minutes stay unknown.
            broke.append({'sha': r['sha'], 'at': r['at'], 'how': r['outcome'], 'back_at': None, 'by': 'machine',
                          'restore_min': r.get('restore_min')})
        if r['outcome'] not in OK:
            continue
        if prev and prev['sha'] != r['sha']:
            c = shipped(repo, prev['sha'], r['sha'], cache)
            r['compare'] = c['status']
            if c['status'] == 'behind':  # LIVE went back: the release before this one broke something
                broke.append({'sha': prev['sha'], 'at': prev['at'], 'how': 'LIVE moved back', 'back_at': r['at'],
                              'by': 'unknown'})
            for s in c['shas']:
                pr = by_commit.get(s)
                if pr and pr['number'] not in live and p(r['at']) >= SINCE:
                    live[pr['number']] = {'merged': pr['mergedAt'], 'live': r['at'], 'release_sha': r['sha'],
                                          'hours': round((p(r['at']) - p(pr['mergedAt'])).total_seconds() / 3600, 2)}
        prev = r
    fails = [e for e in events if e['kind'] == 'walk-fail']
    for f in fails:
        back = next((e for e in events if e['kind'] == 'walked-back' and e['sha'] == f['sha'] and e['at'] >= f['at']), None)
        went = [r['at'] for r in rows if r['sha'] == f['sha'] and r['outcome'] in OK and r['at'] <= f['at']]
        broke.append({'sha': f['sha'], 'at': went[-1] if went else f['at'], 'how': 'walk FAIL',
                      'back_at': back and back['at'],
                      'by': 'machine' if back else None})
    # A walk FAIL and the "LIVE moved back" it caused are one break, not two.
    seen, uniq = set(), []
    for b in sorted(broke, key=lambda b: (b['sha'], b['how'] != 'walk FAIL')):
        if b['sha'] not in seen:
            seen.add(b['sha']); uniq.append(b)
    for b in uniq:
        if b['back_at']:
            b['restore_min'] = round((p(b['back_at']) - p(b['at'])).total_seconds() / 60, 1)
        b.setdefault('restore_min', None)
    in_window = [r for r in rows if p(r['at']) >= SINCE]
    swapped = [r for r in in_window if r['outcome'] in OK | BROKE]
    uniq = [b for b in uniq if p(b['at']) >= SINCE]
    # Not on LIVE yet: landed after the first release we can see, and in no release since. A change landed before the
    # release line starts can't be placed, so it is left out rather than counted as waiting.
    first = next((p(r['at']) for r in rows if r['outcome'] in OK), NOW)
    pending = [x['number'] for x in prs if p(x['mergedAt']) >= max(SINCE, first) and x['number'] not in live]
    return {'repo': repo, 'releases': in_window, 'events': [e for e in events if p(e['at']) >= SINCE],
            'live': live, 'not_live_yet': pending, 'broke': sorted(uniq, key=lambda b: b['at']),
            'swapped': len(swapped)}


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else None


# GitHub compares are cached outside the repo: a pair of shas never changes, and the cache is 0.5 MB of shas.
CACHE = os.path.expanduser('~/SISO_Workspace/_data/scratch/factory-board/compare-cache.json')
data = json.load(open(OUT, encoding='utf-8')) if os.path.exists(OUT) else {'houses': {}}
cache = data.pop('compare_cache', None) or (json.load(open(CACHE)) if os.path.exists(CACHE) else {})
SOURCES = {'box-logs': box_logs, 'row-file': row_file, 'lane-reflog': lane_reflog}
for house, cfg in fleet_overlay.load('releases').get('houses', {}).items():
    try:
        rows, events = SOURCES[cfg['source']](house, cfg)
        h = measure(house, cfg['repo'], rows, events, cache)
    except Exception as e:
        print(f'{house}: BLOCKED ({e})')
        data['houses'].setdefault(house, {})['blocked'] = str(e)[:200]
        continue
    h['measured_at'] = iso(NOW)
    data['houses'][house] = h
    hrs = [v['hours'] for v in h['live'].values()]
    restore = [b['restore_min'] for b in h['broke'] if b['restore_min'] is not None]
    print(f"{house}: {len(hrs)} changes reached LIVE in {DAYS} d, landed to LIVE typical {pct(hrs, .5)} h, "
          f"slow end {pct(hrs, .9)} h; {len(h['not_live_yet'])} landed not on LIVE yet; "
          f"{len(h['broke'])} of {h['swapped']} releases broke LIVE; put back typical {pct(restore, .5)} min")
data['measured_at'] = iso(NOW)
json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False)
os.makedirs(os.path.dirname(CACHE), exist_ok=True)
json.dump(cache, open(CACHE, 'w'))
print(OUT)
