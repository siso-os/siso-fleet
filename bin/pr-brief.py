#!/usr/bin/env python3
"""A pull request in 6 lines: where it stands and the one thing it waits on. One `gh` call.

Usage: pr-brief.py <owner/repo#N | PR URL | N> [-R owner/repo]
  bin/factory pr sisodias/siso#1144
  bin/factory pr https://github.com/example-org/app/pull/2139
Replaces `gh pr view`, the command shape run most across threads (142 runs in 54 threads over 3 days),
usually followed by a second call for checks and a third for comments.
Lines: title and state; head sha, branch, size; each check and its result (failing ones first); reviews and the
last comment's author and time (never its text: comments can quote clients); merge state; then "waits on:" with
the one thing between it and merged (a failing check, a pending check, a review, a conflict, a draft, or nothing).
An upstream check's stated conclusion is authoritative (never downclassified from elapsed duration). Failing checks,
unknown/incomplete check conclusions, and PRs with no passing check all fail closed.
"""
import json, re, subprocess, sys

FIELDS = ('number,title,state,isDraft,mergeable,mergeStateStatus,reviewDecision,headRefOid,headRefName,baseRefName,'
          'additions,deletions,changedFiles,mergedAt,createdAt,author,statusCheckRollup,comments,reviews,url')
BAD = {'FAILURE', 'ERROR', 'CANCELLED', 'TIMED_OUT', 'ACTION_REQUIRED', 'STARTUP_FAILURE', 'STALE'}
GOOD = {'SUCCESS', 'NEUTRAL', 'SKIPPED'}
PENDING = {'PENDING', 'IN_PROGRESS', 'QUEUED', 'WAITING', 'REQUESTED', 'EXPECTED'}


def parse(args):
    repo = None
    if '-R' in args:
        i = args.index('-R'); repo = args[i + 1]; args = args[:i] + args[i + 2:]
    ref = args[0] if args else ''
    m = re.match(r'https://github\.com/([^/]+/[^/]+)/pull/(\d+)', ref) or re.match(r'([^#\s]+/[^#\s]+)#(\d+)$', ref)
    if m:
        return m.group(1), m.group(2)
    if ref.isdigit():
        return repo, ref
    sys.exit(__doc__.split('\n')[2])


def normalize_conclusion(c):
    """Use upstream's stated conclusion/state/status verbatim; never infer nonexecution from elapsed time."""
    raw = (c.get('conclusion') or c.get('state') or c.get('status') or '').strip().upper()
    if not raw or raw == 'COMPLETED':
        return 'UNKNOWN'
    if raw in PENDING:
        return 'PENDING'
    return raw


def checks(pr):
    out = []
    for c in pr.get('statusCheckRollup') or []:
        name = c.get('name') or c.get('context') or '?'
        out.append((name, normalize_conclusion(c)))
    return sorted(out, key=lambda c: (c[1] not in BAD, c[1] in GOOD, c[1] == 'SKIPPED', c[0]))


def waits_on(pr, cs):
    if pr['state'] != 'OPEN':
        return 'nothing: ' + pr['state'].lower() + (f" {pr['mergedAt'][:16].replace('T', ' ')}Z" if pr.get('mergedAt') else '')
    if pr.get('isDraft'):
        return 'its author: still a draft'
    bad = [n for n, r in cs if r in BAD]
    if bad:
        return f"a fix: {', '.join(bad[:3])} failed"
    merge = pr.get('mergeStateStatus')
    if pr.get('mergeable') == 'CONFLICTING' or merge == 'DIRTY':
        return f"a rebase: conflicts with {pr['baseRefName']}"
    pend = [n for n, r in cs if r in PENDING]
    if pend:
        return f"checks still running: {', '.join(pend[:3])}"
    unk = [n for n, r in cs if r not in GOOD | BAD | PENDING]
    if unk:
        return f"a verdict: {', '.join(unk[:3])} status unknown"
    if pr.get('reviewDecision') in ('CHANGES_REQUESTED', 'REVIEW_REQUIRED'):
        return 'a review: ' + pr['reviewDecision'].lower().replace('_', ' ')
    if merge == 'BEHIND':
        return f"an update from {pr['baseRefName']} (branch behind)"
    if merge == 'BLOCKED':
        return 'a branch rule: GitHub blocks the merge (a required check, review or conversation)'
    if not [n for n, r in cs if r in ('SUCCESS', 'NEUTRAL')]:
        return 'a verdict: no check has passed or failed yet' if cs else 'a verdict: it has no checks at all'
    if pr.get('mergeable') == 'UNKNOWN':  # GitHub works this out only after the first ask
        return 'GitHub: it has not worked out yet whether this merges; ask again'
    return 'nothing: ready to merge'


def main():
    repo, n = parse(sys.argv[1:])
    cmd = ['gh', 'pr', 'view', n, '--json', FIELDS] + (['-R', repo] if repo else [])
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode:
        print((r.stderr or r.stdout).strip()[:300]); return 1
    pr = json.loads(r.stdout)
    cs = checks(pr)
    last = (pr.get('comments') or [None])[-1]
    revs = {}
    for v in pr.get('reviews') or []:
        revs[(v.get('author') or {}).get('login', '?')] = v.get('state')
    print('\n'.join([
        f"#{pr['number']} {pr['title'][:90]} | {'DRAFT ' if pr.get('isDraft') else ''}{pr['state']} | by "
        f"{(pr.get('author') or {}).get('login', '?')}, opened {pr['createdAt'][:16].replace('T', ' ')}Z",
        f"head {pr['headRefOid'][:10]} on {pr['headRefName']} -> {pr['baseRefName']} | {pr['changedFiles']} files "
        f"+{pr['additions']} -{pr['deletions']}",
        'checks: ' + (', '.join(f'{n} {r.lower()}' for n, r in cs) if cs else 'none'),
        f"reviews: {', '.join(f'{a} {s.lower()}' for a, s in revs.items()) or 'none'} | comments: "
        f"{len(pr.get('comments') or [])}" + (f", last by {(last.get('author') or {}).get('login', '?')} at "
                                              f"{last['createdAt'][:16].replace('T', ' ')}Z" if last else ''),
        f"merge: {pr.get('mergeable', '?').lower()}, {pr.get('mergeStateStatus', '?').lower()}",
        f"waits on: {waits_on(pr, cs)}",
    ]))
    return 0


if __name__ == '__main__':
    sys.exit(main())
