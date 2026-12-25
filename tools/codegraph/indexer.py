"""Incremental indexer.

Per file it keeps (repo, relpath, mtime_ns, size, sha256). A re-index lists files (git ls-files, all repos at once),
stats them, and only reads files whose mtime/size moved; only re-parses files whose sha256 moved. Files that must not
be indexed by content (binary, oversize, credential-shaped) are remembered as lang='skip' so they are not re-read.
"""
import hashlib, json, os, shutil, stat, subprocess, sys, time
from . import absent, config, db as dbm, filters, pyparse, tsparse, shparse

PARSERS = {'py': pyparse.parse, 'ts': tsparse.parse, 'js': tsparse.parse, 'sh': shparse.parse}
PARALLEL_MIN = 150
WRITE_SLICE = 2.0   # s: how long one save may hold the write lock
VACUUM_AFTER = 2000   # files rewritten in one run before the DB is compacted
MIN_FREE = 2 << 30   # bytes: with less room left on its disk the index stays as it is, and searches answer from that
PARSER_VERSION = '3'   # bump when parser output changes: the next index re-parses every file


# Copies a script writes (`linguist-generated` in the repo's .gitattributes): an agent must find the original instead
NOT_GENERATED = [':(exclude,attr:linguist-generated)', ':(exclude,attr:linguist-generated=true)']
UNTRACKED_EVERY = 60   # s: how often the (slower) untracked-file scan runs in 'auto' mode


def _git_list(repo, untracked=True):
    root, inc = repo['root'], repo.get('include') or []
    flags = ['-co', '--exclude-standard'] if untracked else ['-c']
    try:   # the filter reads attributes for every file, so only a repo that uses it pays for it
        with open(os.path.join(root, '.gitattributes'), encoding='utf-8', errors='replace') as f:
            skip = NOT_GENERATED if 'linguist-generated' in f.read() else []
    except OSError:
        skip = []
    cmd = ['git', '-C', root, 'ls-files'] + flags + ['-z', '--'] + (inc or ['.']) + skip
    env = {**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)


def _walk_list(repo):
    root, inc = repo['root'], repo.get('include') or ['']
    out = []
    for sub in inc:
        base = os.path.join(root, sub) if sub else root
        for d, dirs, files in os.walk(base):
            dirs[:] = [x for x in dirs if not filters.skip_dir(x)]
            rd = os.path.relpath(d, root)
            for f in files:
                out.append(f if rd == '.' else rd.replace(os.sep, '/') + '/' + f)
    return out


def list_files(repos, quick=()):
    """{repo_name: [relpath]} with all git listings run concurrently. Repos named in `quick` list tracked files only
    (the caller adds back the untracked files it already knows)."""
    procs = {}
    for r in repos:
        if os.path.exists(os.path.join(r['root'], '.git')):
            try:
                procs[r['name']] = _git_list(r, untracked=r['name'] not in quick)
            except OSError:
                pass
    out = {}
    for r in repos:
        p = procs.get(r['name'])
        if p is not None:
            data, _ = p.communicate()
            if p.returncode == 0:
                out[r['name']] = [x for x in data.decode('utf-8', 'surrogateescape').split('\0') if x]
                continue
        out[r['name']] = _walk_list(r) if os.path.isdir(r['root']) else []
    return out


def analyse(relpath, data):
    """Pure function (runs in worker processes): bytes -> record dict."""
    rec = {'relpath': relpath, 'sha256': hashlib.sha256(data).hexdigest(), 'size': len(data)}
    lang = filters.lang_for(relpath, data[:200])
    if lang is None:
        rec.update(lang='skip', why='nolang'); return rec
    if len(data) > filters.max_bytes(lang):
        rec.update(lang='skip', why='size'); return rec
    if filters.is_binary(data):
        rec.update(lang='skip', why='binary'); return rec
    if filters.has_secret(data):
        rec.update(lang='skip', why='secret'); return rec
    text = data.decode('utf-8', 'replace')
    rec['lang'] = lang
    rec['lines'] = text.count('\n') + (0 if text.endswith('\n') or not text else 1)
    if lang == 'text':
        if relpath.rsplit('/', 1)[-1] == 'package.json':
            try:
                pj = json.loads(text)
                if isinstance(pj, dict) and isinstance(pj.get('name'), str):
                    main = pj.get('main') or pj.get('module') or pj.get('types') or ''
                    rec['package'] = {'name': pj['name'], 'main': main if isinstance(main, str) else ''}
            except ValueError:
                pass
        return rec
    from .normalize import file_fingerprint
    rec['fp_hash'], rec['fp_lines'] = file_fingerprint(text)
    try:
        res = PARSERS[lang](text)
    except (RecursionError, MemoryError, ValueError, IndexError) as e:
        res = {'symbols': [], 'imports': [], 'refs': [], 'error': type(e).__name__}
    rec.update(res)
    return rec


def _read_analyse(args):
    abspath, relpath = args
    try:
        with open(abspath, 'rb') as f:
            data = f.read(filters.MAX_CODE_BYTES + 1)
    except OSError:
        return {'relpath': relpath, 'gone': True}
    return analyse(relpath, data)


def _delete_file_rows(con, fid):
    con.execute('DELETE FROM symbols_fts WHERE rowid IN (SELECT id FROM symbols WHERE file_id=?)', (fid,))
    for t in ('symbols', 'imports', 'import_names', 'refs'):
        con.execute('DELETE FROM %s WHERE file_id=?' % t, (fid,))


def _write(con, repo, rec, st, existing_id, now):
    rel = rec['relpath']
    is_test = 1 if filters.is_test(rel) else 0
    if existing_id is not None:
        _delete_file_rows(con, existing_id)
        con.execute('UPDATE files SET lang=?, mtime_ns=?, size=?, sha256=?, lines=?, is_test=?, fp_hash=?, fp_lines=?, '
                    'parse_error=?, indexed_at=? WHERE id=?',
                    (rec['lang'], st.st_mtime_ns, st.st_size, rec['sha256'], rec.get('lines', 0), is_test,
                     rec.get('fp_hash'), rec.get('fp_lines', 0), rec.get('why') or rec.get('error'), now, existing_id))
        fid = existing_id
    else:
        fid = con.execute('INSERT INTO files(repo, relpath, lang, mtime_ns, size, sha256, lines, is_test, fp_hash, '
                          'fp_lines, parse_error, indexed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                          (repo, rel, rec['lang'], st.st_mtime_ns, st.st_size, rec['sha256'], rec.get('lines', 0),
                           is_test, rec.get('fp_hash'), rec.get('fp_lines', 0), rec.get('why') or rec.get('error'),
                           now)).lastrowid
    base = rel.rsplit('/', 1)[-1]
    if base == 'package.json':
        d = rel.rsplit('/', 1)[0] if '/' in rel else ''
        con.execute('DELETE FROM packages WHERE repo=? AND dir=?', (repo, d))
        if rec.get('package'):
            con.execute('INSERT OR REPLACE INTO packages(repo, name, dir, main) VALUES(?,?,?,?)',
                        (repo, rec['package']['name'], d, rec['package']['main']))
    n_sym = n_edge = 0
    for s in rec.get('symbols', ()):
        sid = con.execute('INSERT INTO symbols(file_id, repo, relpath, name, qname, kind, start_line, end_line, '
                          'signature, doc, norm_hash, struct_hash, body_lines, exported, is_test) '
                          'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                          (fid, repo, rel, s['name'], s['qname'], s['kind'], s['start'], s['end'], s['signature'],
                           s['doc'], s['norm_hash'], s['struct_hash'], s['body_lines'], s['exported'],
                           is_test)).lastrowid
        con.execute('INSERT INTO symbols_fts(rowid, name, words, qname, repo, relpath, signature, doc) '
                    'VALUES(?,?,?,?,?,?,?,?)',
                    (sid, s['name'], dbm.words(s['qname']), s['qname'], repo, rel, s['signature'], s['doc']))
        n_sym += 1
    for imp in rec.get('imports', ()):
        iid = con.execute('INSERT INTO imports(file_id, repo, relpath, module, tail, names, line, kind) '
                          'VALUES(?,?,?,?,?,?,?,?)',
                          (fid, repo, rel, imp['module'], imp['tail'], ','.join(imp['names']), imp['line'],
                           imp['kind'])).lastrowid
        for n in imp['names']:
            con.execute('INSERT INTO import_names(import_id, file_id, name) VALUES(?,?,?)', (iid, fid, n))
        n_edge += 1
    refs = rec.get('refs', ())
    if refs:
        con.executemany('INSERT INTO refs(file_id, repo, relpath, caller, callee, full, line, kind) '
                        'VALUES(?,?,?,?,?,?,?,?)',
                        [(fid, repo, rel, r['caller'], r['callee'], r['full'], r['line'], r['kind']) for r in refs])
        n_edge += len(refs)
    return n_sym, n_edge


def _pool_iter(jobs, workers):
    """Yield analyse results in job order while workers keep parsing (writes overlap parsing)."""
    import multiprocessing as mp
    from concurrent.futures import ProcessPoolExecutor
    try:
        ctx = mp.get_context('fork')
    except ValueError:
        ctx = None
    n = workers or min(10, os.cpu_count() or 2)
    with ProcessPoolExecutor(max_workers=n, mp_context=ctx) as ex:
        yield from ex.map(_read_analyse, jobs, chunksize=max(4, min(64, len(jobs) // (n * 6) or 1)))


def index(con, repos, workers=None, log=None, untracked='auto'):
    """Bring the index up to date for `repos`. Returns a stats dict.
    It saves every WRITE_SLICE seconds: a run that is stopped keeps what it read, and no other writer waits for all of it.
    workers: 1 = serial; default = a process pool when many files changed (full builds).
    untracked: 'always' scans for new untracked files on every run; 'auto' does that at most every UNTRACKED_EVERY
    seconds per repo (tracked edits are always seen at once; a brand-new untracked file within a minute)."""
    t0 = time.perf_counter()
    stats = {'repos': [], 'scanned': 0, 'updated': 0, 'touched': 0, 'deleted': 0, 'skipped': 0,
             'symbols_written': 0, 'edges_written': 0}
    db_file = con.execute('PRAGMA database_list').fetchone()[2]
    if db_file and shutil.disk_usage(os.path.dirname(db_file)).free < MIN_FREE:
        sys.stderr.write('siso-codegraph: not updated, the disk is nearly full\n')
        return {**stats, 'pruned': [], 'disk_full': True, 'elapsed_ms': 0}
    wall = time.time()
    quick = set()
    if untracked == 'auto':
        for r in repos:
            last = dbm.get_meta(con, 'untracked_at:' + r['name'])
            same_root = con.execute('SELECT 1 FROM repos WHERE name=? AND root=?', (r['name'], r['root'])).fetchone()
            if last and same_root and wall - float(last) < UNTRACKED_EVERY:
                quick.add(r['name'])
    stats['pruned'] = stale_repos(con, repos)
    for name in stats['pruned']:
        stats['deleted'] += _drop_repo(con, name)
    listing = list_files(repos, quick)
    stats['list_ms'] = int((time.perf_counter() - t0) * 1000)
    now = time.time()
    plans, jobs = [], []
    force = dbm.get_meta(con, 'parser_version') != PARSER_VERSION
    for repo in repos:
        name, root = repo['name'], repo['root']
        existing = {r[0]: (r[1], r[2], r[3], r[4]) for r in
                    con.execute('SELECT relpath, id, mtime_ns, size, sha256 FROM files WHERE repo=?', (name,))}
        seen = set()
        todo = []
        names = listing.get(name, [])
        kept = absent.sync(con, name, root, names)
        if name in quick:   # tracked listing + the untracked files we already know about
            tracked = set(names)
            names = names + [r for r in existing if r not in tracked]
        for rel in names:
            if not filters.path_allowed(rel) or not filters.maybe_lang(rel):
                continue
            ap = kept.get(rel) or os.path.join(root, rel)
            try:
                st = os.lstat(ap)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            seen.add(rel)
            stats['scanned'] += 1
            ex = existing.get(rel)
            if ex and not force and ex[1] == st.st_mtime_ns and ex[2] == st.st_size:
                continue
            todo.append((rel, st, ex))
            jobs.append((ap, rel))
        plans.append((repo, existing, todo, [rel for rel in existing if rel not in seen]))
    stats['scan_ms'] = int((time.perf_counter() - t0) * 1000)
    if len(jobs) >= PARALLEL_MIN and workers != 1:
        results = _pool_iter(jobs, workers)
    else:
        results = map(_read_analyse, jobs)
    con.execute('BEGIN IMMEDIATE')
    began = time.perf_counter()

    def save_slice():
        nonlocal began
        if time.perf_counter() - began > WRITE_SLICE:
            con.execute('COMMIT')
            con.execute('BEGIN IMMEDIATE')
            began = time.perf_counter()
    try:
        for repo, existing, todo, gone in plans:
            name = repo['name']
            con.execute('INSERT INTO repos(name, root, include) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET '
                        'root=excluded.root, include=excluded.include',
                        (name, repo['root'], '+'.join(repo.get('include') or [])))
            for rel, st, ex in todo:
                rec = next(results)
                save_slice()
                if rec.get('gone'):
                    continue
                if ex and not force and ex[3] == rec['sha256']:
                    con.execute('UPDATE files SET mtime_ns=?, size=? WHERE id=?', (st.st_mtime_ns, st.st_size, ex[0]))
                    stats['touched'] += 1
                    continue
                ns, ne = _write(con, name, rec, st, ex[0] if ex else None, now)
                stats['skipped' if rec['lang'] == 'skip' else 'updated'] += 1
                stats['symbols_written'] += ns
                stats['edges_written'] += ne
            for rel in gone:
                save_slice()
                fid = existing[rel][0]
                _delete_file_rows(con, fid)
                con.execute('DELETE FROM files WHERE id=?', (fid,))
                if rel.rsplit('/', 1)[-1] == 'package.json':
                    con.execute('DELETE FROM packages WHERE repo=? AND dir=?',
                                (name, rel.rsplit('/', 1)[0] if '/' in rel else ''))
                stats['deleted'] += 1
            nfiles = con.execute("SELECT count(*) FROM files WHERE repo=? AND lang!='skip'", (name,)).fetchone()[0]
            if name not in quick:
                dbm.set_meta(con, 'untracked_at:' + name, wall)
            con.execute('UPDATE repos SET indexed_at=?, files=? WHERE name=?', (now, nfiles, name))
            stats['repos'].append({'name': name, 'root': repo['root'], 'files': nfiles, 'changed': len(todo),
                                   'deleted': len(gone)})
            if log:
                log('%s: %d files, %d changed, %d deleted' % (name, nfiles, len(todo), len(gone)))
        elapsed = int((time.perf_counter() - t0) * 1000)
        dbm.set_meta(con, 'last_index_at', time.time())
        dbm.set_meta(con, 'parser_version', PARSER_VERSION)
        dbm.set_meta(con, 'last_index_ms', elapsed)
        con.execute('COMMIT')
    except BaseException:
        if con.in_transaction:
            con.execute('ROLLBACK')
        raise
    finally:
        close = getattr(results, 'close', None)
        if close:
            close()
    if (stats['updated'] + stats['deleted'] >= VACUUM_AFTER and not config.on_slow_volume(db_file)
            and (not db_file or shutil.disk_usage(os.path.dirname(db_file)).free > 4 * os.path.getsize(db_file))):
        # (VACUUM writes the whole DB again, twice in WAL mode: on a nearly full disk the bigger file is the lesser harm)
        # big rebuilds interleave every table's pages; VACUUM lays each table out contiguously so cold reads on a
        # spinning/USB disk become a few sequential reads instead of thousands of seeks
        tv = time.perf_counter()
        con.execute('PRAGMA optimize')
        con.execute('VACUUM')
        if con.execute('PRAGMA journal_mode').fetchone()[0] == 'wal':
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        stats['vacuum_ms'] = int((time.perf_counter() - tv) * 1000)
    stats['elapsed_ms'] = int((time.perf_counter() - t0) * 1000)
    return stats


def stale_repos(con, repos):
    """Indexed repos nobody should find any more: retired on the estate map, gone from this disk, or in `repos` under
    another name. Before 23 Dec 2026 a retired repo left the list but stayed in the index: 12 of 100 results were dead."""
    now, retired = {r['name']: os.path.realpath(r['root']) for r in repos}, config.retired_names()
    return [name for name, root in con.execute('SELECT name, root FROM repos ORDER BY name').fetchall()
            if name not in now and (name in retired or not os.path.isdir(root) or os.path.realpath(root) in now.values())]


def _drop_repo(con, name):
    """-> how many files left the index. Saves every WRITE_SLICE seconds, so no other writer waits for all of it."""
    ids = [r[0] for r in con.execute('SELECT id FROM files WHERE repo=?', (name,))]
    con.execute('BEGIN IMMEDIATE')
    began = time.perf_counter()
    for fid in ids:
        _delete_file_rows(con, fid)
        con.execute('DELETE FROM files WHERE id=?', (fid,))
        if time.perf_counter() - began > WRITE_SLICE:
            con.execute('COMMIT')
            con.execute('BEGIN IMMEDIATE')
            began = time.perf_counter()
    con.execute('DELETE FROM packages WHERE repo=?', (name,))
    con.execute('DELETE FROM repos WHERE name=?', (name,))
    con.execute('COMMIT')
    absent.drop(con, name)
    return len(ids)


def prune_repos(con, keep):
    """Drop repos not in `keep` (names) from the index."""
    gone = [r[0] for r in con.execute('SELECT name FROM repos') if r[0] not in keep]
    for name in gone:
        _drop_repo(con, name)
    return gone
