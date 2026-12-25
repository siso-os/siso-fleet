#!/usr/bin/env python3
"""Red-merge tripwire: recent merged PRs whose required checks were failing or missing at merge.

Usage: factory audit-merges <owner/repo> [--limit N] [--base BRANCH] [--since ISO-TIME] [--json]
Only merges into the default branch count, or into BRANCH. Required checks are the union of branch protection and
ruleset required status checks on that branch. With none configured, every check on the head commit counts as
required. A PR is flagged when a required check failed, is still pending, or never reported. A pull request that
landed in a batch counts as green when the batch's own commit passed before the merge. Exit 1 when any merge is
flagged, 2 when GitHub cannot be read, else 0.
"""
import json, subprocess, sys

GOOD = {'success', 'neutral', 'skipped'}


def gh_api(path):
    """Parsed JSON for one `gh api` GET, or None on 404 / unreadable."""
    r = subprocess.run(['gh', 'api', '-H', 'Accept: application/vnd.github+json', path],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        if 'HTTP 404' in r.stderr or ('HTTP 403' in r.stderr and 'Upgrade to GitHub Pro' in r.stderr):
            return None   # no such rule, or protection/rulesets not on this plan: nothing required from it
        raise RuntimeError('gh api %s: %s' % (path.split('?')[0], (r.stderr.strip() or 'failed')[:200]))
    return json.loads(r.stdout or 'null')


def required_checks(repo, base):
    names = set()
    prot = gh_api('repos/%s/branches/%s/protection/required_status_checks' % (repo, base)) or {}
    names.update(prot.get('contexts') or [])
    names.update(c.get('context') for c in prot.get('checks') or [] if c.get('context'))
    for rule in gh_api('repos/%s/rules/branches/%s' % (repo, base)) or []:
        if rule.get('type') == 'required_status_checks':
            params = rule.get('parameters') or {}
            names.update(c['context'] for c in params.get('required_status_checks') or [] if c.get('context'))
    return names


CHECKS = 'statusCheckRollup{contexts(first:100){nodes{... on CheckRun{name status conclusion completedAt databaseId} ... on StatusContext{context state createdAt}}}}'
QUERY = ('query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){defaultBranchRef{name} pullRequests(states:MERGED,first:$n,orderBy:{field:UPDATED_AT,'
         'direction:DESC}){nodes{number mergedAt baseRefName url headRefOid mergeCommit{oid %s} commits(last:1){nodes{commit{%s}}}}}}}' % (CHECKS, CHECKS))


def merged_pulls(repo, n):
    """(default branch, the newest merged pull requests with the checks of their last commit and of the commit they landed as): one call, about 2 s."""
    owner, name = repo.split('/', 1)
    r = subprocess.run(['gh', 'api', 'graphql', '-f', 'query=' + QUERY, '-f', 'owner=' + owner, '-f', 'name=' + name, '-F', 'n=%d' % n],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError('gh api graphql %s: %s' % (repo, (r.stderr.strip() or 'failed')[:200]))
    found = json.loads(r.stdout)['data']['repository']
    return found['defaultBranchRef']['name'], found['pullRequests']['nodes']


def verdicts(commit, before=None):
    """{check name: 'success' | 'failure' | 'pending' | ...}; the newest run of a name wins. `before`: only what was done by then."""
    out, newest = {}, {}
    for c in (((commit or {}).get('statusCheckRollup') or {}).get('contexts') or {}).get('nodes') or []:
        name = c.get('name') or c.get('context')
        done = c.get('completedAt') or c.get('createdAt') or '9'
        if name and not (before and done > before) and c.get('databaseId', 0) >= newest.get(name, -1):
            newest[name] = c.get('databaseId', 0)
            out[name] = (c.get('conclusion') or c.get('state') or c.get('status') or 'pending').lower()
    return out


def audit(repo, limit=30, base=None, since=None):
    main_line, pulls = merged_pulls(repo, min(limit * 2, 60))
    merged = [p for p in pulls if p['mergedAt'] >= (since or '') and p['baseRefName'] == (base or main_line)][:limit]
    req_by_base, rows = {b: required_checks(repo, b) for b in {p['baseRefName'] for p in merged}}, []
    for p in merged:
        checks = verdicts(p['commits']['nodes'][0]['commit'] if p['commits']['nodes'] else None)
        required, landed = req_by_base[p['baseRefName']] or set(checks), p.get('mergeCommit') or {}
        if landed.get('oid') != p['headRefOid']:
            batch = verdicts(landed, before=p['mergedAt'])
            checks.update((n, batch[n]) for n in required if checks.get(n) not in GOOD and batch.get(n) in GOOD)
        failing = sorted(n for n in required if n in checks and checks[n] not in GOOD)
        missing = sorted(n for n in required if n not in checks)
        if not required:
            missing = ['<no checks reported>']
        rows.append({'number': p['number'], 'merged_at': p['mergedAt'], 'base': p['baseRefName'], 'head_sha': p['headRefOid'],
                     'required': len(required), 'failing': failing, 'missing': missing,
                     'red': bool(failing or missing), 'url': p['url']})
    return {'repo': repo, 'checked': len(rows), 'red': sum(r['red'] for r in rows), 'merges': rows}


def main(argv):
    args, js = [a for a in argv if a != '--json'], '--json' in argv
    if not args or args[0].startswith('-') or '/' not in args[0]:
        sys.stderr.write(__doc__.split('\n')[2] + '\n')
        return 2
    opt = dict(zip(args[1::2], args[2::2]))
    try:
        rep = audit(args[0], int(opt.get('--limit', 30)), opt.get('--base'), opt.get('--since'))
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as e:
        sys.stderr.write('audit-merges: %s\n' % e)
        return 2
    if js:
        print(json.dumps(rep, indent=1))
    else:
        print('%s: %d red of %d recent merges' % (rep['repo'], rep['red'], rep['checked']))
        for r in rep['merges']:
            if r['red']:
                print('  RED #%d %s failing=%s missing=%s' % (r['number'], r['merged_at'], ','.join(r['failing']) or '-',
                                                          ','.join(r['missing']) or '-'))
    return 1 if rep['red'] else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
