"""Where the index lives and which repos it covers.

DB: $SISO_CODEGRAPH_DB or --db, else /Volumes/SISO-STORAGE-VAULT/SISO-VAULT/_data/siso-codegraph/index.sqlite when the
vault is mounted and this process may use it (so the Mini's boot disk stays untouched), else
~/.cache/siso-codegraph/index.sqlite. The vault root carries an `everyone deny add_file` ACL, so the index lives in the
vault's existing `SISO-VAULT/_data/` area. macOS privacy (TCC) hides the vault from app-spawned shells and launchd
(EDGE-CASES 64): there the local cache is used silently (`--verbose` says why). Never route through ssh (IDEA-033).

Repos: the default registry below auto-discovers live canonical checkouts on the Mini or the laptop. Override with
--repos (registry names, or name=/abs/path[#sub1+sub2]) or a JSON config ($SISO_CODEGRAPH_CONFIG or
~/.config/siso-codegraph/repos.json): {"repos": [{"name": "x", "root": "/abs", "include": ["src", "bin"]}]}.
"""
import json, os, re, subprocess
from .filters import FROZEN_RE, PRIVATE

VAULT = '/Volumes/SISO-STORAGE-VAULT'
HOME = os.path.expanduser('~')
WS = os.path.join(HOME, 'SISO_Workspace')
WT = os.path.join(WS, '_data', 'worktrees')

VAULT_DATA = os.path.join(VAULT, 'SISO-VAULT', '_data')
VAULT_DB = os.path.join(VAULT_DATA, 'siso-codegraph', 'index.sqlite')
CACHE_DB = os.path.join(HOME, '.cache', 'siso-codegraph', 'index.sqlite')


def vault_state():
    """'ok' | 'absent' | 'blocked' (mounted, but macOS privacy or permissions keep this process out). Never writes."""
    if not os.path.isdir(VAULT):
        return 'absent'
    try:
        os.listdir(VAULT_DATA)   # raises PermissionError under TCC without hanging (a write probe can hang)
    except OSError:
        return 'blocked'
    return 'ok' if os.access(VAULT_DATA, os.W_OK) else 'blocked'


def db_path(override=None):
    if override:
        return os.path.abspath(os.path.expanduser(override))
    env = os.environ.get('SISO_CODEGRAPH_DB')
    if env:
        return os.path.abspath(os.path.expanduser(env))
    # A local index means one was built here. Asking for the vault first costs 5 s a call where macOS refuses it.
    if os.path.exists(CACHE_DB) or vault_state() != 'ok':
        return CACHE_DB
    return VAULT_DB


def _git_ok(path):
    return os.path.isdir(path) and os.path.exists(os.path.join(path, '.git'))


def _first(*paths):
    for p in paths:
        if _git_ok(p):
            return p
    return None


def _first_dir(*paths, marker=None):
    for p in paths:
        if os.path.isdir(p) and (marker is None or os.path.exists(os.path.join(p, marker))):
            return p
    return None


# A client's repos, trunk names and aliases come from the private overlay (filters.PRIVATE).
TRUNK_BRANCHES = ('main', 'master', 'trunk', *PRIVATE['trunk_branches'])
# Old or alternate names accepted in --repos and repo:relpath targets. Never alias one repo to another distinct one.
ALIASES = {'siso-omarchy': 'siso-os', 'omarchy': 'siso-os', 't3': 't3code', 'siso-live-core': 'siso', **PRIVATE['aliases']}
# Auto-discovered repos under ~/Projects and the overlay's worktree folders skip data dumps, archives and private trees.
SKIP_DISCOVER_RE = re.compile(
    r'(^|[-_])(data|archive|archived|backup|backups|dump|dumps|private|personal|credentials|secrets|clients|'
    r'live|vault-data)($|[-_])' + ('|' + PRIVATE['skip_discover_re'] if PRIVATE['skip_discover_re'] else ''), re.I)

# The estate map (bin/siso-map) says which repos are retired. Their checkouts can stay on disk for months, and an agent
# that finds code there edits the dead copy: on 18 Dec two fixes were committed to siso-code, archived since October.
ESTATE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                      'steps', 'repo-map', 'repo-homes.tsv')
RETIRED = {'GONE', 'KEEP-ARCHIVED', 'DELETE-AFTER-BUNDLE'}


def retired_names(path=None):
    """Repo names whose every home in the estate map is retired. A name with one live home (siso-ui-bank moved to
    siso-os) stays. No map on this machine: nothing is retired."""
    homes = {}
    try:
        with open(path or ESTATE, encoding='utf-8') as f:
            col = {c: i for i, c in enumerate(f.readline().rstrip('\n').split('\t'))}
            for line in f:
                row = line.rstrip('\n').split('\t')
                if len(row) > col['disposition']:
                    homes.setdefault(row[col['repo']], set()).add(row[col['disposition']])
    except (OSError, KeyError):
        return set()
    return {name for name, d in homes.items() if d <= RETIRED}


def _first_line(path):
    try:
        with open(path, encoding='utf-8', errors='surrogateescape') as f:
            return f.readline().rstrip('\n')
    except OSError:
        return ''


def _checkout(path):
    """(top folder, its own .git folder) of the checkout that holds `path`, or (None, None)."""
    top = os.path.realpath(path)
    if not os.path.isdir(top):
        return None, None
    while True:
        git = os.path.join(top, '.git')
        linked = os.path.isfile(git)   # a worktree or a submodule: one line, `gitdir: <folder>`
        if linked:
            git = os.path.join(top, _first_line(git).removeprefix('gitdir: '))
        if os.path.exists(os.path.join(git, 'HEAD')):
            return top, git
        if linked or os.path.dirname(top) == top:   # a worktree whose repo is gone is not its parent folder's repo
            return None, None
        top = os.path.dirname(top)


def git_place(path):
    """(top folder, .git folder its worktrees share), both real paths, or (None, None). What `git rev-parse
    --show-toplevel --git-common-dir` says, read from the files it reads: one search asks this of every indexed
    repo, and 20 git starts took up to 1.3 of its 2.2 seconds (22 Dec 2026)."""
    top, git = _checkout(path)
    return top, git and os.path.realpath(os.path.join(git, _first_line(os.path.join(git, 'commondir'))))


def _git(path, *args):
    try:
        out = subprocess.run(['git', '-C', path] + list(args), capture_output=True, text=True, timeout=5,
                             env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def _commit_time(path):
    try:
        return int(_git(path, 'log', '-1', '--format=%ct') or 0)
    except ValueError:
        return 0


def _clean(path):
    out = _git(path, 'status', '--porcelain', '-uno')
    return out is not None and not out


def _branch(path):
    """Branch name, '' when HEAD is detached (a deploy tree such as ~/.local/share/siso-os-live), None if not git."""
    git = _checkout(path)[1]
    head = _first_line(os.path.join(git, 'HEAD')) if git else ''
    if head.startswith('ref: refs/heads/') and not head.endswith('/.invalid'):   # .invalid: a reftable repo
        return head.removeprefix('ref: refs/heads/')
    b = _git(path, 'rev-parse', '--abbrev-ref', 'HEAD') if git else None
    return None if b is None else ('' if b == 'HEAD' else b)


def _trunk_rank(path):
    """Sort key, higher is better: on a trunk branch (or a detached deploy tree), then clean, then newest commit.
    Trunk beats clean on purpose: a dirty `main` is still the canonical tree; a clean feature worktree is not."""
    b = _branch(path)
    return (b in TRUNK_BRANCHES or b == '', _clean(path), _commit_time(path))


def _worktrees(base):
    """Git checkouts directly under a _data/worktrees/<repo> folder."""
    if not os.path.isdir(base):
        return []
    return [os.path.join(base, n) for n in sorted(os.listdir(base)) if _git_ok(os.path.join(base, n))]


def pick_trunk(canonical, worktree_dirs=(), fallback=()):
    """Canonical trunk checkout of one repo.
    1. `canonical` paths (the repo's main checkout, lane `main`, deploy trees) that exist, ranked by _trunk_rank.
    2. Else any worktree under `worktree_dirs` that is on a trunk branch, newest first.
    3. Else the newest clean worktree there, else the first existing `fallback`.
    Duplicates (symlinks to the same tree) collapse by realpath."""
    seen, cands = set(), []
    for p in canonical:
        rp = os.path.realpath(p)
        if rp not in seen and _git_ok(rp):
            seen.add(rp)
            cands.append(rp)
    if cands:
        return max(cands, key=_trunk_rank) if len(cands) > 1 else cands[0]
    wts = []
    for d in worktree_dirs:
        wts.extend(os.path.realpath(p) for p in _worktrees(d))
    trunks = [p for p in wts if _branch(p) in TRUNK_BRANCHES]
    if trunks:
        return max(trunks, key=_commit_time)
    for p in sorted(wts, key=_commit_time, reverse=True):
        if _clean(p):
            return p
    return _first(*fallback)


def _token_factory():
    """Canonical git checkout of siso-token-factory (lane `main` before ~/Projects, which may point at a feature lane),
    else the installed release tree (skipped when absent)."""
    return (
        pick_trunk([os.path.join(WT, 'siso-token-factory', 'main'),
                    os.path.join(HOME, 'Projects', 'siso-token-factory'),
                    os.path.join(WS, 'SISO_Agents', 'siso-token-factory'),
                    os.path.join(WS, 'SISO_Agency', 'factory', 'siso-token-factory')])
        or _first_dir(
            os.path.join(HOME, '.local', 'share', 'siso', 'token-factory', 'current'),
            os.path.join(HOME, 'Projects', 'siso-token-factory'),
            os.path.join(WS, 'SISO_Agents', 'siso-token-factory'),
            marker='package.json',
        )
    )


def _lanes(name, *extra):
    """Canonical places for repo `name`: lane `main`, ~/Projects/<name>, then extras."""
    return [os.path.join(WT, name, 'main'), os.path.join(HOME, 'Projects', name)] + list(extra)


def _is_full_t3code(path):
    """Distinguish a full t3code monorepo checkout from a tiny side branch (e.g. a 12-file updater lane)."""
    return _git_ok(path) and (os.path.isdir(os.path.join(path, 'apps')) or os.path.isfile(os.path.join(path, 'package.json')))


def _t3code():
    canonical = [p for p in _lanes('t3code', os.path.join(WT, 't3code', 'siso-build'), os.path.join(WT, 't3code-verify'))
                 if _is_full_t3code(p)]
    if canonical:
        return pick_trunk(canonical)
    # Fall back to any worktree lane under t3code (supports minimal test fixtures without package.json/apps)
    return pick_trunk(_lanes('t3code', os.path.join(WT, 't3code', 'siso-build'), os.path.join(WT, 't3code-verify')),
                      [os.path.join(WT, 't3code')])


def _discover_extra_repos(add, seen_names, seen_common):
    """Auto-discover remaining active git repos in ~/Projects and the overlay's worktree folders.
    Skips frozen trees, private / data-only dumps, hidden entries, and any worktree sharing a git common dir
    with an already-registered repo."""
    proj = os.path.join(HOME, 'Projects')
    if os.path.isdir(proj):
        for n in sorted(os.listdir(proj)):
            if n.startswith(('.', '-')) or n in seen_names or n in ALIASES:
                continue
            if FROZEN_RE.search(n) or SKIP_DISCOVER_RE.search(n):
                continue
            p = os.path.join(proj, n)
            if not _git_ok(p):
                continue
            rp = os.path.realpath(p)
            cd = git_place(rp)[1]
            if cd and cd in seen_common:
                continue
            add(n, rp)
    for hw in (os.path.join(HOME, d) for d in PRIVATE['worktree_roots']):
        if not os.path.isdir(hw):
            continue
        for n in sorted(os.listdir(hw)):
            if n.startswith(('.', '-')) or n in seen_names or n in ALIASES:
                continue
            if FROZEN_RE.search(n) or SKIP_DISCOVER_RE.search(n):
                continue
            base = os.path.join(hw, n)
            if not os.path.isdir(base):
                continue
            cand = base if _git_ok(base) else pick_trunk([os.path.join(base, 'main'), os.path.join(base, 'master')], [base])
            if not cand:
                continue
            rp = os.path.realpath(cand)
            cd = git_place(rp)[1]
            if cd and cd in seen_common:
                continue
            add(n, rp)


def default_registry():
    """[{name, root, include}] for every default repo that exists on this machine. Each repo resolves to its canonical
    trunk (lane `main`, ~/Projects/<repo>, a deploy tree) and never to a feature worktree while a trunk exists."""
    out, roots, seen_names, seen_common = [], set(), set(), set()
    retired = retired_names()

    def add(name, root, include=None):
        if root and name not in retired:
            rp = os.path.realpath(root)
            if rp in roots or name in seen_names or FROZEN_RE.search(rp) or FROZEN_RE.search(_branch(rp) or ''):
                return
            roots.add(rp)
            seen_names.add(name)
            cd = git_place(rp)[1]
            if cd:
                seen_common.add(cd)
            out.append({'name': name, 'root': rp, 'include': include or []})

    # siso-os is the sisodias/siso-omarchy repo (alias siso-omarchy); siso-os-live is its deployed tree.
    add('siso-os', pick_trunk(
        _lanes('siso-os', os.path.join(WT, 'siso-omarchy', 'main'), os.path.join(HOME, 'Projects', 'siso-omarchy'),
               os.path.join(HOME, '.local', 'share', 'siso-os-live')),
        [os.path.join(WT, 'siso-os'), os.path.join(WT, 'siso-omarchy')]))
    add('siso-ecosystem', pick_trunk(_lanes('siso-ecosystem'), [os.path.join(WT, 'siso-ecosystem')],
                                     [os.path.join(WT, 'siso-ecosystem', 'owner-bedrock-1213')]))
    add('siso-world-graph', pick_trunk(_lanes('siso-world-graph'), [os.path.join(WT, 'siso-world-graph')]))
    add('siso-token-factory', _token_factory())
    add('siso-agent-stack', pick_trunk(_lanes('siso-agent-stack'), [os.path.join(WT, 'siso-agent-stack')]))
    # t3code: prefer a full monorepo checkout (main, ~/Projects/t3code, siso-build, t3code-verify) over side branches.
    add('t3code', _t3code())
    # Client repos, from the overlay: add() refuses a frozen checkout, and the walls in filters.py keep client data out.
    for r in PRIVATE['repos']:
        add(r['name'], pick_trunk(*([os.path.join(HOME, p) for p in r[k]] for k in ('canonical', 'worktrees', 'fallback'))))
    # All of siso, whatever the checkout leaves off the disk (absent.py). The Mini serves from lane `live` and updates that one.
    live = os.path.join(WT, 'siso', 'live')
    add('siso', live if _git_ok(live) else pick_trunk(_lanes('siso')))
    # Auto-discover any additional active git repos in ~/Projects and the overlay's worktree folders
    _discover_extra_repos(add, seen_names, seen_common)
    return out


def config_file():
    return os.environ.get('SISO_CODEGRAPH_CONFIG') or os.path.join(HOME, '.config', 'siso-codegraph', 'repos.json')


def _from_config():
    p = config_file()
    if not os.path.isfile(p):
        return None
    with open(p) as f:
        data = json.load(f)
    repos = data.get('repos', data) if isinstance(data, dict) else data
    return [{'name': r['name'], 'root': os.path.realpath(os.path.expanduser(r['root'])),
             'include': list(r.get('include') or [])} for r in repos]


def parse_repo_spec(spec, registry_fn=default_registry):
    """--repos value -> repo list. Items: a registry name, or name=/path[#sub+sub]."""
    items = [s.strip() for s in spec.split(',') if s.strip()]
    reg = None
    out = []
    for it in items:
        if '=' in it:
            name, rest = it.split('=', 1)
            root, _, subs = rest.partition('#')
            out.append({'name': name.strip(), 'root': os.path.realpath(os.path.expanduser(root.strip())),
                        'include': [s for s in subs.split('+') if s]})
        else:
            if reg is None:
                reg = {r['name']: r for r in (_from_config() or registry_fn())}
            if it not in reg and ALIASES.get(it) in reg:
                it = ALIASES[it]
            if it not in reg:
                raise SystemExit('siso-codegraph: unknown repo %r (known: %s)' % (it, ', '.join(sorted(reg))))
            out.append(reg[it])
    return out


def resolve_repos(spec=None):
    if spec:
        return parse_repo_spec(spec)
    return _from_config() or default_registry()


def on_slow_volume(path):
    """DB on an external volume (the USB vault)? Then never VACUUM in place, and build fresh indexes in RAM.
    SISO_CODEGRAPH_MEMORY=0/1 overrides."""
    v = os.environ.get('SISO_CODEGRAPH_MEMORY', 'auto').lower()
    if v in ('1', 'true', 'yes', 'on'):
        return True
    if v in ('0', 'false', 'no', 'off'):
        return False
    return bool(path) and path.startswith('/Volumes/')
