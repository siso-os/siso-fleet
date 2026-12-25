"""Queries over the index. Every function returns plain JSON-able dicts; cli.py / mcp.py format them."""
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
import fcntl, json, math, os, posixpath, re, shlex, shutil, subprocess, sys, threading, time
from . import absent, config, db as dbm, filters, indexer, overlay


# --- helpers ------------------------------------------------------------------------------------------------------
class Ctx:
    """Per-query cache: repo roots and file lines."""

    def __init__(self, con):
        self.con = con
        self.roots = {r['name']: r['root'] for r in con.execute('SELECT name, root FROM repos')}
        self._lines = {}
        self._syms = {}
        self._sizes = {}
        self._kept = {}

    def abspath(self, repo, rel):
        """Where the file belongs in the checkout."""
        return os.path.join(self.roots.get(repo, ''), rel)

    def readable(self, repo, rel):
        """Where its text is on this disk: the checkout, or the copy kept of a file the checkout leaves out."""
        ap = self.abspath(repo, rel)
        if repo not in self._kept:
            place = absent.folder(self.con, repo)
            self._kept[repo] = place if os.path.isdir(place) else None
        if self._kept[repo] and not os.path.exists(ap):
            kept = os.path.join(self._kept[repo], rel)
            return kept if os.path.exists(kept) else ap
        return ap

    def file_bytes(self, frow):
        k = (frow['repo'], frow['relpath'])
        if k not in self._sizes:
            try:
                self._sizes[k] = os.path.getsize(self.readable(frow['repo'], frow['relpath']))
            except OSError:
                self._sizes[k] = frow['size']
        return self._sizes[k]

    def lines(self, repo, rel):
        k = (repo, rel)
        if k not in self._lines:
            try:
                with open(self.readable(repo, rel), 'rb') as f:
                    self._lines[k] = f.read().decode('utf-8', 'replace').split('\n')
            except OSError:
                self._lines[k] = []
        return self._lines[k]

    def line(self, repo, rel, n, width=160):
        ls = self.lines(repo, rel)
        if 1 <= n <= len(ls):
            s = ls[n - 1].strip()
            return s if len(s) <= width else s[:width - 3] + '...'
        return ''


def _loc(r):
    return '%s:%s:%d-%d' % (r['repo'], r['relpath'], r['start_line'], r['end_line'])


def _sym(r):
    return {'repo': r['repo'], 'relpath': r['relpath'], 'start': r['start_line'], 'end': r['end_line'],
            'name': r['name'], 'qname': r['qname'], 'kind': r['kind'], 'signature': r['signature'] or '',
            'doc': r['doc'] or '', 'loc': _loc(r)}


MAX_AGE = float(os.environ.get('SISO_CODEGRAPH_MAX_AGE', '60'))
CLI = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), 'bin', 'siso-codegraph.py')


def index_age(con):
    return time.time() - float(dbm.get_meta(con, 'last_index_at', 0) or 0)


def is_empty(con):
    return con.execute('SELECT 1 FROM files LIMIT 1').fetchone() is None


def ensure_fresh(con, repos_fn, max_age=MAX_AGE, workers=None):
    """Wait until an index older than max_age seconds is up to date."""
    return None if index_age(con) < max_age else indexer.index(con, repos_fn(), workers=workers)


def refresh_behind(con, db_path, max_age=MAX_AGE):
    """Bring an index older than max_age seconds up to date in a separate process, so the caller answers at once from
    the index it has. One at a time per index: the child holds the lock until it exits. Returns the child, or None."""
    if index_age(con) < max_age:
        return None
    fd = None
    try:
        fd = os.open(db_path + '.refresh.lock', os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return subprocess.Popen([sys.executable, CLI, '--db', db_path, 'index', '--catch-up'], pass_fds=(fd,),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
    except OSError:   # another one is running, or this process may not write here: answer from the index as it is
        return None
    finally:
        if fd is not None:
            os.close(fd)


# --- status ------------------------------------------------------------------------------------------------------
def status(con, db_path):
    size = sum(os.path.getsize(p) for p in (db_path, db_path + '-wal', db_path + '-shm') if os.path.exists(p))
    one = lambda q: con.execute(q).fetchone()[0]
    repos = [{'name': r['name'], 'root': r['root'], 'include': r['include'], 'files': r['files'],
              'indexed_at': r['indexed_at'],
              'age_s': int(time.time() - r['indexed_at']) if r['indexed_at'] else None}
             for r in con.execute('SELECT * FROM repos ORDER BY name')]
    langs = {r[0]: r[1] for r in con.execute('SELECT lang, count(*) FROM files GROUP BY lang')}
    last = dbm.get_meta(con, 'last_index_at')
    return {'db': db_path, 'db_bytes': size, 'repos': repos, 'files': sum(v for k, v in langs.items() if k != 'skip'),
            'langs': langs, 'symbols': one('SELECT count(*) FROM symbols'), 'refs': one('SELECT count(*) FROM refs'),
            'imports': one('SELECT count(*) FROM imports'),
            'edges': one('SELECT count(*) FROM refs') + one('SELECT count(*) FROM imports'),
            'packages': one('SELECT count(*) FROM packages'),
            'last_index_at': float(last) if last else None,
            'last_index_age_s': int(time.time() - float(last)) if last else None,
            'last_index_ms': int(dbm.get_meta(con, 'last_index_ms', 0) or 0)}


def coverage(con, repos=None):
    """Compare indexed repos & code files against the discoverable active estate registry."""
    t0 = time.perf_counter()
    repos = config.default_registry() if repos is None else repos
    listing = indexer.list_files(repos, quick={r['name'] for r in repos})
    indexed_by_repo = {
        r[0]: {'files': r[1], 'code': r[2], 'symbols': r[3]}
        for r in con.execute(
            "SELECT f.repo, sum(CASE WHEN f.lang!='skip' THEN 1 ELSE 0 END), "
            "sum(CASE WHEN f.lang IN ('py','ts','js','sh') THEN 1 ELSE 0 END), "
            "(SELECT count(*) FROM symbols s WHERE s.repo=f.repo) "
            "FROM files f GROUP BY f.repo"
        )
    }
    rows, missing = [], []
    disc_files = disc_code = idx_files = idx_code = 0
    for r in repos:
        name = r['name']
        allowed = [rel for rel in listing.get(name, ()) if filters.path_allowed(rel) and filters.maybe_lang(rel)]
        code_n = sum(1 for rel in allowed if os.path.splitext(rel)[1].lower() in filters.CODE_EXT)
        ix = indexed_by_repo.get(name, {'files': 0, 'code': 0, 'symbols': 0})
        disc_files += len(allowed)
        disc_code += code_n
        idx_files += min(ix['files'], len(allowed))
        idx_code += min(ix['code'], code_n)
        if ix['files'] == 0 and allowed:
            missing.append(name)
        pct = round(100.0 * min(ix['code'], code_n) / code_n, 1) if code_n else (100.0 if ix['files'] or not allowed else 0.0)
        rows.append({'name': name, 'root': r['root'], 'discoverable_files': len(allowed), 'discoverable_code': code_n,
                     'indexed_files': ix['files'], 'indexed_code': ix['code'], 'symbols': ix['symbols'],
                     'code_coverage_pct': pct})
    cov_pct = round(100.0 * idx_code / disc_code, 2) if disc_code else 100.0
    unidx_pct = round(max(0.0, 100.0 - cov_pct), 2)
    return {
        'discoverable_repos': len(repos),
        'indexed_repos': sum(1 for x in rows if x['indexed_files'] > 0),
        'missing_repos': missing,
        'discoverable_files': disc_files,
        'discoverable_code_files': disc_code,
        'indexed_files': idx_files,
        'indexed_code_files': idx_code,
        'code_coverage_pct': cov_pct,
        'unindexed_code_pct': unidx_pct,
        'repos': rows,
        'ms': round((time.perf_counter() - t0) * 1000, 1),
    }


def _fts_query(q):
    tokens = re.findall(r'\w+', q)
    parts = [word for token in tokens for word in dbm.words(token).split() or [token.lower()]]
    return ' AND '.join('"%s"*' % p.replace('"', '') for p in parts) or None


# Words that say nothing about which code is meant.
_FILLER = frozenset(('a an and any are as at be by can do does each every for from get has have how in into is it its of on one or our '
                     'own per so than that the their them then they this to two use uses using via we what when where which who why '
                     'with without your').split())
_ENDINGS = (('ies', ''), ('sses', 'ss'), ('ations', 'at'), ('ation', 'at'), ('ing', ''), ('ers', 'er'), ('ed', ''), ('es', 'e'), ('s', ''))
_IN_PATH, _IN_NAME, _IN_DOC, _IN_SIGNATURE = 2.0, 1.0, 0.8, 0.3
_MOST_WORDS = 8


def _stem(word):
    """'permissions' -> 'permission', 'policies' -> 'polic': short enough that a prefix search meets every form."""
    if len(word) > 4 and not word.endswith(('ss', 'us', 'is')):
        for end, put in _ENDINGS:
            if word.endswith(end) and len(word) - len(end) >= 3:
                return word[:-len(end)] + put
    return word[:-1] if len(word) > 4 and word.endswith('y') else word


def _asked(query):
    """The words of a description, in order, once each. One word (openDesk, Desk.open) is a name, not a description."""
    out = []
    if len(query.split()) < 2:
        return out
    for token in re.findall(r'\w+', query):
        for word in dbm.words(token).split() or [token.lower()]:
            word = _stem(word)
            if word not in _FILLER and len(word) > 1 and word not in out:
                out.append(word)
    return out[:_MOST_WORDS]


def _describe(con, asked, extra, args, limit):
    """The best symbol of each file that covers a description best. The words of a job are spread over a file: one in its
    folder, one in a function's name, one in a comment. So a word counts wherever the file has it, once, and a rare word
    counts for more than a common one."""
    total = con.execute('SELECT count(*) FROM files').fetchone()[0]
    files, symbols, met = {}, {}, {}
    for word in asked:
        here, mine = {}, {}
        for columns, weight in (('signature', _IN_SIGNATURE), ('doc', _IN_DOC), ('name words qname', _IN_NAME)):
            for sid, fid in con.execute('SELECT s.id, s.file_id FROM symbols_fts JOIN symbols s ON s.id = symbols_fts.rowid '
                                        'WHERE symbols_fts MATCH ?' + extra, ['{%s} : "%s"*' % (columns, word)] + args):
                here[fid] = weight
                mine[sid] = weight
        starts = [word + '%'] + ['%' + sep + word + '%' for sep in ('/', '-', '.', '\\_')]
        for (fid,) in con.execute("SELECT f.id FROM files f WHERE f.lang != 'skip' AND (" +
                                  ' OR '.join(["f.relpath LIKE ? ESCAPE '\\'"] * len(starts)) + ')', starts):
            here[fid] = _IN_PATH
        rare = math.log(1 + total / (1 + len(here)))
        for fid, weight in here.items():
            files[fid] = files.get(fid, 0) + rare * weight
            met[fid] = met.get(fid, 0) + 1
        for sid, weight in mine.items():
            symbols[sid] = symbols.get(sid, 0) + rare * weight
    ranked = sorted(files, key=lambda fid: -files[fid] * met[fid])[:limit * 4]
    if not ranked:
        return []
    best = {}
    for r in con.execute('SELECT s.* FROM symbols s WHERE s.file_id IN (%s)' % ','.join('?' * len(ranked)) + extra, ranked + args):
        mark = (symbols.get(r['id'], 0), r['exported'], r['body_lines'] or 0)
        if r['file_id'] not in best or mark > best[r['file_id']][0]:
            best[r['file_id']] = (mark, r)
    rows = [(files[fid] * met[fid] / len(asked) - best[fid][1]['is_test'] * 2.0, best[fid][1]) for fid in ranked if fid in best]
    rows.sort(key=lambda row: -row[0])
    # A file that has only a common word of the question is noise, not an answer.
    return [r for mark, r in rows if mark >= rows[0][0] * 0.3][:limit]


def find(con, query, repo=None, kind=None, limit=20):
    t0 = time.perf_counter()
    where, args = [], []
    if repo:
        alias = config.ALIASES.get(repo)
        if alias and not con.execute('SELECT 1 FROM repos WHERE name=?', (repo,)).fetchone():
            repo = alias
        where.append('s.repo=?'); args.append(repo)
    if kind:
        kinds = [k.strip() for k in kind.split(',')]
        if 'function' in kinds:
            kinds += ['async_function']
        where.append('s.kind IN (%s)' % ','.join('?' * len(kinds))); args.extend(kinds)
    extra = (' AND ' + ' AND '.join(where)) if where else ''
    seen, out, first = set(), [], {}

    def add(rows, how):
        for r in rows:
            if r['id'] in seen:
                continue
            seen.add(r['id'])
            same = r['norm_hash'] and (r['name'], r['norm_hash'])
            if same in first:   # the same code again: one result that names both places
                first[same].setdefault('copies', []).append(_loc(r))
                continue
            d = _sym(r)
            if same:
                first[same] = d
            d['match'] = how
            d['test'] = bool(r['is_test'])
            out.append(d)

    q = query.strip()
    exact = con.execute('SELECT s.* FROM symbols s WHERE (s.name=? OR s.qname=?)' + extra +
                        ' ORDER BY s.is_test, (s.name=? OR s.qname=?) DESC, s.exported DESC, s.kind="class" DESC, '
                        's.repo, s.relpath LIMIT ?', [q, q] + args + [q, q, limit * 2]).fetchall()
    if not exact:
        exact = con.execute('SELECT s.* FROM symbols s WHERE (s.name=? COLLATE NOCASE OR s.qname=? COLLATE NOCASE)' +
                            extra + ' ORDER BY s.is_test, s.exported DESC LIMIT ?', [q, q] + args + [limit]).fetchall()
    add(exact, 'exact')
    if overlay.active(con):   # worktree overlay symbols are not in FTS: match them directly and never crowd them out
        toks = [t for t in dbm.words(q).split() if t] or [q.lower()]
        cond = ' AND '.join([
            "(lower(s.qname) LIKE ? OR lower(s.relpath) LIKE ? OR lower(coalesce(s.signature,'')) LIKE ? "
            "OR lower(coalesce(s.doc,'')) LIKE ?)"
        ] * len(toks))
        targs = [x for t in toks for x in ('%' + t + '%',) * 4]
        rows = con.execute('SELECT s.* FROM temp.ov_symbols s WHERE ' + cond + extra +
                           ' ORDER BY s.is_test, s.exported DESC, length(s.name) LIMIT ?',
                           targs + args + [limit]).fetchall()
        add(rows, 'worktree')
    asked = _asked(q)
    if len(out) < limit and len(asked) > 1:
        add(_describe(con, asked, extra, args, limit), 'words')
    if len(out) < limit:
        fq = _fts_query(q)
        if fq:
            try:
                rows = con.execute(
                    'SELECT s.*, bm25(symbols_fts, 10.0, 6.0, 4.0, 0.5, 1.0, 1.5, 0.5) AS rk FROM symbols_fts '
                    'JOIN symbols s ON s.id = symbols_fts.rowid WHERE symbols_fts MATCH ?' + extra +
                    ' ORDER BY rk + s.is_test * 2.0 - s.exported * 0.5 + (length(s.name) * 0.02) LIMIT ?',
                    [fq] + args + [limit * 2]).fetchall()
            except Exception:
                rows = []
            add(rows, 'fts')
    out = out[:limit]
    return {'query': query, 'results': out, 'count': len(out), 'ms': round((time.perf_counter() - t0) * 1000, 2)}


# --- callers -----------------------------------------------------------------------------------------------------
def _split_symbol(symbol):
    s = symbol.strip()
    s = s.split(':')[-1] if ':' in s and not s.startswith('/') else s
    name = re.split(r'[.#]', s)[-1]
    return s, name


def callers(con, symbol, repo=None, limit=30, ctx=None, exclude=None, def_file=None):
    """Call sites + importers of a symbol (by name, so ranked): files that import the defining file come first,
    files that define their own symbol of the same name (shadowing) come last. def_file=(repo, relpath) of the
    definition; found automatically when the name has exactly one non-test definition."""
    t0 = time.perf_counter()
    ctx = ctx or Ctx(con)
    full, name = _split_symbol(symbol)
    qual = full if '.' in full else None
    defs = {(r[0], r[1]) for r in con.execute(
        "SELECT repo, relpath FROM symbols WHERE (qname=? OR name=?) AND is_test=0 AND kind NOT IN ('type','const')",
        (full, name))}
    if def_file is None and len(defs) == 1:
        def_file = next(iter(defs))
    near = set()
    if def_file:
        pkgs = [dict(r) for r in con.execute('SELECT * FROM packages')]
        near = {def_file} | {(x[0], x[1]) for x in _importers(con, def_file[0], def_file[1], pkgs)}
    shadow = defs - near
    args = [name]
    rw = ''
    if repo:
        rw = ' AND repo=?'; args.append(repo)
    rows = con.execute('SELECT repo, relpath, line, caller, full, kind, file_id FROM refs WHERE callee=?' + rw,
                       args).fetchall()
    tests = {r[0] for r in con.execute('SELECT id FROM files WHERE is_test=1 AND id IN (SELECT DISTINCT file_id FROM '
                                       'refs WHERE callee=?)', (name,))}
    seen, items = set(), []
    for r in rows:
        k = (r['repo'], r['relpath'], r['line'])
        if k in seen or (exclude and exclude(r)):
            continue
        seen.add(k)
        score = 0
        f = r['full'] or ''
        if qual:
            qt = qual.split('.', 1)[-1] if '.' in qual else qual
            if f == qual or f.endswith('.' + qual) or f.endswith(qt):
                score -= 2
            elif '.' in f and not f.startswith(('this.', 'self.', 'cls.')):
                score += 1
        if r['file_id'] in tests:
            score += 3
        fk = (r['repo'], r['relpath'])
        if fk in near:
            score -= 4
        elif fk in shadow:
            score += 5
        items.append((score, r['repo'], r['relpath'], r['line'], {
            'repo': r['repo'], 'relpath': r['relpath'], 'line': r['line'], 'caller': r['caller'] or '<module>',
            'via': f, 'kind': r['kind'], 'test': r['file_id'] in tests, 'linked': fk in near,
            'shadowed': fk in shadow}))
    iargs = [name] + ([repo] if repo else [])
    imp = con.execute('SELECT i.repo, i.relpath, i.line, i.module FROM import_names n JOIN imports i ON i.id=n.import_id '
                      'WHERE n.name=?' + (' AND i.repo=?' if repo else ''), iargs).fetchall()
    for r in imp:
        k = (r['repo'], r['relpath'], r['line'])
        if k in seen:
            continue
        seen.add(k)
        fk = (r['repo'], r['relpath'])
        items.append((1 - 4 * (fk in near), r['repo'], r['relpath'], r['line'], {
            'repo': r['repo'], 'relpath': r['relpath'], 'line': r['line'], 'caller': '<import>', 'via': r['module'],
            'kind': 'import', 'test': filters.is_test(r['relpath']), 'linked': fk in near, 'shadowed': False}))
    items.sort(key=lambda x: x[:4])
    total = len(items)
    res = []
    for it in items[:limit]:
        d = it[4]
        d['code'] = ctx.line(d['repo'], d['relpath'], d['line'])
        res.append(d)
    repos = sorted({x[1] for x in items})
    return {'symbol': symbol, 'name': name, 'total': total, 'repos': repos, 'results': res,
            'definition': '%s:%s' % def_file if def_file else None, 'definitions': len(defs),
            'ms': round((time.perf_counter() - t0) * 1000, 2)}


# --- slice -------------------------------------------------------------------------------------------------------
def _file_row(con, repo, rel):
    return con.execute('SELECT * FROM files WHERE repo=? AND relpath=?', (repo, rel)).fetchone()


def _fresh_symbols(con, ctx, frow):
    """Symbols for a file; re-parsed in memory when the file changed since it was indexed (cached per Ctx)."""
    k = (frow['repo'], frow['relpath'])
    if k in ctx._syms:
        return ctx._syms[k]
    ap = ctx.readable(frow['repo'], frow['relpath'])
    try:
        st = os.stat(ap)
    except OSError:
        st = None
    if st and (st.st_mtime_ns != frow['mtime_ns'] or st.st_size != frow['size']):
        try:
            with open(ap, 'rb') as f:
                rec = indexer.analyse(frow['relpath'], f.read())
            syms = [{'repo': frow['repo'], 'relpath': frow['relpath'], 'start_line': s['start'], 'end_line': s['end'],
                     'name': s['name'], 'qname': s['qname'], 'kind': s['kind'], 'signature': s['signature'],
                     'doc': s['doc'], 'is_test': frow['is_test'], 'exported': s['exported']}
                    for s in rec.get('symbols', ())]
            ctx._syms[k] = syms
            return syms
        except OSError:
            pass
    syms = [dict(r) for r in con.execute('SELECT * FROM symbols WHERE file_id=?', (frow['id'],))]
    ctx._syms[k] = syms
    return syms


def _rel_for_abs(ctx, path):
    ap = os.path.realpath(os.path.expanduser(path))
    best = None
    for name, root in ctx.roots.items():
        if ap == root or ap.startswith(root.rstrip('/') + '/'):
            if best is None or len(root) > len(ctx.roots[best]):
                best = name
    if best is None:
        return None, None
    return best, os.path.relpath(ap, ctx.roots[best]).replace(os.sep, '/')


def resolve_target(con, target, repo=None, ctx=None):
    """-> (file_row, symbol_dict or None, line or None, alternatives, error)."""
    ctx = ctx or Ctx(con)
    t = target.strip()
    frow, rest = None, None
    if t.startswith(('/', '~')):
        path, _, rest = t.partition(':')
        r, rel = _rel_for_abs(ctx, path)
        if r is None:
            return None, None, None, [], 'path is not inside an indexed repo: %s' % path
        frow = _file_row(con, r, rel)
        if frow is None:
            return None, None, None, [], 'file not indexed: %s:%s' % (r, rel)
    else:
        parts = t.split(':')
        if len(parts) >= 2 and parts[0] not in ctx.roots and config.ALIASES.get(parts[0]) in ctx.roots:
            parts[0] = config.ALIASES[parts[0]]
        if len(parts) >= 2 and parts[0] in ctx.roots:
            frow = _file_row(con, parts[0], parts[1])
            if frow is None:
                return None, None, None, [], 'file not indexed: %s:%s' % (parts[0], parts[1])
            rest = ':'.join(parts[2:])
        elif len(parts) >= 2 and '/' in parts[0] or (len(parts) >= 2 and '.' in parts[0] and parts[1].isdigit()):
            ov_repo = None if repo else overlay.active_repo(con)
            cand = con.execute('SELECT * FROM files WHERE relpath=?' + (' AND repo=?' if repo else ''),
                               [parts[0]] + ([repo] if repo else [])).fetchall()
            if not cand:
                return None, None, None, [], 'file not indexed: %s' % parts[0]
            if ov_repo:
                cand = sorted(cand, key=lambda r: (0 if r['repo'] == ov_repo else 1, r['repo']))
            frow, rest = cand[0], ':'.join(parts[1:])
    if frow is not None:
        syms = _fresh_symbols(con, ctx, frow)
        if not rest:
            return frow, None, 1, [], None
        if rest.isdigit():
            ln = int(rest)
            inner = [s for s in syms if s['start_line'] <= ln <= s['end_line'] and s['kind'] not in ('const', 'type')]
            inner = inner or [s for s in syms if s['start_line'] <= ln <= s['end_line']]
            inner.sort(key=lambda s: s['end_line'] - s['start_line'])
            return frow, (inner[0] if inner else None), ln, [], None
        m = [s for s in syms if s['qname'] == rest] or [s for s in syms if s['name'] == rest]
        if not m:
            return frow, None, None, [], 'no symbol %r in %s:%s' % (rest, frow['repo'], frow['relpath'])
        return frow, m[0], None, [], None
    # bare symbol
    sym = t
    args = [sym, sym] + ([repo] if repo else [])
    rows = con.execute('SELECT s.*, f.mtime_ns AS f_mtime FROM symbols s JOIN files f ON f.id=s.file_id '
                       'WHERE (s.qname=? OR s.name=?)' + (' AND s.repo=?' if repo else '') +
                       ' ORDER BY (s.qname=?) DESC, s.is_test, s.exported DESC, '
                       "(s.kind IN ('function','async_function','method','class')) DESC, "
                       '(s.end_line - s.start_line) DESC LIMIT 12', args + [sym]).fetchall()
    if not rows:
        f = find(con, sym, repo=repo, limit=5)['results']
        if not f:
            return None, None, None, [], 'no symbol matches %r' % sym
        return None, None, None, [x['loc'] + ' ' + x['qname'] for x in f], 'no exact symbol %r; closest:' % sym
    best = dict(rows[0])
    frow = _file_row(con, best['repo'], best['relpath'])
    fresh = [s for s in _fresh_symbols(con, ctx, frow) if s['qname'] == best['qname']]
    if fresh:
        best = fresh[0]
    alts = [_loc(r) + ' ' + r['qname'] for r in rows[1:6]]
    return frow, best, None, alts, None


def slice_(con, target, context=2, with_callers=5, repo=None, full=False, max_lines=400, ctx=None):
    t0 = time.perf_counter()
    ctx = ctx or Ctx(con)
    frow, sym, line, alts, err = resolve_target(con, target, repo, ctx)
    if err:
        return {'target': target, 'error': err, 'alternatives': alts}
    lines = ctx.lines(frow['repo'], frow['relpath'])
    n = len(lines)
    outline = None
    if sym:
        a, b = sym['start_line'], sym['end_line']
        lo, hi = max(1, a - context), min(n, b + context)
        if sym['kind'] == 'class' and (b - a) > 150 and not full:
            members = [s for s in _fresh_symbols(con, ctx, frow)
                       if s['qname'].startswith(sym['qname'] + '.') and s['qname'].count('.') == sym['qname'].count('.') + 1]
            outline = sorted(members, key=lambda s: s['start_line'])
    else:
        lo, hi = max(1, (line or 1) - max(context, 10)), min(n, (line or 1) + max(context, 10))
    out_lines = []
    width = len(str(hi))
    if outline is not None:
        head_end = min(hi, lo + context + 6)
        for i in range(lo, head_end + 1):
            out_lines.append('%*d| %s' % (width, i, lines[i - 1]))
        out_lines.append('%s  ... outline: %d members (slice <Class.member> for a body, or --full) ...' % (' ' * width, len(outline)))
        for s in outline:
            if s['start_line'] > head_end:
                out_lines.append('%*d| %s   [%d-%d]' % (width, s['start_line'], lines[s['start_line'] - 1].rstrip(),
                                                         s['start_line'], s['end_line']))
    else:
        for i in range(lo, hi + 1):
            if len(out_lines) >= max_lines:
                out_lines.append('%s  ... truncated at %d lines (end %d; --max-lines / --full) ...' % (' ' * width, max_lines, hi))
                break
            out_lines.append('%*d| %s' % (width, i, lines[i - 1]))
    code = '\n'.join(out_lines)
    fbytes = ctx.file_bytes(frow)
    res = {'target': target, 'repo': frow['repo'], 'relpath': frow['relpath'],
           'abspath': ctx.abspath(frow['repo'], frow['relpath']), 'start': lo, 'end': hi,
           'symbol': None, 'code': code, 'bytes': len(code.encode()), 'file_bytes': fbytes,
           'file_lines': n, 'alternatives': alts}
    if sym:
        res['symbol'] = {'qname': sym['qname'], 'kind': sym['kind'], 'start': sym['start_line'],
                         'end': sym['end_line'], 'signature': sym['signature'] or ''}
        if with_callers:
            here = (frow['repo'], frow['relpath'], sym['start_line'], sym['end_line'])
            c = callers(con, sym['qname'], limit=with_callers, ctx=ctx, def_file=(frow['repo'], frow['relpath']),
                        exclude=lambda r: r['repo'] == here[0] and r['relpath'] == here[1]
                        and here[2] <= r['line'] <= here[3])
            res['callers'] = c['results']
            res['callers_total'] = c['total']
    res['saved_pct'] = round(100.0 * (1 - res['bytes'] / fbytes), 1) if fbytes else 0.0
    res['ms'] = round((time.perf_counter() - t0) * 1000, 2)
    return res


MAX_BATCH = 15


def slice_batch(con, targets, context=2, with_callers=0, repo=None, full=False, max_lines=400, ctx=None):
    """Up to MAX_BATCH slices in one call, sharing one file cache. Identical slices (two targets resolving to the same
    lines) are returned once. Receipt: returned_bytes (sum of distinct slices) vs full_files_bytes (each distinct file
    once: what reading the whole files would have cost), saved_pct."""
    t0 = time.perf_counter()
    ctx = ctx or Ctx(con)
    if isinstance(targets, str):
        targets = [targets]
    targets = [t for t in (x.strip() for x in targets) if t]
    skipped = targets[MAX_BATCH:]
    seen, slices, files = {}, [], {}
    for i, tgt in enumerate(targets[:MAX_BATCH], 1):
        r = slice_(con, tgt, context, with_callers, repo, full, max_lines, ctx)
        r['n'] = i
        if r.get('error'):
            slices.append(r)
            continue
        k = (r['repo'], r['relpath'], r['start'], r['end'])
        if k in seen:
            r = {'n': i, 'target': tgt, 'duplicate_of': seen[k], 'repo': r['repo'], 'relpath': r['relpath'],
                 'start': r['start'], 'end': r['end'], 'bytes': 0}
        else:
            seen[k] = i
            files[(r['repo'], r['relpath'])] = r['file_bytes']
        slices.append(r)
    returned = sum(x.get('bytes', 0) for x in slices if not x.get('error'))
    full_b = sum(files.values())
    return {'targets': len(targets), 'slices': slices, 'skipped': skipped, 'max_targets': MAX_BATCH,
            'ok': sum(1 for x in slices if not x.get('error') and not x.get('duplicate_of')),
            'errors': sum(1 for x in slices if x.get('error')),
            'duplicates': sum(1 for x in slices if x.get('duplicate_of')),
            'files': len(files), 'returned_bytes': returned, 'full_files_bytes': full_b,
            'saved_bytes': max(0, full_b - returned),
            'saved_pct': round(100.0 * (1 - returned / full_b), 1) if full_b else 0.0,
            'ms': round((time.perf_counter() - t0) * 1000, 2)}


def with_cwd(con, cwd, fn, *a, **kw):
    """Run query fn(con, ...) with the worktree overlay for cwd applied; adds an `overlay` receipt to dict results."""
    if not cwd:
        return fn(con, *a, **kw)
    with overlay.applied(con, cwd) as ov:
        r = fn(con, *a, **kw)
        if ov and ov.pending and fn is find:
            r = overlay.fix_pending(ov, r, 'find')
        elif ov and ov.pending and fn is callers and isinstance(r, dict):
            ctx = Ctx(con)
            r = overlay.fix_pending(ov, r, 'callers', r.get('name'))
            for x in r.get('results', ()):
                x['code'] = ctx.line(x['repo'], x['relpath'], x['line'])
        if isinstance(r, dict):
            r['overlay'] = ov.info() if ov else {'error': 'cwd is not a checkout of an indexed repo: %s' % cwd}
        return r


# --- blast -------------------------------------------------------------------------------------------------------
_TS_EXT = ('.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs', '.d.ts')
_GENERIC = {'index', '__init__', 'main', 'utils', 'util', 'types', 'constants', 'config', 'helpers', 'lib', 'mod',
            'app', 'server', 'client', 'common', 'test', 'cli', 'run', 'setup', 'README', 'package'}


def _stem(rel):
    base = rel.rsplit('/', 1)[-1]
    for ext in ('.d.ts',) + _TS_EXT + ('.py', '.pyi', '.sh', '.bash', '.zsh'):
        if base.endswith(ext):
            return base[:-len(ext)]
    return base


def _keys(rel):
    st = _stem(rel)
    keys = {st}
    if st in ('index', '__init__', 'mod') and '/' in rel:
        keys.add(rel.rsplit('/', 2)[-2])
    return keys


def _ts_candidates(p):
    p = posixpath.normpath(p)
    c = [p]
    for e in ('.js', '.mjs', '.cjs', '.jsx'):
        if p.endswith(e):
            b = p[:-len(e)]
            c += [b + x for x in ('.ts', '.tsx', '.mts', '.cts')]
    c += [p + e for e in _TS_EXT] + [p + '/index' + e for e in _TS_EXT]
    return c


def _resolves(imp, target_rel):
    """Does import row `imp` (from file imp.relpath) point at target_rel (same repo)?"""
    mod, src = imp['module'], imp['relpath']
    d = posixpath.dirname(src)
    if imp['lang'] == 'py':
        lvl = len(mod) - len(mod.lstrip('.'))
        body = mod[lvl:].replace('.', '/')
        if lvl:
            base = d
            for _ in range(lvl - 1):
                base = posixpath.dirname(base)
            roots = [base]
        else:
            roots, cur = [], d
            while True:
                roots.append(cur)
                if not cur:
                    break
                cur = posixpath.dirname(cur)
            roots += ['src']
        for r in roots:
            p = posixpath.join(r, body) if body else r
            if target_rel in (p + '.py', p + '.pyi', p + '/__init__.py'):
                return True
        # dotted absolute import from a sys.path root we cannot see (e.g. tools/ added at runtime)
        return not lvl and '/' in body and (target_rel.endswith('/' + body + '.py') or
                                             target_rel.endswith('/' + body + '/__init__.py'))
    if imp['kind'] == 'source':
        if '$' in mod:
            return mod.rsplit('/', 1)[-1] == target_rel.rsplit('/', 1)[-1]
        return target_rel in (posixpath.normpath(posixpath.join(d, mod)), posixpath.normpath(mod))
    if mod.startswith('.'):
        return target_rel in _ts_candidates(posixpath.join(d, mod))
    if mod.startswith(('@/', '~/')):
        cur = d
        while True:
            for pre in ('src', 'app', ''):
                if target_rel in _ts_candidates(posixpath.join(cur, pre, mod[2:])):
                    return True
            if not cur:
                return False
            cur = posixpath.dirname(cur)
    return False


def _importers(con, repo, rel, pkgs):
    """[(repo, relpath, line, module)] of files that import (repo, rel)."""
    out = []
    keys = _keys(rel)
    q = ('SELECT i.*, f.lang FROM imports i JOIN files f ON f.id=i.file_id WHERE i.repo=? AND i.tail IN (%s)'
         % ','.join('?' * len(keys)))
    for imp in con.execute(q, [repo] + sorted(keys)):
        if imp['relpath'] != rel and _resolves(imp, rel):
            out.append((imp['repo'], imp['relpath'], imp['line'], imp['module']))
    # workspace package imports (cross-repo): @scope/pkg, @scope/pkg/sub
    for p in pkgs:
        if p['repo'] != repo or not (rel.startswith(p['dir'] + '/') or p['dir'] == ''):
            continue
        inner = rel[len(p['dir']) + 1:] if p['dir'] else rel
        main = posixpath.normpath(p['main'] or 'index') if p['main'] else ''
        for imp in con.execute('SELECT * FROM imports WHERE module=? OR module LIKE ?', (p['name'], p['name'] + '/%')):
            if (imp['repo'], imp['relpath']) == (repo, rel):
                continue
            sub = imp['module'][len(p['name']):].lstrip('/')
            ok = False
            if not sub:
                stem = _stem(inner)
                ok = (main and posixpath.splitext(main)[0] in (posixpath.splitext(inner)[0],)) or \
                     inner in [x for b in ('index', 'src/index') for x in _ts_candidates(b)] or \
                     (main and inner in _ts_candidates(posixpath.splitext(main)[0].replace('dist/', 'src/'))) or \
                     (stem == 'index' and inner.count('/') <= 1)
            else:
                ok = any(inner in _ts_candidates(posixpath.join(pre, sub)) for pre in ('', 'src'))
            if ok:
                out.append((imp['repo'], imp['relpath'], imp['line'], imp['module']))
    return out


_RG_MAX_WORKERS = max(1, min(4, os.cpu_count() or 2))
_RG_DEADLINE_S = float(os.environ.get('SISO_CODEGRAPH_RG_DEADLINE_S', '20'))
_RG_BATCH_SIZE = 2500


def _string_refs(ctx, con, tokens, exclude, limit=200, repo=None, cross_repo=False,
                 deadline_s=None, max_workers=None):
    """Files that mention one of tokens as a whole word ('-', '_', '.', '/' count as word chars on the
    left/right edges only when alphanumeric-adjacent). Scoped to `repo` by default unless `cross_repo=True`;
    rg runs are single-threaded (`-j1`), bounded to a small worker pool, and share one wall-clock deadline."""
    indexed = {}
    if repo and not cross_repo:
        rows = con.execute("SELECT repo, relpath, is_test FROM files WHERE lang!='skip' AND repo=?", (repo,))
    else:
        rows = con.execute("SELECT repo, relpath, is_test FROM files WHERE lang!='skip'")
    for r in rows:
        if not filters.path_allowed(r[1]):
            continue
        indexed[(r[0], r[1])] = r[2]
    hits = []
    if not indexed or not tokens:
        return hits
    pat = re.compile('(?<![A-Za-z0-9_-])(?:%s)(?![A-Za-z0-9_])' % '|'.join(re.escape(t) for t in tokens))
    rg = shutil.which('rg')
    cand = []
    budget = _RG_DEADLINE_S if deadline_s is None else float(deadline_s)
    deadline = time.monotonic() + max(0.0, budget)
    if rg:
        ap_to_key = {}
        scan_paths = []
        for (name, rel) in indexed:
            if (name, rel) in exclude:
                continue
            if name not in ctx.roots:
                continue
            ap = ctx.readable(name, rel)
            ap_to_key[ap] = (name, rel)
            scan_paths.append(ap)
        base_cmd = [rg, '-j1', '-l', '-F', '--no-messages', '-S', '--max-filesize', '1M']
        for t in tokens:
            base_cmd += ['-e', t]
        batches = [scan_paths[i:i + _RG_BATCH_SIZE] for i in range(0, len(scan_paths), _RG_BATCH_SIZE)]
        if batches:
            cap = _RG_MAX_WORKERS if max_workers is None else int(max_workers)
            workers = max(1, min(len(batches), cap))
            stop = threading.Event()
            active_lock = threading.Lock()
            active = set()

            def _kill_active():
                with active_lock:
                    procs = list(active)
                for proc in procs:
                    try:
                        proc.kill()
                    except OSError:
                        pass

            def _run_batch(batch):
                if stop.is_set():
                    return []
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stop.set()
                    return []
                try:
                    proc = subprocess.Popen(
                        base_cmd + ['--'] + batch,
                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                    )
                except OSError:
                    return []
                with active_lock:
                    if stop.is_set():
                        try:
                            proc.kill()
                            proc.wait(timeout=1)
                        except OSError:
                            pass
                        return []
                    active.add(proc)
                try:
                    out, _ = proc.communicate(timeout=remaining)
                    return out.splitlines()
                except (OSError, subprocess.SubprocessError):
                    stop.set()
                    _kill_active()
                    try:
                        proc.kill()
                        proc.wait(timeout=2)
                    except OSError:
                        pass
                    return []
                finally:
                    with active_lock:
                        active.discard(proc)

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = [pool.submit(_run_batch, b) for b in batches]
                for fut in futs:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or stop.is_set():
                        stop.set()
                        _kill_active()
                        for rem in futs:
                            rem.cancel()
                        break
                    try:
                        for ap in fut.result(timeout=remaining):
                            k = ap_to_key.get(ap)
                            if k is not None:
                                cand.append(k)
                    except (FuturesTimeoutError, TimeoutError, OSError, subprocess.SubprocessError):
                        stop.set()
                        _kill_active()
                        for rem in futs:
                            rem.cancel()
                        break
    else:
        cand = list(indexed)
    for repo_name, rel in cand:
        if time.monotonic() >= deadline:
            break
        if (repo_name, rel) in exclude:
            continue
        ls = ctx.lines(repo_name, rel)
        for i, l in enumerate(ls):
            if pat.search(l):
                hits.append({'repo': repo_name, 'relpath': rel, 'line': i + 1, 'code': ctx.line(repo_name, rel, i + 1),
                             'test': bool(indexed[(repo_name, rel)])})
                break
        if len(hits) >= limit:
            break
    return hits


def blast(con, repo, relpath, depth=2, limit=40, ctx=None, cross_repo=False):
    t0 = time.perf_counter()
    ctx = ctx or Ctx(con)
    if repo not in ctx.roots and relpath.startswith(('/', '~')):
        repo, relpath = _rel_for_abs(ctx, relpath)
    if repo is None or _file_row(con, repo, relpath) is None:
        return {'error': 'file not indexed: %s:%s' % (repo, relpath)}
    pkgs = [dict(r) for r in con.execute('SELECT * FROM packages')]
    levels, seen = [], {(repo, relpath)}
    frontier = [(repo, relpath)]
    for lvl in range(1, max(1, depth) + 1):
        nxt = []
        for (r, rel) in frontier:
            for (ir, irel, line, mod) in _importers(con, r, rel, pkgs):
                if (ir, irel) in seen:
                    continue
                seen.add((ir, irel))
                nxt.append({'repo': ir, 'relpath': irel, 'line': line, 'via': mod, 'imports': '%s:%s' % (r, rel),
                            'level': lvl, 'test': filters.is_test(irel)})
        if not nxt:
            break
        levels.append(nxt)
        frontier = [(x['repo'], x['relpath']) for x in nxt]
    importers = [x for lv in levels for x in lv]
    # tests: importer tests + name-matched tests in the same repo + tests that mention the file
    stem = _stem(relpath)
    tests = {(x['repo'], x['relpath']): 'imports' for x in importers if x['test']}
    pats = ['test_%s.py' % stem, '%s_test.py' % stem, 'test-%s' % stem, '%s.test.' % stem, '%s.spec.' % stem,
            'test_%s.' % stem.replace('-', '_')]
    for r in con.execute('SELECT relpath FROM files WHERE repo=? AND is_test=1', (repo,)):
        base = r[0].rsplit('/', 1)[-1]
        if any(base.startswith(p) or base == p for p in pats):
            tests.setdefault((repo, r[0]), 'name')
    base = relpath.rsplit('/', 1)[-1]
    tokens = {base}
    if stem in _GENERIC or len(stem) < 4:
        tokens = {'/'.join(relpath.split('/')[-2:])}
    elif '.' not in base or relpath.startswith(('bin/', 'scripts/')):
        tokens.add(stem)
    srefs = _string_refs(ctx, con, sorted(tokens), exclude={(repo, relpath)} | set(tests) |
                         {(x['repo'], x['relpath']) for x in importers}, limit=limit * 3,
                         repo=repo, cross_repo=cross_repo)
    for s in srefs:
        if s['test']:
            tests.setdefault((s['repo'], s['relpath']), 'mentions')
    srefs = [s for s in srefs if not s['test']]
    cross = sorted({x['repo'] for x in importers + srefs if x['repo'] != repo})
    return {'repo': repo, 'relpath': relpath, 'depth': depth, 'tokens': sorted(tokens),
            'levels': [lv[:limit] for lv in levels], 'importers_total': len(importers),
            'tests': [{'repo': k[0], 'relpath': k[1], 'why': v} for k, v in sorted(tests.items())][:limit],
            'tests_total': len(tests), 'string_refs': srefs[:limit], 'string_refs_total': len(srefs),
            'cross_repos': cross, 'ms': round((time.perf_counter() - t0) * 1000, 2)}


# --- dupes -------------------------------------------------------------------------------------------------------
def dupes(con, min_lines=12, cross_repo_only=False, limit=25, include_tests=False, files=True):
    t0 = time.perf_counter()
    tw = '' if include_tests else ' AND is_test=0'
    groups = []
    used = set()
    for col, how in (('norm_hash', 'exact'), ('struct_hash', 'structural')):
        q = ('SELECT %s AS h, count(*) AS n, count(DISTINCT repo) AS nr, max(body_lines) AS bl FROM symbols '
             "WHERE %s IS NOT NULL AND body_lines>=? AND kind IN ('function','async_function','method')%s "
             'GROUP BY %s HAVING n>1' % (col, col, tw, col))
        if cross_repo_only:
            q += ' AND nr>1'
        for g in con.execute(q, (min_lines,)).fetchall():
            mem = con.execute('SELECT * FROM symbols WHERE %s=? AND body_lines>=? AND kind IN '
                              "('function','async_function','method')%s ORDER BY repo, relpath" % (col, tw),
                              (g['h'], min_lines)).fetchall()
            ids = frozenset(m['id'] for m in mem)
            if how == 'structural' and (ids in used or len({m['norm_hash'] for m in mem}) == 1):
                continue
            used.add(ids)
            # one row per (repo, relpath, start): the same physical code never counts twice
            uniq = {(m['repo'], m['relpath'], m['start_line']): m for m in mem}
            mem = list(uniq.values())
            if len(mem) < 2:
                continue
            nr = len({m['repo'] for m in mem})
            if cross_repo_only and nr < 2:
                continue
            bl = max(m['body_lines'] for m in mem)
            score = bl * (len(mem) - 1) * (2 if nr > 1 else 1) * (1.0 if how == 'exact' else 0.7)
            groups.append({'kind': how, 'lines': bl, 'copies': len(mem), 'repos': sorted({m['repo'] for m in mem}),
                           'cross_repo': nr > 1, 'score': round(score, 1),
                           'names': sorted({m['qname'] for m in mem})[:6],
                           'members': [{'loc': _loc(m), 'qname': m['qname'], 'signature': m['signature'] or ''}
                                       for m in mem][:12]})
    groups.sort(key=lambda g: (-g['score'], g['names']))
    fgroups = []
    if files:
        q = ("SELECT fp_hash, count(*) AS n, count(DISTINCT repo) AS nr, max(fp_lines) AS fl FROM files WHERE "
             "fp_hash IS NOT NULL AND fp_lines>=?%s AND lang IN ('py','ts','js','sh') GROUP BY fp_hash HAVING n>1"
             % tw)
        for g in con.execute(q, (max(min_lines, 20),)).fetchall():
            if cross_repo_only and g['nr'] < 2:
                continue
            mem = con.execute('SELECT repo, relpath FROM files WHERE fp_hash=? ORDER BY repo, relpath',
                              (g['fp_hash'],)).fetchall()
            fgroups.append({'lines': g['fl'], 'copies': g['n'], 'cross_repo': g['nr'] > 1,
                            'score': g['fl'] * (g['n'] - 1) * (2 if g['nr'] > 1 else 1),
                            'files': ['%s:%s' % (m[0], m[1]) for m in mem][:12]})
        fgroups.sort(key=lambda g: -g['score'])
    return {'min_lines': min_lines, 'groups_total': len(groups), 'groups': groups[:limit],
            'cross_repo_groups': sum(1 for g in groups if g['cross_repo']),
            'dup_lines': sum(g['lines'] * (g['copies'] - 1) for g in groups),
            'file_groups_total': len(fgroups), 'file_groups': fgroups[:limit],
            'ms': round((time.perf_counter() - t0) * 1000, 2)}


# --- impact-tests ------------------------------------------------------------------------------------------------
_FALLBACK_BASENAMES = frozenset({
    'package.json', 'package-lock.json', 'pnpm-lock.yaml', 'pnpm-workspace.yaml', 'yarn.lock', 'bun.lockb',
    'tsconfig.json', 'layers.json', 'gates.config.json', 'capabilities.json', 'contract.api.ts',
    'pyproject.toml', 'setup.py', 'setup.cfg', 'requirements.txt', 'conftest.py', 'makefile',
})
_FALLBACK_PATH_RE = re.compile(
    r'(^|/)\.github/workflows/|'
    r'(^|/)(?:tsconfig\.[^/]+\.json|gates\.config\.[^/]+|contract\.api\.[^/]+|'
    r'[^/]+\.contract\.(?:ts|mts|cts|tsx|js|mjs|cjs|py)|'
    r'[^/]+\.schema\.(?:json|ts|mts|js|py)|'
    r'(?:vitest|jest|vite|playwright|babel|eslint)\.config\.[^/]+)$',
    re.I,
)
_NON_RUNNABLE_TEST_RE = re.compile(r'(^|/)(fixtures?|__fixtures__|__mocks__)(/|$)|(^|/)(conftest\.py|__init__\.py)$', re.I)
_RUNNABLE_TEST_BASE_RE = re.compile(
    r'^(?:test_[^/]+\.py|[^/]+_test\.py|'
    r'[^/]+\.(?:test|spec)\.(?:ts|tsx|mts|cts|js|jsx|mjs|cjs)|'
    r'test-[^/]+\.(?:ts|tsx|mts|cts|js|jsx|mjs|cjs|sh)|'
    r'[^/]+-test\.(?:ts|tsx|mts|cts|js|jsx|mjs|cjs|sh))$',
    re.I,
)
_JS_TEST_EXT = ('.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs')
_PY_IDENT_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')


def _strip_dot_slash(relpath):
    s = relpath.replace('\\', '/')
    while s.startswith('./'):
        s = s[2:]
    return s


def _is_fallback_file(relpath):
    """True when changing `relpath` must fail closed to the full test suite."""
    rel = _strip_dot_slash(relpath)
    base = rel.rsplit('/', 1)[-1].lower()
    if base in _FALLBACK_BASENAMES:
        return True
    return _FALLBACK_PATH_RE.search(rel) is not None


def _is_runnable_test(relpath, lang=None):
    if lang in ('text', 'skip'):
        return False
    if _NON_RUNNABLE_TEST_RE.search(relpath):
        return False
    base = relpath.rsplit('/', 1)[-1]
    return _RUNNABLE_TEST_BASE_RE.match(base) is not None


def _infer_repo_and_git_root(ctx, repo=None, cwd=None):
    cwd = os.path.realpath(cwd or os.getcwd())
    if repo:
        if repo not in ctx.roots:
            return None, None, 'unknown repo: %s' % repo
        root = ctx.roots[repo]
        top, common = config.git_place(cwd)
        return repo, (top if common and common == config.git_place(root)[1] else root), None
    r, _ = _rel_for_abs(ctx, cwd)
    if r:
        return r, ctx.roots[r], None
    top, common = config.git_place(cwd)
    if common:
        for name, root in ctx.roots.items():
            if config.git_place(root)[1] == common:
                return name, top, None
    return None, None, None


def _sibling_tests(relpath, repo_tests, same_dir_only=False):
    """Runnable test files in the same dir (or mirrored tests dir) matching `relpath`'s stem."""
    d = posixpath.dirname(relpath)
    stem = _stem(relpath)
    stem_u = stem.replace('-', '_')
    stem_d = stem.replace('_', '-')
    same_dirs = {d, posixpath.join(d, 'tests') if d else 'tests', posixpath.join(d, '__tests__') if d else '__tests__'}
    exact_bases = {
        'test_%s.py' % stem_u,
        '%s_test.py' % stem_u,
    }
    prefixes = (
        '%s.test.' % stem,
        '%s.spec.' % stem,
        'test_%s_' % stem_u,
        'test-%s.' % stem_d,
        'test-%s-' % stem_d,
        '%s-test.' % stem_d,
    )
    allow_repo_wide = (not same_dir_only) and (stem not in _GENERIC) and len(stem) >= 4
    hits = []
    for trel in repo_tests:
        td = posixpath.dirname(trel)
        tb = trel.rsplit('/', 1)[-1]
        matched = tb in exact_bases or any(tb.startswith(p) for p in prefixes)
        if not matched:
            continue
        if td in same_dirs or allow_repo_wide:
            hits.append(trel)
    return hits


def _suggested_test_cmd(repo, repo_root, impacted_tests, fallback_full, repo_all_tests):
    """Build a ready-to-run verification command for impacted tests (or full suite on fallback)."""
    if fallback_full:
        if repo_root:
            pj_path = os.path.join(repo_root, 'package.json')
            if os.path.isfile(pj_path):
                try:
                    with open(pj_path, 'rb') as f:
                        pj = json.loads(f.read().decode('utf-8', 'replace'))
                    tscript = (pj.get('scripts') or {}).get('test') if isinstance(pj, dict) else None
                    if isinstance(tscript, str) and tscript.strip() and 'no test specified' not in tscript.lower():
                        return 'npm test'
                except (OSError, ValueError):
                    pass
        py_n = sum(1 for t in repo_all_tests if t.endswith('.py'))
        js_n = sum(1 for t in repo_all_tests if t.endswith(_JS_TEST_EXT))
        if py_n and py_n >= js_n:
            return 'python3 -B -m unittest discover'
        if js_n:
            return 'node --test'
        return 'python3 -B -m unittest discover'

    # Only include tests belonging to the primary target repo (or all if multi-repo) in the runnable command
    rels = [t['relpath'] for t in impacted_tests if (not repo or t['repo'] == repo)]
    if not rels and impacted_tests:
        rels = [t['relpath'] for t in impacted_tests]
    if not rels:
        return ''
    py_direct, py_discover, js_files, sh_files = [], [], [], []
    for rel in rels:
        if rel.endswith('.py'):
            parts = rel[:-3].split('/')
            if all(_PY_IDENT_RE.match(p) for p in parts):
                py_direct.append(rel)
            else:
                py_discover.append(rel)
        elif rel.endswith(_JS_TEST_EXT):
            js_files.append(rel)
        elif rel.endswith('.sh'):
            sh_files.append(rel)
    cmds = []
    if py_direct:
        cmds.append('python3 -B -m unittest ' + ' '.join(shlex.quote(p) for p in py_direct))
    for p in py_discover:
        d = posixpath.dirname(p) or '.'
        b = p.rsplit('/', 1)[-1]
        cmds.append('python3 -B -m unittest discover -s %s -p %s' % (shlex.quote(d), shlex.quote(b)))
    if js_files:
        cmds.append('node --test ' + ' '.join(shlex.quote(p) for p in js_files))
    for p in sh_files:
        cmds.append('bash ' + shlex.quote(p))
    return ' && '.join(cmds)


def impact_tests(con, repo=None, base='origin/main', files=None, depth=4, ctx=None, cwd=None):
    """Find ONLY the tests impacted by changed paths; fail closed (fallback_full=True) on contracts/configs or unmapped files."""
    t0 = time.perf_counter()
    ctx = ctx or Ctx(con)
    fallback_full = False
    fallback_reasons = []

    resolved_repo, git_root, err = _infer_repo_and_git_root(ctx, repo=repo, cwd=cwd)
    if err:
        return {
            'error': err, 'repo': repo, 'base': base if files is None else None,
            'changed_files': [], 'impacted_tests': [], 'impacted_count': 0,
            'total_repo_tests': 0, 'reduction_ratio': 1.0,
            'fallback_full': True, 'fallback_reasons': [err], 'suggested_cmd': '',
            'ms': round((time.perf_counter() - t0) * 1000, 2),
        }

    raw_items = []   # [(repo_or_None, rel_or_raw, display)]
    if files is not None:
        cwd_real = os.path.realpath(cwd or os.getcwd())
        for f in files:
            s = str(f).strip()
            if not s:
                continue
            if s.startswith(('/', '~')):
                r_hit, rel_hit = _rel_for_abs(ctx, s)
                if r_hit is None and resolved_repo and git_root:
                    ap = os.path.realpath(os.path.expanduser(s))
                    if ap.startswith(git_root.rstrip('/') + '/'):
                        r_hit = resolved_repo
                        rel_hit = os.path.relpath(ap, git_root).replace(os.sep, '/')
                raw_items.append((r_hit, rel_hit if rel_hit is not None else s,
                                  '%s:%s' % (r_hit, rel_hit) if r_hit else s))
            elif ':' in s and s.split(':', 1)[0] in ctx.roots:
                r_hit, rel_hit = s.split(':', 1)
                rel_hit = _strip_dot_slash(rel_hit)
                raw_items.append((r_hit, rel_hit, '%s:%s' % (r_hit, rel_hit)))
            else:
                rel_hit = _strip_dot_slash(s)
                r_hit = resolved_repo
                if r_hit is None:
                    # Try mapping via cwd, else unique indexed relpath
                    cand_abs = os.path.join(cwd_real, rel_hit)
                    r_hit, rel_mapped = _rel_for_abs(ctx, cand_abs)
                    if r_hit is not None:
                        rel_hit = rel_mapped
                    else:
                        rows = con.execute('SELECT repo FROM files WHERE relpath=?', (rel_hit,)).fetchall()
                        if len(rows) == 1:
                            r_hit = rows[0][0]
                raw_items.append((r_hit, rel_hit, '%s:%s' % (r_hit, rel_hit) if r_hit else rel_hit))
    else:
        if not resolved_repo or not git_root:
            msg = 'could not infer target repo from cwd (pass --repo or --files)'
            return {
                'error': msg, 'repo': repo, 'base': base,
                'changed_files': [], 'impacted_tests': [], 'impacted_count': 0,
                'total_repo_tests': 0, 'reduction_ratio': 1.0,
                'fallback_full': True, 'fallback_reasons': [msg], 'suggested_cmd': '',
                'ms': round((time.perf_counter() - t0) * 1000, 2),
            }
        env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
        changed_set = set()
        try:
            dproc = subprocess.run(['git', '-C', git_root, 'diff', '--name-only', base],
                                   capture_output=True, text=True, timeout=15, env=env)
            if dproc.returncode != 0:
                fallback_full = True
                fallback_reasons.append('git diff --name-only %s failed: %s' % (
                    base, (dproc.stderr or dproc.stdout).strip() or 'exit %d' % dproc.returncode))
            else:
                for ln in dproc.stdout.splitlines():
                    ln = ln.strip()
                    if ln:
                        changed_set.add(ln)
            uproc = subprocess.run(['git', '-C', git_root, 'ls-files', '--others', '--exclude-standard'],
                                   capture_output=True, text=True, timeout=15, env=env)
            if uproc.returncode == 0:
                for ln in uproc.stdout.splitlines():
                    ln = ln.strip()
                    if ln:
                        changed_set.add(ln)
        except (OSError, subprocess.SubprocessError) as e:
            fallback_full = True
            fallback_reasons.append('git diff error: %s' % e)
        for rel in sorted(changed_set):
            raw_items.append((resolved_repo, rel, '%s:%s' % (resolved_repo, rel)))

    # Deduplicate changed items while preserving order
    seen_raw, items = set(), []
    for it in raw_items:
        if (it[0], it[1]) not in seen_raw:
            seen_raw.add((it[0], it[1]))
            items.append(it)

    primary_repo = resolved_repo or (items[0][0] if len({x[0] for x in items if x[0]}) == 1 else None)
    target_repos = [primary_repo] if primary_repo else sorted({x[0] for x in items if x[0]})
    repo_runnable_tests = {}
    for rn in target_repos:
        repo_runnable_tests[rn] = [
            r['relpath'] for r in con.execute(
                "SELECT relpath, lang FROM files WHERE repo=? AND is_test=1 AND lang != 'skip' ORDER BY relpath", (rn,)
            ) if _is_runnable_test(r['relpath'], r['lang'])
        ]

    def ensure_repo_tests(rn):
        if rn not in repo_runnable_tests:
            repo_runnable_tests[rn] = [
                r['relpath'] for r in con.execute(
                    "SELECT relpath, lang FROM files WHERE repo=? AND is_test=1 AND lang != 'skip' ORDER BY relpath", (rn,)
                ) if _is_runnable_test(r['relpath'], r['lang'])
            ]
        return repo_runnable_tests[rn]

    # Cache (repo, rel) -> lang for filtering blast test hits
    test_lang_cache = {
        (r['repo'], r['relpath']): r['lang']
        for r in con.execute("SELECT repo, relpath, lang FROM files WHERE is_test=1 AND lang != 'skip'")
    }

    impacted = {}   # (repo, relpath) -> {'reasons': set, 'via': set}

    def add_test(tr, trel, reason, via):
        lang = test_lang_cache.get((tr, trel))
        if not _is_runnable_test(trel, lang):
            return
        slot = impacted.setdefault((tr, trel), {'reasons': set(), 'via': set()})
        slot['reasons'].add(reason)
        slot['via'].add(via)

    for r_hit, rel, disp in items:
        if _is_fallback_file(rel):
            fallback_full = True
            fallback_reasons.append('shared contract/config/manifest changed: %s' % disp)
            continue
        if not r_hit:
            fallback_full = True
            fallback_reasons.append('unmapped file (outside indexed repos): %s' % disp)
            continue
        frow = _file_row(con, r_hit, rel)
        if frow is None or frow['lang'] == 'skip':
            fallback_full = True
            fallback_reasons.append('file not in codegraph index: %s' % disp)
            continue
        if _is_runnable_test(rel, frow['lang']):
            add_test(r_hit, rel, 'changed_test', disp)
        b = blast(con, r_hit, rel, depth=depth, limit=500, ctx=ctx)
        if b.get('error'):
            fallback_full = True
            fallback_reasons.append(b['error'])
            continue
        for t in b.get('tests', ()):
            add_test(t['repo'], t['relpath'], t['why'], disp)
        for st in _sibling_tests(rel, ensure_repo_tests(r_hit), same_dir_only=False):
            add_test(r_hit, st, 'sibling', disp)
        for lv in b.get('levels', ()):
            for imp_node in lv:
                if imp_node['test']:
                    add_test(imp_node['repo'], imp_node['relpath'], 'imports', disp)
                else:
                    for st in _sibling_tests(imp_node['relpath'], ensure_repo_tests(imp_node['repo']), same_dir_only=True):
                        add_test(imp_node['repo'], st, 'sibling', disp)

    impacted_list = [
        {'repo': k[0], 'relpath': k[1], 'reasons': sorted(v['reasons']), 'via': sorted(v['via'])}
        for k, v in sorted(impacted.items())
    ]
    total_repo_tests = sum(len(repo_runnable_tests[rn]) for rn in target_repos)
    impacted_count = len(impacted_list)
    reduction_ratio = 1.0 if fallback_full else round(total_repo_tests / max(1, impacted_count), 2)
    repo_all_tests = repo_runnable_tests.get(primary_repo, []) if primary_repo else [
        t for rn in target_repos for t in repo_runnable_tests[rn]
    ]
    suggested_cmd = _suggested_test_cmd(
        primary_repo, ctx.roots.get(primary_repo) if primary_repo else None,
        impacted_list, fallback_full, repo_all_tests,
    )
    return {
        'repo': primary_repo,
        'base': base if files is None else None,
        'changed_files': [x[2] for x in items],
        'impacted_tests': impacted_list,
        'impacted_count': impacted_count,
        'total_repo_tests': total_repo_tests,
        'reduction_ratio': reduction_ratio,
        'fallback_full': fallback_full,
        'fallback_reasons': fallback_reasons,
        'suggested_cmd': suggested_cmd,
        'ms': round((time.perf_counter() - t0) * 1000, 2),
    }
