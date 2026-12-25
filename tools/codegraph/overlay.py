"""CWD worktree overlay: answer queries against the checkout an agent is editing, not just the indexed trunk.

`cwd` inside a git worktree of an indexed repo (same git common dir, or the indexed tree itself) ->
  1. the files that differ from the index: `git status --porcelain` in that worktree (modified, added, untracked,
     deleted), plus, when the worktree is not the indexed tree, `git diff --name-only <indexed HEAD>` and the indexed
     tree's own dirty files;
  2. each such file is re-parsed in memory (same walls as the indexer) into TEMP tables;
  3. TEMP views named files/symbols/imports/import_names/refs/repos shadow the main tables for this connection only
     (SQLite resolves unqualified names in `temp` first), hiding the stale rows of changed files and adding the fresh
     ones; `repos.root` points at the worktree so every line is read from the files being edited.
Nothing is written to the on-disk index. The views are dropped when the `with` block ends, so a later reindex on the
same connection sees the real tables again.
"""
import contextlib, os, stat, subprocess, time
from . import absent, config, filters, indexer

MAX_FILES = 600           # files re-parsed per overlay; past this the rest are reported as `partial`
_CACHE_MAX = 4000
_cache = {}               # (abspath, mtime_ns, size) -> analyse() record

TABLES = ('files', 'symbols', 'imports', 'import_names', 'refs')


def _git(path, *args, z=False):
    try:
        out = subprocess.run(['git', '-C', path] + list(args), capture_output=True, timeout=15,
                             env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'})
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    s = out.stdout.decode('utf-8', 'surrogateescape')
    return s if z else s.strip()


def match_repo(con, cwd):
    """-> (repo_name, indexed_root, worktree_root, include, ephemeral) or None when cwd is not a valid git checkout."""
    cwd = os.path.realpath(os.path.expanduser(cwd))
    if not os.path.isdir(cwd):
        cwd = os.path.dirname(cwd)
    top, cd = config.git_place(cwd)
    if not top:
        return None
    repos = [(r[0], r[1], r[2]) for r in con.execute('SELECT name, root, include FROM main.repos')]
    for name, root, inc in repos:   # the indexed tree itself (dirty trunk)
        if os.path.realpath(root) == top:
            return name, root, top, [x for x in (inc or '').split('+') if x], False
    for name, root, inc in repos:
        if os.path.isdir(root) and config.git_place(root)[1] == cd:
            return name, root, top, [x for x in (inc or '').split('+') if x], False
    # Ephemeral overlay for an unindexed git repo (respects the walls around frozen trees and private paths).
    if filters.FROZEN_RE.search(top) or filters.FROZEN_RE.search(config._branch(top) or ''):
        return None
    if filters.SKIP_PATH_RE.search(top):
        return None
    existing = {r[0] for r in repos}
    base = os.path.basename(top) or 'cwd'
    name = base if base not in existing else 'cwd-' + base
    return name, top, top, [], True


def _porcelain(root):
    """Changed relpaths in a worktree: modified/added/renamed/untracked (exists) and deleted."""
    out = _git(root, 'status', '--porcelain', '-z', '--untracked-files=all', z=True)
    if out is None:
        return set()
    items = out.split('\0')
    rels, i = set(), 0
    while i < len(items):
        it = items[i]
        i += 1
        if len(it) < 4:
            continue
        code, rel = it[:2], it[3:]
        rels.add(rel)
        if 'R' in code or 'C' in code:   # rename/copy: the next field is the old path
            if i < len(items) and items[i]:
                rels.add(items[i])
            i += 1
    return rels


def changed_files(indexed_root, worktree_root, ephemeral=False):
    """-> ordered relpaths, the files being edited first: the worktree's own porcelain changes, then (for ephemeral
    unindexed repos) tracked files, else (for a different checkout) the indexed tree's dirty files and the branch diff
    against the indexed HEAD. When the cap cuts the list, what is left out is branch drift the agent did not touch;
    slice still re-parses such a file on demand because its stat no longer matches the index row."""
    first = sorted(_porcelain(worktree_root))
    rest = set()
    if ephemeral:
        tracked = _git(worktree_root, 'ls-files', '-z', z=True)
        if tracked:
            rest.update(x for x in tracked.split('\0') if x)
    elif os.path.realpath(indexed_root) != os.path.realpath(worktree_root):
        rest |= _porcelain(indexed_root)   # the index holds the trunk's own uncommitted edits
        head = _git(indexed_root, 'rev-parse', 'HEAD')
        if head:
            d = _git(worktree_root, 'diff', '--name-only', '-z', '--no-renames', head, z=True)
            if d:
                rest.update(x for x in d.split('\0') if x)
    seen = set(first)
    return first + sorted(r for r in rest if r not in seen)


def _wanted(rel, include):
    if include and not any(rel == d or rel.startswith(d.rstrip('/') + '/') for d in include):
        return False
    return filters.path_allowed(rel) and filters.maybe_lang(rel)


def _analyse(ap, rel, st):
    k = (ap, st.st_mtime_ns, st.st_size)
    rec = _cache.get(k)
    if rec is None:
        rec = indexer._read_analyse((ap, rel))
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[k] = rec
    return rec


class Overlay:
    def __init__(self, repo, indexed_root, root, include, ephemeral=False):
        self.repo, self.indexed_root, self.root, self.include = repo, indexed_root, root, include
        self.ephemeral = ephemeral
        self.changed, self.deleted, self.skipped = [], [], []
        self.partial = 0
        self.pending = set()    # changed relpaths past the cap: re-parsed lazily when a result lands in one
        self.ms = 0.0

    def info(self):
        d = {'repo': self.repo, 'worktree': self.root, 'indexed_root': self.indexed_root,
             'changed': len(self.changed), 'deleted': len(self.deleted), 'partial': self.partial,
             'files': sorted(self.changed)[:20], 'ms': round(self.ms, 1)}
        if self.ephemeral:
            d['ephemeral'] = True
        return d


def _create(con, ov, recs):
    con.execute('CREATE TEMP TABLE IF NOT EXISTS ov_hide(id INTEGER PRIMARY KEY)')
    for t in TABLES:
        con.execute('CREATE TEMP TABLE IF NOT EXISTS ov_%s AS SELECT * FROM main.%s WHERE 0' % (t, t))
    for t in ('hide',) + TABLES:
        con.execute('DELETE FROM temp.ov_%s' % t)
    rels = list(recs) + ov.deleted
    for i in range(0, len(rels), 500):
        chunk = rels[i:i + 500]
        con.execute('INSERT OR IGNORE INTO temp.ov_hide SELECT id FROM main.files WHERE repo=? AND relpath IN (%s)'
                    % ','.join('?' * len(chunk)), [ov.repo] + chunk)
    fid = sid = iid = rid = 0
    now = time.time()
    for rel, (rec, st) in recs.items():
        fid -= 1
        is_test = 1 if filters.is_test(rel) else 0
        con.execute('INSERT INTO temp.ov_files(id, repo, relpath, lang, mtime_ns, size, sha256, lines, is_test, '
                    'fp_hash, fp_lines, parse_error, indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (fid, ov.repo, rel, rec['lang'], st.st_mtime_ns, st.st_size, rec['sha256'], rec.get('lines', 0),
                     is_test, rec.get('fp_hash'), rec.get('fp_lines', 0), rec.get('why') or rec.get('error'), now))
        for s in rec.get('symbols', ()):
            sid -= 1
            con.execute('INSERT INTO temp.ov_symbols(id, file_id, repo, relpath, name, qname, kind, start_line, '
                        'end_line, signature, doc, norm_hash, struct_hash, body_lines, exported, is_test) '
                        'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                        (sid, fid, ov.repo, rel, s['name'], s['qname'], s['kind'], s['start'], s['end'],
                         s['signature'], s['doc'], s['norm_hash'], s['struct_hash'], s['body_lines'], s['exported'],
                         is_test))
        for imp in rec.get('imports', ()):
            iid -= 1
            con.execute('INSERT INTO temp.ov_imports(id, file_id, repo, relpath, module, tail, names, line, kind) '
                        'VALUES(?,?,?,?,?,?,?,?,?)', (iid, fid, ov.repo, rel, imp['module'], imp['tail'],
                                                      ','.join(imp['names']), imp['line'], imp['kind']))
            con.executemany('INSERT INTO temp.ov_import_names(import_id, file_id, name) VALUES(?,?,?)',
                            [(iid, fid, n) for n in imp['names']])
        rows = []
        for r in rec.get('refs', ()):
            rid -= 1
            rows.append((rid, fid, ov.repo, rel, r['caller'], r['callee'], r['full'], r['line'], r['kind']))
        con.executemany('INSERT INTO temp.ov_refs(id, file_id, repo, relpath, caller, callee, full, line, kind) '
                        'VALUES(?,?,?,?,?,?,?,?,?)', rows)
    con.execute('CREATE TEMP VIEW files AS SELECT * FROM main.files WHERE id NOT IN (SELECT id FROM temp.ov_hide) '
                'UNION ALL SELECT * FROM temp.ov_files')
    for t in ('symbols', 'imports', 'import_names', 'refs'):
        con.execute('CREATE TEMP VIEW %s AS SELECT * FROM main.%s WHERE file_id NOT IN (SELECT id FROM temp.ov_hide) '
                    'UNION ALL SELECT * FROM temp.ov_%s' % (t, t, t))
    q = ov.root.replace("'", "''")
    n = ov.repo.replace("'", "''")
    con.execute('CREATE TEMP TABLE IF NOT EXISTS ov_meta(key TEXT PRIMARY KEY, value TEXT)')
    con.execute('DELETE FROM temp.ov_meta')
    con.execute("INSERT INTO temp.ov_meta(key, value) VALUES('repo', ?)", (ov.repo,))
    if ov.ephemeral:
        nfiles = sum(1 for r, _ in recs.values() if r.get('lang') != 'skip')
        con.execute("CREATE TEMP VIEW repos AS SELECT name, root, include, indexed_at, files, index_ms FROM main.repos "
                    "UNION ALL SELECT '%s' AS name, '%s' AS root, '' AS include, %f AS indexed_at, %d AS files, 0 AS index_ms"
                    % (n, q, now, nfiles))
    else:
        con.execute("CREATE TEMP VIEW repos AS SELECT name, CASE WHEN name='%s' THEN '%s' ELSE root END AS root, include, "
                    "indexed_at, files, index_ms FROM main.repos" % (n, q))


def _drop(con):
    for t in TABLES + ('repos',):
        con.execute('DROP VIEW IF EXISTS temp.%s' % t)
    con.execute('DROP TABLE IF EXISTS temp.ov_meta')


def active(con):
    return con.execute("SELECT 1 FROM sqlite_temp_master WHERE type='view' AND name='symbols'").fetchone() is not None


def active_repo(con):
    if not active(con):
        return None
    try:
        r = con.execute("SELECT value FROM temp.ov_meta WHERE key='repo'").fetchone()
        return r[0] if r else None
    except Exception:
        return None


def build(con, cwd, max_files=None):
    """Parse the changed files of the worktree at cwd. -> Overlay (with .recs) or None."""
    t0 = time.perf_counter()
    m = match_repo(con, cwd)
    if not m:
        return None
    ov = Overlay(*m)
    max_files = MAX_FILES if max_files is None else max_files
    recs, left_out = {}, None
    for rel in changed_files(ov.indexed_root, ov.root, ephemeral=ov.ephemeral):
        if not _wanted(rel, ov.include):
            continue
        ap = os.path.join(ov.root, rel)
        try:
            st = os.lstat(ap)
        except OSError:
            if left_out is None:
                left_out = absent.left_out(ov.root)
            if rel not in left_out:   # off the disk in a partial checkout is not deleted: the index still has it
                ov.deleted.append(rel)
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        if not stat.S_ISREG(st.st_mode):
            ov.deleted.append(rel)
            continue
        if len(recs) >= max_files:
            ov.partial += 1
            ov.pending.add(rel)
            continue
        rec = _analyse(ap, rel, st)
        if rec.get('gone'):
            ov.deleted.append(rel)
            continue
        recs[rel] = (rec, st)
        ov.changed.append(rel)
        if rec['lang'] == 'skip':
            ov.skipped.append(rel)
    ov.recs = recs
    ov.ms = (time.perf_counter() - t0) * 1000
    return ov


def fresh_record(ov, rel):
    """In-memory parse of one worktree file (cached by stat), or None."""
    ap = os.path.join(ov.root, rel)
    try:
        st = os.lstat(ap)
    except OSError:
        return None
    rec = _analyse(ap, rel, st)
    return None if rec.get('gone') else rec


def fix_pending(ov, r, kind, name=None):
    """Results that land in a file past the cap carry index line numbers from the trunk: re-parse that file and
    rewrite them (find: by qname; callers: that file's refs to `name`). Bounded by the result count."""
    if not ov or not ov.pending or not isinstance(r, dict):
        return r
    hit = sorted({x['relpath'] for x in r.get('results', ()) if x.get('repo') == ov.repo and x['relpath'] in ov.pending})
    fixed = 0
    for rel in hit:
        rec = fresh_record(ov, rel)
        if rec is None:
            continue
        if kind == 'find':
            by = {s['qname']: s for s in rec.get('symbols', ())}
            keep = []
            for x in r['results']:
                if x.get('repo') == ov.repo and x['relpath'] == rel:
                    s = by.get(x['qname'])
                    if s is None:
                        continue
                    x['start'], x['end'] = s['start'], s['end']
                    x['loc'] = '%s:%s:%d-%d' % (ov.repo, rel, s['start'], s['end'])
                    fixed += 1
                keep.append(x)
            r['results'] = keep
            r['count'] = len(keep)
        elif kind == 'callers':
            old = [x for x in r['results'] if x.get('repo') == ov.repo and x['relpath'] == rel]
            tmpl = old[0] if old else {}
            fresh = [dict(tmpl, line=f['line'], caller=f['caller'] or '<module>', via=f['full'] or '', kind=f['kind'])
                     for f in rec.get('refs', ()) if f['callee'] == name]
            r['results'] = [x for x in r['results'] if not (x.get('repo') == ov.repo and x['relpath'] == rel)] + fresh
            fixed += len(fresh)
    r['lazy_fixed'] = fixed
    return r


@contextlib.contextmanager
def applied(con, cwd):
    """`with applied(con, cwd) as ov:` queries on con see the worktree at cwd; ov is None when cwd is not a checkout
    of an indexed repo (queries then run on the plain index)."""
    if not cwd:
        yield None
        return
    _drop(con)   # a previous block that died mid-way
    ov = build(con, cwd)
    if ov is None:
        yield None
        return
    try:
        t = time.perf_counter()
        con.execute('BEGIN')
        try:
            _create(con, ov, ov.recs)
            con.execute('COMMIT')
        except BaseException:
            con.execute('ROLLBACK')
            raise
        ov.ms += (time.perf_counter() - t) * 1000
        yield ov
    finally:
        _drop(con)
