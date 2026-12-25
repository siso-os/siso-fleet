#!/usr/bin/env python3
"""Where each house's CI time goes, so the next speed job starts on the limiting factor. Read-only on GitHub.

Usage: ci-profile.py [days] [--today] [--sample N] [--repo owner/repo ...] [--trunk REGEX] [--trunk-max N] [--no-trunk]
(default the 3 full UTC days before today, 60 runs, the houses' repos, every check on the newest 60 trunk commits)
Writes factory/ci-profile.json (one entry per repo per UTC day measured) and prints, per repo: runs by result, runs
per landed PR, wall minutes against runner minutes, the wait for a runner, where the runner minutes go (jobs, steps,
runners), the runner minutes thrown away, trunk coverage, and one line naming the limiting factor. Works on any repo
with GitHub Actions, so a client repo is profiled the same way (designs/land-os/SPEC.md, measure step).

Checks should finish within 60 seconds (TARGET_S). The final table shows how long each push waits, slowest first,
and which step to shorten first. Use --today to see the effect of a change made today.

How each number is cut, so you can argue with it:
- A check round = every run of one commit for one event (pull_request or merge_group), from the first run's start to the
  last one's end, the wait for a runner included. Only rounds that ended green count: a red one can stop early and look
  fast. A pull request in a merge queue waits for at least two rounds. Every run in the window is read, not the sample.
- A run "did work" unless its conclusion is `skipped`. Runs per landed PR = runs that did work / PRs merged.
- Runs are listed one UTC day at a time: GitHub returns at most 1,000 runs per filtered list (`capped` says a day hit it).
- --sample completed runs that did work are read job by job (every attempt), each result in proportion and at least 5
  of each. A job's runner minutes run from its first step's start to its last step's end, and only when a runner took
  it: a job cancelled while queued has started_at = created_at, no runner and no steps, and all of it was waiting.
  A job's wait is its first step's start - created_at (GitHub creates a job once its `needs` are done, so this is time
  waiting for a runner, not for an earlier job). A run's wait is its longest job wait.
- Runner minutes a day = for each result, (runs with that result a day) x (mean runner minutes of sampled runs
  with that result). Thrown away = the cancelled share of that.
- Capacity = runners seen in the sample x 1440 minutes a day; a lower bound on demand against an upper bound on
  supply, so busy over 100% means the queue can only grow.
- Trunk coverage (HA-13: PR runs got 10x faster while merge-to-green-trunk got 10x slower, so PR minutes alone can be
  gamed). The newest --trunk-max first-parent commits on the default branch are read with their check runs and latest
  commit statuses. A commit is green when at least one of them matches --trunk (all of them without it; anchor the
  regex, e.g. '^v3 heavy$', to pick one context exactly) and every match succeeded; it turned green when the last
  match finished. A merge is covered once it or any newer trunk commit is green, at the earliest such time, so a
  superseded commit counts as covered by the run that tested its descendant. Cover minutes = that time - the commit
  time. A merge with no green yet is uncovered and reported with its age, never dropped.
- LTG, lead time to green trunk (OBJECTIVES 5's headline): for each PR merged into one of those trunk commits, the
  time its merge commit was covered - the committer time of the PR's head commit. It starts at the change, not the
  merge, so time moved from PR runs onto trunk can't flatter it. A PR not covered yet enters at its age (now - head
  time) and is counted, never dropped. PRs are read from merges since the oldest trunk commit read; one whose merge
  commit isn't among those commits (merged into another branch) is counted as unread, not measured.
"""
import json, os, re, statistics as st, subprocess, sys
from collections import Counter, defaultdict
from datetime import datetime as D, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), '..', 'tools'))
import fleet_overlay  # noqa: E402
from control_plane.leases import repo_key  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'ci-profile.json')
CONFIG = fleet_overlay.load('ci-profile')
SISO_ORG, _ = repo_key('siso-omarchy')
REPOS = CONFIG.get('repos', [f'{SISO_ORG}/siso'])   # bin/ship-times.py HOUSES
# Read for the 60-second table with a small sample and no trunk reading, which costs two GitHub calls a commit.
BENCH = ['siso-os/siso-ecosystem', f'{SISO_ORG}/siso-omarchy', f'{SISO_ORG}/siso-world-graph', f'{SISO_ORG}/siso-token-factory',
         'siso-os/siso-agent-stack', 'siso-os/siso-ui-bank', f'{SISO_ORG}/siso-people-graph-data']
BENCH_SAMPLE = 12
TARGET_S = 60
# The one context that proves a repo's full suite on trunk, where "every check" would mislead; --trunk overrides.
# For a repo whose trunk workflow posts one status for the tested SHA: the job that posts it can still fail on bookkeeping after.
TRUNK = CONFIG.get('trunk', {})
VALUED = ('--sample', '--repo', '--trunk', '--trunk-max')
SETUP = re.compile(r'^(Set up job|Complete job|Run actions/(checkout|setup-node|cache)|Post |Checkout)')
p = lambda s: D.fromisoformat(s.replace('Z', '+00:00'))
mins = lambda a, b: max(0.0, (p(b) - p(a)).total_seconds() / 60)


def gh(*args):
    r = subprocess.run(['gh', *args], capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[:300])
    return r.stdout


def q(values, at):
    v = sorted(values)
    return round(v[min(len(v) - 1, int(len(v) * at))], 1) if v else None


def short(name):
    """'check apps/box/sites +12' and 'test (3, ubuntu)' group with their kind."""
    return re.sub(r'\s+\+\d+$', '', re.sub(r'\s*\(.*\)$', '', name)).strip()[:60]


def pool(runner):
    return re.sub(r'[-_]?\d+$', '', runner or 'unknown') or 'unknown'


def rounds(runs):
    """Seconds each green check round took, waiting included. A round is every run of one commit for one event; one that
    is unfinished, or has a run that was neither green nor skipped, is left out. A round that skipped everything ran nothing."""
    by = defaultdict(list)
    for r in runs:
        if r.get('event') in ('pull_request', 'merge_group') and r.get('head_sha'):
            by[r['event'], r['head_sha']].append(r)
    out = []
    for rs in by.values():
        ran = [r for r in rs if r.get('conclusion') != 'skipped']
        if ran and all(r.get('conclusion') == 'success' for r in ran):
            out.append((max(p(r['updated_at']) for r in ran) - min(p(r['created_at']) for r in ran)).total_seconds())
    return out


def scoreboard(repos):
    """{repo: profile()'s answer} -> the lines of the table, slowest first. No green round is said, never called fast."""
    rows = sorted(repos.items(), key=lambda kv: -(kv[1].get('check_p50_s') or 0))
    out = [f"{'repo':<34}{'typical':>9}{'slow 10%':>10}{'rounds':>8}  target {TARGET_S} s"]
    for repo, o in rows:
        if not o.get('check_rounds'):
            out.append(f'{repo:<34}{"-":>9}{"-":>10}{0:>8}  no green pull request round to time')
            continue
        steps = o.get('top_steps') or []
        cut = f"; cut first: {steps[0]['name']} ({steps[0]['share']:.0%} of runner time)" if steps else ''
        verdict = 'OK' if o['check_p50_s'] <= TARGET_S else f"OVER {o['check_p50_s'] / TARGET_S:.1f}x{cut}"
        out.append(f"{repo:<34}{o['check_p50_s']:>7.0f} s{o['check_p90_s']:>8.0f} s{o['check_rounds']:>8}  {verdict}")
    return out


def profile(runs, jobs, landed, days, trunk=None):
    """runs: GitHub workflow runs (id, name, event, status, conclusion, created_at, updated_at); jobs: {run id: [job]}
    for the sampled runs; landed: PRs merged in the window; trunk: cover()'s answer, or None when not read.
    Pure: no network, so a fixture tests it."""
    worked = [r for r in runs if r.get('conclusion') != 'skipped']
    by_result = Counter((r.get('conclusion') or r.get('status') or 'unknown') for r in runs)
    per_run, job_min, step_min, runner_min, runners = [], defaultdict(float), defaultdict(float), defaultdict(float), set()
    by_id = {r['id']: r for r in runs}
    for rid, js in jobs.items():
        r = by_id.get(rid)
        if not r:
            continue
        work, waits, spans = 0.0, [], []
        for j in js:
            if j.get('conclusion') == 'skipped' or not (j.get('created_at') and j.get('completed_at')):
                continue
            ran = [s for s in j.get('steps') or [] if s.get('started_at') and s.get('completed_at')
                   and s.get('conclusion') != 'skipped']
            if not (j.get('runner_name') and ran):   # no runner ever took it: every minute of it was waiting
                waits.append(mins(j['created_at'], j['completed_at']))
                continue
            a, b = min(p(s['started_at']) for s in ran), max(p(s['completed_at']) for s in ran)
            m = (b - a).total_seconds() / 60
            work += m
            spans.append((a, b))
            waits.append(max(0.0, (a - p(j['created_at'])).total_seconds() / 60))
            job_min[short(j.get('name') or '?')] += m
            runner_min[pool(j['runner_name'])] += m
            runners.add(j['runner_name'])
            for s in ran:
                step_min['setup and checkout' if SETUP.match(s['name']) else s['name'][:60]] += mins(
                    s['started_at'], s['completed_at'])
        wall = mins(r['created_at'], r['updated_at'])
        per_run.append({'result': r.get('conclusion'), 'wall': wall, 'work': work, 'wait': max(waits) if waits else 0.0,
                        'idle': 1 - min(wall, running(spans)) / wall if wall else 0.0})
    mean_work = {k: st.mean([x['work'] for x in per_run if x['result'] == k]) for k in {x['result'] for x in per_run}}
    # a result with no run read is left out and named, never filled in with another result's minutes
    day_min = {k: by_result[k] / days * mean_work[k] for k in by_result if k in mean_work}
    unread = {k: n for k, n in by_result.items() if k not in mean_work and k not in ('skipped', 'queued', 'in_progress',
                                                                                         'pending', 'waiting')}
    demand = sum(day_min.values())
    capacity = len(runners) * 1440
    top = lambda d, n=5: [{'name': k, 'min': round(v), 'share': round(v / (sum(d.values()) or 1), 2)}
                          for k, v in sorted(d.items(), key=lambda kv: -kv[1])[:n]]
    waited = rounds(runs)
    out = {
        'check_rounds': len(waited), 'check_p50_s': q(waited, .5), 'check_p90_s': q(waited, .9),
        'days': days, 'runs': len(runs), 'by_result': dict(by_result.most_common()),
        'workflows': dict(Counter(r.get('name') or '?' for r in worked).most_common(8)),
        'landed': landed, 'runs_per_landed': round(len(worked) / landed, 1) if landed else None,
        'sampled': len(per_run),
        'wall_p50': q([x['wall'] for x in per_run], .5), 'wall_p90': q([x['wall'] for x in per_run], .9),
        'runner_min_p50': q([x['work'] for x in per_run], .5),
        'wait_p50': q([x['wait'] for x in per_run], .5), 'wait_p90': q([x['wait'] for x in per_run], .9),
        'idle_p50': q([x['idle'] for x in per_run], .5),
        'runner_min_day': round(demand), 'thrown_away_share': round(day_min.get('cancelled', 0) / demand, 2) if demand and 'cancelled' not in unread
        else None,
        'not_read': unread, 'runners_seen': len(runners), 'busy': round(demand / capacity, 2) if capacity else None,
        'top_jobs': top(job_min), 'top_steps': top(step_min, 6), 'pools': top(runner_min, 4),
        'trunk': trunk,
    }
    out['limiting'] = limiting(out)
    return out


def green_at(checks, statuses, pattern=None):
    """When one trunk commit's verdict turned green, or None. checks: its check runs (name, status, conclusion,
    completed_at); statuses: the latest status per context (context, state, updated_at). Only those whose name or
    context matches pattern count (all of them without one). At least one must count and every one that does must have
    succeeded: nothing ran is no verdict, and a check still running is not green yet."""
    rx = re.compile(pattern) if pattern else None
    seen = [(c.get('status') == 'completed' and c.get('conclusion') in ('success', 'neutral', 'skipped'),
             c.get('completed_at')) for c in checks if rx is None or rx.search(c.get('name') or '')]
    seen += [(s.get('state') == 'success', s.get('updated_at'))
             for s in statuses if rx is None or rx.search(s.get('context') or '')]
    if not seen or not all(ok and at for ok, at in seen):
        return None
    return max((at for _, at in seen), key=p)


def covering(commits, greens):
    """{sha: when that trunk commit was first covered, or None}: the earliest green on it or on any newer trunk
    commit (a newer one contains it). commits newest first ({'sha', 'at'}); greens: {sha: when it turned green, or
    None}."""
    best, at = None, {}
    for c in commits:
        g = greens.get(c['sha'])
        if g and (best is None or p(g) < best):
            best = p(g)
        at[c['sha']] = best
    return at


def cover(commits, greens, now):
    """commits: the trunk's first-parent commits, newest first ({'sha', 'at'}); greens: {sha: when it turned green,
    or None}; now: an aware datetime. Each merge is covered as covering() says. Pure, so a fixture tests it."""
    at = covering(commits, greens)
    waits = [max(0.0, (at[c['sha']] - p(c['at'])).total_seconds() / 60) for c in commits if at[c['sha']]]
    uncovered = [(now - p(c['at'])).total_seconds() / 3600 for c in commits if not at[c['sha']]]
    return {'trunk_commits': len(commits), 'covered': len(waits),
            'green_commits': sum(1 for c in commits if greens.get(c['sha'])),
            'cover_p50': q(waits, .5), 'cover_p90': q(waits, .9), 'uncovered': len(uncovered),
            'uncovered_oldest_h': round(max(uncovered), 1) if uncovered else None}


def ltg(prs, at, now):
    """Lead time to green trunk per merged PR: when its merge commit was covered (covering()'s at) - its head commit's
    committer time, in minutes. prs: [{'merge': sha, 'head_at': iso}]. Not covered yet: enters at now - head time and
    counts in ltg_uncovered. Merge commit not among the trunk commits read: counts in ltg_unread, not measured."""
    vals, uncovered, unread = [], 0, 0
    for pr in prs:
        if pr.get('merge') not in at or not pr.get('head_at'):
            unread += 1
            continue
        uncovered += at[pr['merge']] is None
        vals.append(max(0.0, ((at[pr['merge']] or now) - p(pr['head_at'])).total_seconds() / 60))
    return {'ltg_prs': len(vals), 'ltg_p50': q(vals, .5), 'ltg_p90': q(vals, .9), 'ltg_uncovered': uncovered,
            'ltg_unread': unread}


def running(spans):
    """Minutes when at least one of the run's jobs was executing (the union of their intervals)."""
    total, end = 0.0, None
    for a, b in sorted(spans):
        if end is None or a > end:
            total, end = total + (b - a).total_seconds() / 60, b
        elif b > end:
            total, end = total + (b - end).total_seconds() / 60, b
    return total


def limiting(o):
    """One line: the first of these that holds. No green trunk comes first: with nothing proven on trunk no pass can be
    reused and merges land unproven, whatever the PR minutes say. Waiting is fixed with capacity or fewer runs; work
    with the top step."""
    lines, t = [], o.get('trunk') or {}
    if t.get('trunk_commits') and not t.get('covered'):
        lines.append(f"no green trunk: none of the {t['trunk_commits']} newest trunk commits is covered by a green "
                     f"verdict (oldest {t['uncovered_oldest_h']} h), so no pass can be reused and merges land unproven")
    elif t.get('trunk_commits') and t['uncovered'] / t['trunk_commits'] >= .2:
        lines.append(f"{t['uncovered']} of the {t['trunk_commits']} newest trunk commits have no green verdict yet "
                     f"(oldest {t['uncovered_oldest_h']} h)")
    if not o['sampled']:
        return '; '.join(lines + ['no completed runs to read' if o['runs'] else 'no GitHub Actions runs in the window'])
    if o['busy'] and o['busy'] > 1:
        lines.append(f"the runners are {o['busy']:.0%} busy: {o['runner_min_day']} runner minutes a day asked of "
                     f"{o['runners_seen']} runner(s), so runs queue (wait p50 {o['wait_p50']} min)")
    elif (o['idle_p50'] or 0) >= .5:
        lines.append(f"waiting: a run spends {o['idle_p50']:.0%} of its wall time with no job running "
                     f"(wall p50 {o['wall_p50']} min, longest wait for a runner p50 {o['wait_p50']} min)")
    if o['thrown_away_share'] and o['thrown_away_share'] >= .2:
        lines.append(f"{o['thrown_away_share']:.0%} of runner minutes are cancelled runs")
    if o['top_steps']:
        s = o['top_steps'][0]
        lines.append(f"setup and checkout (cloning the repo, installing tools) are {s['share']:.0%} of runner minutes"
                     if s['name'] == 'setup and checkout' else
                     f"the biggest step is '{s['name']}' at {s['share']:.0%} of runner minutes")
    return '; '.join(lines)


def fetch(repo, days, sample, today_only=False):
    """days: how many full UTC days before today, or the days themselves as a list (bin/ci-yesterday.py)."""
    today = D.now(timezone.utc).date()
    window = days if isinstance(days, list) else [today.isoformat()] if today_only else [
        (today - timedelta(days=i)).isoformat() for i in range(days, 0, -1)]
    jq = '.workflow_runs[] | {id, name, event, status, conclusion, created_at, updated_at, head_sha}'
    runs, capped = [], []
    for d in window:
        day = [json.loads(l) for l in gh('api', f'/repos/{repo}/actions/runs?created={d}&per_page=100',
                                         '--paginate', '--jq', jq).splitlines() if l.strip()]
        capped += [d] if len(day) >= 1000 else []
        runs += day
    done = sorted((r for r in runs if r['status'] == 'completed' and r['conclusion'] != 'skipped'),
                  key=lambda r: r['created_at'], reverse=True)
    # every result gets read in proportion, at least 5 of each, so no result's minutes are inferred from another's
    share = Counter(r['conclusion'] for r in done)
    done = [r for k, n in share.items() for r in [x for x in done if x['conclusion'] == k][
        :max(5, round(sample * n / len(done)))]]
    jobs = {}
    for r in done:
        jobs[r['id']] = json.loads(gh('api', f"/repos/{repo}/actions/runs/{r['id']}/jobs?filter=all&per_page=100",
                                      '--jq', '.jobs'))
    landed = len(json.loads(gh('pr', 'list', '--repo', repo, '--state', 'merged', '--search',
                               f'merged:{window[0]}..{window[-1]}', '--limit', '1000', '--json', 'number')))
    return runs, jobs, landed, {'window': [window[0], window[-1]], 'capped': capped}


PRS = ('query($q: String!, $endCursor: String) { search(query: $q, type: ISSUE, first: 100, after: $endCursor) { '
       'pageInfo { hasNextPage endCursor } nodes { ... on PullRequest { mergeCommit { oid } '
       'commits(last: 1) { nodes { commit { committedDate } } } } } } }')


def fetch_trunk(repo, pattern, cap):
    """The newest cap first-parent commits of the default branch and when each turned green, as cover() answers, and
    LTG for the PRs merged into them. Read-only: 2 calls, a page of commits per 100 (at most 10), 2 calls per commit,
    then one search page per 100 PRs merged since the oldest commit read (a PR's last commit is its head)."""
    branch = gh('api', f'/repos/{repo}', '--jq', '.default_branch').strip()
    head = gh('api', f'/repos/{repo}/branches/{branch}', '--jq', '.commit.sha').strip()
    jq = '.[] | {sha, at: .commit.committer.date, parent: (.parents[0].sha // null)}'
    by, chain = {}, []
    for page in range(1, 11):
        rows = [json.loads(l) for l in gh('api', f'/repos/{repo}/commits?sha={branch}&per_page=100&page={page}',
                                          '--jq', jq).splitlines() if l.strip()]
        by.update((r['sha'], r) for r in rows)
        chain, c = [], head
        while c in by and len(chain) < cap:
            chain.append(by[c])
            c = by[c]['parent']
        if not rows or len(chain) >= cap or c is None:
            break
    greens = {}
    for c in chain:
        checks = json.loads(gh('api', f"/repos/{repo}/commits/{c['sha']}/check-runs?per_page=100", '--jq',
                               '[.check_runs[] | {name, status, conclusion, completed_at}]'))
        statuses = json.loads(gh('api', f"/repos/{repo}/commits/{c['sha']}/status?per_page=100", '--jq',
                                 '[.statuses[] | {context, state, updated_at}]'))
        greens[c['sha']] = green_at(checks, statuses, pattern)
    prs = [json.loads(l) for l in gh(
        'api', 'graphql', '--paginate', '-f', f"q=repo:{repo} is:pr is:merged merged:>={chain[-1]['at']}",
        '-f', f'query={PRS}', '--jq', '.data.search.nodes[] | {merge: .mergeCommit.oid, '
        'head_at: .commits.nodes[0].commit.committedDate}').splitlines() if l.strip()] if chain else []
    now = D.now(timezone.utc)
    return {**cover(chain, greens, now), **ltg(prs, covering(chain, greens), now),
            'trunk_match': pattern or 'every check and status'}


def show(repo, o):
    print(f"{repo}: {o['runs']} workflow runs, {o.get('window')} {o['by_result']}"
          + (f" (CAPPED at 1,000 on {o['capped']})" if o.get('capped') else '')
          + f"; {o['landed']} PRs landed, {o['runs_per_landed']} runs that worked per landed PR")
    if o['sampled']:
        print(f"  {o['sampled']} runs read: wall p50 {o['wall_p50']} / p90 {o['wall_p90']} min, runner minutes p50 "
              f"{o['runner_min_p50']}, wait for a runner p50 {o['wait_p50']} / p90 {o['wait_p90']} min")
        print(f"  idle share of wall p50 {o['idle_p50']}; ~{o['runner_min_day']} runner min/day on "
              f"{o['runners_seen']} runner(s) seen; thrown away {o['thrown_away_share']}"
              + (f"; results not read (left out): {o['not_read']}" if o['not_read'] else ''))
        print('  top steps: ' + ', '.join(f"{s['name']} {s['share']:.0%}" for s in o['top_steps']))
    t = o.get('trunk')
    if t:
        print(f"  trunk ({t['trunk_match']}): {t['trunk_commits']} newest commits, {t['covered']} covered by a green "
              f"verdict (merge to green p50 {t['cover_p50']} / p90 {t['cover_p90']} min), {t['uncovered']} uncovered"
              + (f" (oldest {t['uncovered_oldest_h']} h)" if t['uncovered'] else ''))
        if 'ltg_prs' in t:
            print(f"  LTG, PR head to the first green trunk holding it: p50 {t['ltg_p50']} / p90 {t['ltg_p90']} min "
                  f"over {t['ltg_prs']} PRs, {t['ltg_uncovered']} not covered yet (counted at their age)"
                  + (f", {t['ltg_unread']} merged outside the trunk commits read" if t['ltg_unread'] else ''))
    print(f"  LIMITING: {o['limiting']}")


def args(argv):
    """(days, sample, repos, trunk regex or None, trunk commits to read; 0 = --no-trunk). A number right after a flag
    that takes a value is that flag's value, never the days."""
    val = lambda f, d: argv[argv.index(f) + 1] if f in argv and argv.index(f) + 1 < len(argv) else d
    days = int(next((a for i, a in enumerate(argv) if a.isdigit() and (not i or argv[i - 1] not in VALUED)), 3))
    repos = [a for i, a in enumerate(argv) if i and argv[i - 1] == '--repo'] or REPOS + BENCH
    cap = 0 if '--no-trunk' in argv else int(val('--trunk-max', 60))
    return days, int(val('--sample', 60)), repos, val('--trunk', None), cap


def main(argv):
    days, sample, repos, trunk, cap = args(argv)
    data = json.load(open(OUT, encoding='utf-8')) if os.path.exists(OUT) else {'repos': {}}
    today, rc, measured, today_only = D.now(timezone.utc).strftime('%Y-%m-%d'), 0, {}, '--today' in argv
    days = 1 if today_only else days
    for repo in repos:
        light = repo in BENCH and '--repo' not in argv
        try:
            runs, jobs, landed, meta = fetch(repo, days, min(sample, BENCH_SAMPLE) if light else sample, today_only)
            t = fetch_trunk(repo, trunk or TRUNK.get(repo), cap) if cap and not light else None
            o = {**profile(runs, jobs, landed, days, t), **meta}
        except Exception as e:  # a repo we can't read is reported, never guessed
            print(f'{repo}: BLOCKED ({e})')
            rc = 1
            continue
        show(repo, o)
        measured[repo] = o
        if not today_only:   # part of a day would replace the full days the daily page reads
            data['repos'].setdefault(repo, {})[today] = o
    if not measured:   # nothing read: leave the file and its measured_at alone, so the page says UNKNOWN by age
        return 1
    print('\n'.join(['', *scoreboard(measured), '']))
    if today_only:
        return rc
    data['measured_at'] = D.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ')
    json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    print(OUT)
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
