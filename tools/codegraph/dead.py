"""Dead-code, orphan-file, and bloat-hotspot analysis over the SQLite codegraph index.

Pure SQLite + fast concurrent ripgrep string/CLI ref scan (no LLM calls, <250ms target).
Inbound refs, imports, and string/CLI refs are ALWAYS checked across ALL indexed repos even when --repo filters output.
"""
import json, os, posixpath, re, shutil, subprocess, time
from . import filters, query

ENTRYPOINT_NAMES = frozenset({'main', 'cli', 'serve', 'handler', 'default', 'index'})
ORPHAN_EXT = ('.ts', '.mts', '.mjs', '.js', '.py')
_TS_EXT_ORDERED = ('.d.ts', '.ts', '.tsx', '.mts', '.cts', '.js', '.jsx', '.mjs', '.cjs')
_EXTRA_TEST_RE = re.compile(r'(^|/)(test\.[a-z]+|test[-_][^/]*|[^/]*[-_.]test\.[^/]+|[^/]*[-_.]spec\.[^/]+)$', re.I)
_TEST_SYM_RE = re.compile(r'^(test_|test[A-Z]|Test[A-Z])')
_CONFIG_NAME_RE = re.compile(
    r'(^|/)(?:\.[^/]+|[^/]+\.config\.[^/]+|setup\.py|conftest\.py|manage\.py|wsgi\.py|asgi\.py|fabfile\.py|'
    r'gulpfile\.[^/]+|gruntfile\.[^/]+|webpackfile\.[^/]+|middleware\.(?:ts|mts|mjs|js)|'
    r'instrumentation\.(?:ts|mts|mjs|js))$', re.I)
_PY_MAIN_RE = re.compile(r'''if\s+__name__\s*==\s*['"]__main__['"]''')
_JS_MAIN_RE = re.compile(r'\bimport\.meta\.main\b|\brequire\.main\s*===\s*module\b')
_EXPORT_DEFAULT_RE = re.compile(r'^export\s+default\b')


def _is_test_path(relpath):
    return filters.is_test(relpath) or _EXTRA_TEST_RE.search(relpath) is not None


def _is_hook_or_script_path(relpath):
    return (relpath.startswith(('bin/', '.agents/hooks/', 'agents/hooks/')) or
            '/bin/' in relpath or '/.agents/hooks/' in relpath or '/agents/hooks/' in relpath)


def _is_agents_path(relpath):
    return (relpath.startswith(('.agents/', 'agents/hooks/')) or
            '/.agents/' in relpath or '/agents/hooks/' in relpath)


def _is_dunder(name):
    return len(name) >= 4 and name.startswith('__') and name.endswith('__')


def _is_index_or_init(relpath):
    base = relpath.rsplit('/', 1)[-1]
    return base.startswith('index.') or base in ('__init__.py', '__main__.py')


def _is_config_file(relpath):
    return _CONFIG_NAME_RE.search(relpath) is not None


def _strip_ts_ext(path):
    for ext in _TS_EXT_ORDERED:
        if path.endswith(ext):
            return path[:-len(ext)]
    return path


def _walk_export_strings(val, out):
    if isinstance(val, str):
        out.append(val)
    elif isinstance(val, dict):
        for v in val.values():
            _walk_export_strings(v, out)
    elif isinstance(val, list):
        for v in val:
            _walk_export_strings(v, out)


def _resolve_ts_targets(repo, norm_path, ts_no_ext, file_set):
    hits = set()
    if (repo, norm_path) in file_set:
        hits.add(norm_path)
    no_ext = _strip_ts_ext(norm_path)
    for rel in ts_no_ext.get((repo, no_ext), ()):
        hits.add(rel)
    if no_ext != norm_path:
        for rel in ts_no_ext.get((repo, norm_path), ()):
            hits.add(rel)
    return hits


def _package_metadata(con, ctx, ts_no_ext, file_set):
    """Read indexed package.json files once -> (entrypoints, bin_files, scripts_blobs, pkg_exports_map)."""
    entrypoints = set()
    bin_files = set()
    scripts_blobs = []
    pkg_exports = {}   # (repo, pkg_dir) -> [(subpath_key, target_str), ...]
    rows = con.execute("SELECT repo, relpath FROM files WHERE lang='text' AND "
                       "(relpath='package.json' OR relpath LIKE '%/package.json')").fetchall()

    def add_ep(repo, pkg_dir, raw, is_bin=False):
        if not isinstance(raw, str) or not raw.strip():
            return
        s = raw.strip()
        if '*' in s:
            # Wildcard export like "./src/*.ts" -> match all indexed files under pkg_dir matching prefix/suffix
            pre, suf = s.split('*', 1)
            p_norm = posixpath.normpath(posixpath.join(pkg_dir, pre)) if pkg_dir else posixpath.normpath(pre)
            if p_norm == '.':
                p_norm = ''
            p_prefix = (p_norm.rstrip('/') + '/') if p_norm else ''
            suf_no_ext = _strip_ts_ext(suf)
            for (r2, rel2) in file_set:
                if r2 == repo and rel2.startswith(p_prefix):
                    if not suf or rel2.endswith(suf) or (suf_no_ext and _strip_ts_ext(rel2).endswith(suf_no_ext)):
                        entrypoints.add((repo, rel2))
            return
        joined = posixpath.normpath(posixpath.join(pkg_dir, s)) if pkg_dir else posixpath.normpath(s)
        cands = [joined]
        for old_pre in ('dist/', 'build/', 'out/'):
            if joined.startswith(old_pre):
                cands.append('src/' + joined[len(old_pre):])
            elif '/' + old_pre in joined:
                cands.append(joined.replace('/' + old_pre, '/src/', 1))
        for c in cands:
            for rel in _resolve_ts_targets(repo, c, ts_no_ext, file_set):
                entrypoints.add((repo, rel))
                if is_bin:
                    bin_files.add((repo, rel))

    for r in rows:
        repo, rel = r['repo'], r['relpath']
        pkg_dir = rel.rsplit('/', 1)[0] if '/' in rel else ''
        ap = ctx.readable(repo, rel)
        try:
            with open(ap, 'rb') as f:
                pj = json.loads(f.read().decode('utf-8', 'replace'))
        except (OSError, ValueError):
            continue
        if not isinstance(pj, dict):
            continue
        for k in ('main', 'module', 'types', 'typings', 'browser'):
            add_ep(repo, pkg_dir, pj.get(k))
        b = pj.get('bin')
        if isinstance(b, str):
            add_ep(repo, pkg_dir, b, is_bin=True)
        elif isinstance(b, dict):
            for v in b.values():
                add_ep(repo, pkg_dir, v, is_bin=True)
        ex = pj.get('exports')
        if ex is not None:
            strs = []
            _walk_export_strings(ex, strs)
            for s in strs:
                add_ep(repo, pkg_dir, s)
            if isinstance(ex, dict):
                pairs = []
                for k, v in ex.items():
                    if isinstance(k, str) and k.startswith('.'):
                        vstrs = []
                        _walk_export_strings(v, vstrs)
                        for vs in vstrs:
                            pairs.append((k, vs))
                if pairs:
                    pkg_exports[(repo, pkg_dir)] = pairs
        sc = pj.get('scripts')
        if isinstance(sc, dict):
            vals = [v for v in sc.values() if isinstance(v, str)]
            if vals:
                scripts_blobs.append((repo, rel, '\n'.join(vals)))
    return entrypoints, bin_files, scripts_blobs, pkg_exports


def _index_file_maps(all_files):
    """Single pass over `all_files` building O(1) lookup tables for import & package resolution."""
    file_set = set()
    file_id_map = {}
    ts_no_ext = {}
    py_no_ext = {}
    py_by_tail = {}
    py_global_by_tail = {}
    by_repo_basename = {}
    for r in all_files:
        repo, rel, lang = r['repo'], r['relpath'], r['lang']
        file_set.add((repo, rel))
        file_id_map[(repo, rel)] = r['id']
        base = rel.rsplit('/', 1)[-1]
        by_repo_basename.setdefault((repo, base), []).append(rel)
        if lang in ('ts', 'js'):
            no_ext = _strip_ts_ext(rel)
            ts_no_ext.setdefault((repo, no_ext), []).append(rel)
            if no_ext == 'index':
                ts_no_ext.setdefault((repo, ''), []).append(rel)
            elif no_ext.endswith('/index'):
                ts_no_ext.setdefault((repo, no_ext[:-6]), []).append(rel)
        elif lang == 'py':
            if rel.endswith('/__init__.py'):
                no_ext = rel[:-12]
                tail = no_ext.rsplit('/', 1)[-1]
            elif rel == '__init__.py':
                no_ext = ''
                tail = '__init__'
            elif rel.endswith('.py'):
                no_ext = rel[:-3]
                tail = no_ext.rsplit('/', 1)[-1]
            elif rel.endswith('.pyi'):
                no_ext = rel[:-4]
                tail = no_ext.rsplit('/', 1)[-1]
            else:
                no_ext = rel
                tail = base
            py_no_ext.setdefault((repo, no_ext), []).append(rel)
            py_by_tail.setdefault((repo, tail), []).append(rel)
            py_global_by_tail.setdefault(tail, []).append((repo, rel))
    return file_set, ts_no_ext, py_no_ext, py_by_tail, py_global_by_tail, by_repo_basename, file_id_map


def _build_imported_files(con, maps, pkgs, pkg_exports):
    """Single-pass inverted import resolution across ALL indexed repos -> imported_set."""
    file_set, ts_no_ext, py_no_ext, py_by_tail, py_global_by_tail, by_repo_basename, file_id_map = maps

    pkg_by_name = {}
    for p in pkgs:
        pkg_by_name.setdefault(p['name'], []).append(p)

    imported = set()
    unresolved_py_named = []   # (src_repo, src_rel, tail, names_set)

    imps = con.execute(
        'SELECT i.repo, i.relpath, i.module, i.tail, i.names, i.kind, f.lang '
        'FROM imports i JOIN files f ON f.id=i.file_id'
    ).fetchall()

    for imp in imps:
        repo, src, mod, tail, names_s, kind, lang = imp
        d = src.rsplit('/', 1)[0] if '/' in src else ''
        if lang == 'py':
            lvl = 0
            while lvl < len(mod) and mod[lvl] == '.':
                lvl += 1
            body = mod[lvl:].replace('.', '/') if lvl < len(mod) else ''
            matched_same = False
            if lvl:
                base = d
                for _ in range(lvl - 1):
                    base = base.rsplit('/', 1)[0] if '/' in base else ''
                p = (base + '/' + body) if (base and body) else (body or base)
                for cand in py_no_ext.get((repo, p), ()):
                    if cand != src:
                        imported.add((repo, cand))
                        matched_same = True
            else:
                cur = d
                while True:
                    p = (cur + '/' + body) if (cur and body) else (body or cur)
                    for cand in py_no_ext.get((repo, p), ()):
                        if cand != src:
                            imported.add((repo, cand))
                            matched_same = True
                    if not cur:
                        break
                    cur = cur.rsplit('/', 1)[0] if '/' in cur else ''
                if body:
                    for cand in py_no_ext.get((repo, 'src/' + body), ()):
                        if cand != src:
                            imported.add((repo, cand))
                            matched_same = True
                if '/' in body:
                    suf1 = '/' + body + '.py'
                    suf2 = '/' + body + '/__init__.py'
                    for cand in py_by_tail.get((repo, tail), ()):
                        if cand != src and (cand.endswith(suf1) or cand.endswith(suf2)):
                            imported.add((repo, cand))
                            matched_same = True
                    if not matched_same:
                        for r2, cand in py_global_by_tail.get(tail, ()):
                            if (r2, cand) != (repo, src) and (cand.endswith(suf1) or cand.endswith(suf2)):
                                imported.add((r2, cand))
                if not matched_same and names_s and tail in py_global_by_tail:
                    unresolved_py_named.append((repo, src, tail, set(names_s.split(','))))
        elif kind == 'source':
            if '$' in mod:
                bn = mod.rsplit('/', 1)[-1]
                for cand in by_repo_basename.get((repo, bn), ()):
                    if cand != src:
                        imported.add((repo, cand))
            else:
                for cand in (posixpath.normpath(posixpath.join(d, mod)), posixpath.normpath(mod)):
                    if (repo, cand) in file_set and cand != src:
                        imported.add((repo, cand))
        elif mod.startswith('.'):
            norm = posixpath.normpath((d + '/' + mod) if d else mod)
            if norm == '.':
                norm = ''
            for cand in _resolve_ts_targets(repo, norm, ts_no_ext, file_set):
                if cand != src:
                    imported.add((repo, cand))
            continue
        elif mod.startswith(('@/', '~/')):
            sub_mod = mod[2:]
            cur = d
            while True:
                for pre in ('src', 'app', ''):
                    p = (cur + '/' + pre + '/' + sub_mod) if (cur and pre) else (
                        (cur + '/' + sub_mod) if cur else ((pre + '/' + sub_mod) if pre else sub_mod))
                    norm = posixpath.normpath(p) if '..' in p else p
                    for cand in _resolve_ts_targets(repo, norm, ts_no_ext, file_set):
                        if cand != src:
                            imported.add((repo, cand))
                if not cur:
                    break
                cur = cur.rsplit('/', 1)[0] if '/' in cur else ''

        # Workspace package imports (cross-repo): @scope/pkg, @scope/pkg/sub, pkg
        if not pkg_by_name or mod.startswith('.'):
            continue
        parts = mod.split('/')
        pname = '/'.join(parts[:2]) if mod.startswith('@') and len(parts) >= 2 else parts[0]
        plist = pkg_by_name.get(pname)
        if not plist:
            continue
        for p in plist:
            prepo, pdir = p['repo'], p['dir']
            sub = mod[len(pname):].lstrip('/')
            if not sub:
                main = posixpath.normpath(p['main'] or 'index') if p['main'] else ''
                roots_pkg = [posixpath.join(pdir, 'index') if pdir else 'index',
                             posixpath.join(pdir, 'src/index') if pdir else 'src/index']
                if main:
                    mj = posixpath.join(pdir, main) if pdir else main
                    roots_pkg.append(mj)
                    if 'dist/' in mj:
                        roots_pkg.append(mj.replace('dist/', 'src/', 1))
                for rp in roots_pkg:
                    for cand in _resolve_ts_targets(prepo, posixpath.normpath(rp), ts_no_ext, file_set):
                        if (prepo, cand) != (repo, src):
                            imported.add((prepo, cand))
                for key, target_str in pkg_exports.get((prepo, pdir), ()):
                    if key == '.' and '*' not in target_str:
                        tj = posixpath.normpath(posixpath.join(pdir, target_str)) if pdir else posixpath.normpath(target_str)
                        for cand in _resolve_ts_targets(prepo, tj, ts_no_ext, file_set):
                            if (prepo, cand) != (repo, src):
                                imported.add((prepo, cand))
            else:
                for pre in ('', 'src'):
                    norm = posixpath.normpath(posixpath.join(pdir, pre, sub))
                    for cand in _resolve_ts_targets(prepo, norm, ts_no_ext, file_set):
                        if (prepo, cand) != (repo, src):
                            imported.add((prepo, cand))
                for key, target_str in pkg_exports.get((prepo, pdir), ()):
                    ksub = key[2:] if key.startswith('./') else key.lstrip('.')
                    if ksub == sub and '*' not in target_str:
                        tj = posixpath.normpath(posixpath.join(pdir, target_str)) if pdir else posixpath.normpath(target_str)
                        for cand in _resolve_ts_targets(prepo, tj, ts_no_ext, file_set):
                            if (prepo, cand) != (repo, src):
                                imported.add((prepo, cand))

    # Cross-repo Python `from mod import sym` resolution (indexed by symbols_file -> O(log N))
    if unresolved_py_named:
        file_syms_cache = {}
        for src_repo, src_rel, tail, want_names in unresolved_py_named:
            for r2, cand in py_global_by_tail.get(tail, ()):
                if (r2, cand) == (src_repo, src_rel) or (r2, cand) in imported:
                    continue
                if (r2, cand) not in file_syms_cache:
                    fid = file_id_map.get((r2, cand))
                    file_syms_cache[(r2, cand)] = {
                        row[0] for row in con.execute('SELECT name FROM symbols WHERE file_id=?', (fid,))
                    } if fid is not None else set()
                if want_names & file_syms_cache[(r2, cand)]:
                    imported.add((r2, cand))

    return imported


_REF_SCAN_TEXT_RE = re.compile(r'(^|/)(?:Makefile|Dockerfile|package\.json)$|\.(?:ya?ml|toml|plist|service|timer|sh|bash|zsh|qml)$', re.I)
_CLI_NEEDLES = '#!\n__main__\nimport.meta.main\nrequire.main\n'


def _batch_cli_markers(ctx, keys):
    """Fast parallel fixed-string scan -> (shebang_set, cli_entrypoint_set) for candidate (repo, relpath) files."""
    if not keys:
        return set(), set()
    ap_to_key = {}
    paths = []
    for k in keys:
        if k[0] not in ctx.roots:
            continue
        ap = ctx.readable(*k)
        ap_to_key[ap] = k
        paths.append(ap)
    if not paths:
        return set(), set()
    shebangs, cli_entries = set(), set()
    rg = shutil.which('rg')
    if rg:
        procs = []
        for i in range(0, len(paths), 2500):
            batch = paths[i:i + 2500]
            try:
                p = subprocess.Popen(
                    [rg, '-F', '-n', '--no-heading', '-H', '--no-messages', '-f', '-', '--'] + batch,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                )
                p.stdin.write(_CLI_NEEDLES)
                p.stdin.close()
                procs.append(p)
            except OSError:
                continue
        for p in procs:
            try:
                out = p.stdout.read()
                p.stdout.close()
                p.wait(timeout=15)
            except (OSError, subprocess.SubprocessError):
                try:
                    p.kill()
                    p.wait(timeout=2)
                except OSError:
                    pass
                continue
            for line in out.splitlines():
                parts = line.split(':', 2)
                if len(parts) < 3:
                    continue
                ap, lno, text = parts
                k = ap_to_key.get(ap)
                if k is None:
                    continue
                if lno == '1' and text.startswith('#!'):
                    shebangs.add(k)
                    cli_entries.add(k)
                elif k not in cli_entries and (_PY_MAIN_RE.search(text) or _JS_MAIN_RE.search(text)):
                    cli_entries.add(k)
        return shebangs, cli_entries
    # Pure-Python fallback when ripgrep is absent
    for ap, k in ap_to_key.items():
        try:
            with open(ap, 'rb') as f:
                data = f.read(512 * 1024)
        except OSError:
            continue
        if data.startswith(b'#!'):
            shebangs.add(k)
            cli_entries.add(k)
            continue
        txt = data.decode('utf-8', 'replace')
        if _PY_MAIN_RE.search(txt) or _JS_MAIN_RE.search(txt):
            cli_entries.add(k)
    return shebangs, cli_entries


def _string_referenced_orphans(con, ctx, candidates, all_files, file_set, scripts_blobs):
    """Return set of (repo, relpath) among `candidates` that have >= 1 string/CLI reference in another indexed file."""
    if not candidates:
        return set()
    referenced = set()
    # Map search token -> list of candidate (repo, relpath)
    tok_to_cands = {}
    cand_tokens = {}
    for r in candidates:
        key = (r['repo'], r['relpath'])
        rel = r['relpath']
        base = rel.rsplit('/', 1)[-1]
        stem = query._stem(rel)
        toks = set()
        if stem in query._GENERIC or len(stem) < 4:
            toks.add('/'.join(rel.split('/')[-2:]) if '/' in rel else base)
        else:
            toks.add(base)
        cand_tokens[key] = toks
        for t in toks:
            tok_to_cands.setdefault(t, []).append(key)

    # 1. Fast SQL check: shell/command refs in `refs` table matching candidate basenames
    bases = sorted({r['relpath'].rsplit('/', 1)[-1] for r in candidates})
    if bases:
        for i in range(0, len(bases), 200):
            chunk = bases[i:i + 200]
            q = 'SELECT repo, relpath, callee FROM refs WHERE callee IN (%s)' % ','.join('?' * len(chunk))
            for row in con.execute(q, chunk):
                hit_file = (row['repo'], row['relpath'])
                for ck in tok_to_cands.get(row['callee'], ()):
                    if ck != hit_file:
                        referenced.add(ck)

    # 2. Fast check against package.json scripts
    for s_repo, s_rel, blob in scripts_blobs:
        for t, cks in tok_to_cands.items():
            if t not in blob:
                continue
            if re.search(r'(?<![A-Za-z0-9_-])' + re.escape(t) + r'(?![A-Za-z0-9_])', blob):
                for ck in cks:
                    if ck != (s_repo, s_rel):
                        referenced.add(ck)

    # 3. Concurrent ripgrep pass over ONLY indexed code/config/workflow files (zero directory walking, walls enforced)
    rem_tokens = sorted({t for k, ts in cand_tokens.items() if k not in referenced for t in ts})
    if not rem_tokens:
        return referenced

    token_res = {t: re.compile(r'(?<![A-Za-z0-9_-])' + re.escape(t) + r'(?![A-Za-z0-9_])') for t in rem_tokens}
    scan_paths = []
    ap_to_key = {}
    for r in all_files:
        lang, rel, r_name = r['lang'], r['relpath'], r['repo']
        if lang not in ('py', 'ts', 'js', 'sh') and not _REF_SCAN_TEXT_RE.search(rel):
            continue
        if r_name not in ctx.roots:
            continue
        ap = ctx.readable(r_name, rel)
        scan_paths.append(ap)
        ap_to_key[ap] = (r_name, rel)

    if not scan_paths:
        return referenced

    rg = shutil.which('rg')
    if rg:
        pat_input = '\n'.join(rem_tokens) + '\n'
        chunk_size = 2500
        procs = []
        # Spawn ALL chunks and close stdin first so every chunk runs genuinely in parallel
        for i in range(0, len(scan_paths), chunk_size):
            batch = scan_paths[i:i + chunk_size]
            cmd = [rg, '-F', '-o', '-n', '--no-heading', '-H', '--no-messages', '-f', '-', '--'] + batch
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True)
                p.stdin.write(pat_input)
                p.stdin.close()
                procs.append(p)
            except OSError:
                continue
        for p in procs:
            try:
                out = p.stdout.read()
                p.stdout.close()
                p.wait(timeout=15)
            except (OSError, subprocess.SubprocessError):
                try:
                    p.kill()
                    p.wait(timeout=2)
                except OSError:
                    pass
                continue
            for line in out.splitlines():
                sep2 = line.rfind(':')
                if sep2 <= 0:
                    continue
                sep1 = line.rfind(':', 0, sep2)
                if sep1 <= 0:
                    continue
                ap, lno_s, tok = line[:sep1], line[sep1 + 1:sep2], line[sep2 + 1:]
                cks = tok_to_cands.get(tok)
                if not cks:
                    continue
                pending = [ck for ck in cks if ck not in referenced]
                if not pending:
                    continue
                hit_file = ap_to_key.get(ap)
                if hit_file is None:
                    continue
                pending = [ck for ck in pending if ck != hit_file]
                if not pending:
                    continue
                try:
                    lno = int(lno_s)
                except ValueError:
                    continue
                ls = ctx.lines(hit_file[0], hit_file[1])
                if 1 <= lno <= len(ls) and token_res[tok].search(ls[lno - 1]):
                    referenced.update(pending)
    else:
        # Pure-Python fallback when ripgrep is absent
        for ap in scan_paths:
            hit_file = ap_to_key[ap]
            try:
                with open(ap, 'rb') as f:
                    text = f.read(512 * 1024).decode('utf-8', 'replace')
            except OSError:
                continue
            for t in rem_tokens:
                if t in text and token_res[t].search(text):
                    for ck in tok_to_cands.get(t, ()):
                        if ck != hit_file:
                            referenced.add(ck)
    return referenced


def dead(con, repo=None, min_lines=15, top=30, ctx=None):
    """Find dead top-level/exported symbols, orphan source files, and bloat hotspots."""
    t0 = time.perf_counter()
    ctx = ctx or query.Ctx(con)
    min_lines = max(1, int(min_lines))
    top = max(1, int(top))

    all_files = con.execute(
        "SELECT id, repo, relpath, lang, size, lines, is_test FROM files WHERE lang != 'skip'"
    ).fetchall()
    pkgs = [dict(r) for r in con.execute('SELECT * FROM packages')]

    maps = _index_file_maps(all_files)
    file_set, ts_no_ext = maps[0], maps[1]
    pkg_entrypoints, pkg_bin_files, scripts_blobs, pkg_exports = _package_metadata(
        con, ctx, ts_no_ext, file_set)
    imported_files = _build_imported_files(con, maps, pkgs, pkg_exports)

    # --- Section A: dead_symbols ---
    rw = ' AND s.repo=?' if repo else ''
    args = [min_lines] + ([repo] if repo else [])
    sym_rows = con.execute(
        "SELECT s.id, s.file_id, s.repo, s.relpath, s.name, s.qname, s.kind, s.start_line, s.end_line, "
        "       s.body_lines, s.exported, s.signature, f.size AS file_size, f.lines AS file_lines "
        "FROM symbols s JOIN files f ON f.id=s.file_id "
        "WHERE s.is_test=0 AND f.is_test=0 AND f.lang != 'skip' "
        "  AND s.kind IN ('function','async_function','class') "
        "  AND (s.qname = s.name OR s.exported = 1) "
        "  AND (s.end_line - s.start_line + 1) >= ?" + rw + " "
        "  AND NOT EXISTS (SELECT 1 FROM import_names n WHERE n.name = s.name) "
        "  AND NOT EXISTS ("
        "      SELECT 1 FROM refs r WHERE r.callee = s.name "
        "        AND NOT (r.file_id = s.file_id AND r.line BETWEEN s.start_line AND s.end_line)"
        "  )",
        args,
    ).fetchall()

    sym_filtered = []
    for r in sym_rows:
        name = r['name']
        rel = r['relpath']
        r_name = r['repo']
        if name.lower() in ENTRYPOINT_NAMES:
            continue
        if _is_dunder(name) or _TEST_SYM_RE.match(name):
            continue
        if _is_test_path(rel) or _is_hook_or_script_path(rel):
            continue
        if (r_name, rel) in pkg_bin_files:
            continue
        # Renamed default export imported by another file: `import Foo from './bar'`
        sig = r['signature'] or ''
        if _EXPORT_DEFAULT_RE.match(sig) and (r_name, rel) in imported_files:
            continue
        sym_filtered.append(r)

    # Pre-filter orphan candidates before scanning so we check CLI markers for BOTH symbols and orphans in ONE pass
    orphan_pre = []
    for r in all_files:
        r_name, rel = r['repo'], r['relpath']
        if repo and r_name != repo:
            continue
        if r['is_test'] or _is_test_path(rel):
            continue
        if not rel.endswith(ORPHAN_EXT) or rel.endswith('.d.ts'):
            continue
        if _is_index_or_init(rel) or _is_hook_or_script_path(rel) or _is_agents_path(rel) or _is_config_file(rel):
            continue
        if (r_name, rel) in imported_files or (r_name, rel) in pkg_entrypoints:
            continue
        orphan_pre.append(r)

    cli_keys = {(r['repo'], r['relpath']) for r in sym_filtered} | {(r['repo'], r['relpath']) for r in orphan_pre}
    shebang_files, cli_marked = _batch_cli_markers(ctx, cli_keys)

    dead_symbols = []
    for r in sym_filtered:
        r_name, rel = r['repo'], r['relpath']
        if (r_name, rel) in shebang_files:
            continue
        sym_lines = r['end_line'] - r['start_line'] + 1
        sym_bytes = int((r['file_size'] or 0) * sym_lines / max(1, r['file_lines'] or 1))
        dead_symbols.append({
            'repo': r_name,
            'relpath': rel,
            'loc': '%s:%s:%d-%d' % (r_name, rel, r['start_line'], r['end_line']),
            'name': r['name'],
            'qname': r['qname'],
            'kind': r['kind'],
            'start': r['start_line'],
            'end': r['end_line'],
            'lines': sym_lines,
            'body_lines': r['body_lines'],
            'bytes': sym_bytes,
            'est_tokens': sym_bytes // 4,
            'exported': bool(r['exported']),
            'signature': r['signature'] or '',
        })
    dead_symbols.sort(key=lambda x: (-x['lines'], -x['est_tokens'], x['repo'], x['relpath'], x['start']))
    # Refine exact byte/token counts for the returned top slice
    raw_cache = {}
    for item in dead_symbols[:top]:
        k = (item['repo'], item['relpath'])
        if k not in raw_cache:
            try:
                with open(ctx.readable(k[0], k[1]), 'rb') as f:
                    raw_cache[k] = f.read().splitlines(keepends=True)
            except OSError:
                raw_cache[k] = None
        raw_lines = raw_cache[k]
        if raw_lines is not None:
            exact_b = sum(len(x) for x in raw_lines[max(0, item['start'] - 1):item['end']])
            item['bytes'] = exact_b
            item['est_tokens'] = exact_b // 4

    # --- Section B: orphan_files ---
    orphan_cands = [r for r in orphan_pre if (r['repo'], r['relpath']) not in cli_marked]
    str_referenced = _string_referenced_orphans(con, ctx, orphan_cands, all_files, file_set, scripts_blobs)
    orphan_files = []
    for r in orphan_cands:
        if (r['repo'], r['relpath']) in str_referenced:
            continue
        orphan_files.append({
            'repo': r['repo'],
            'relpath': r['relpath'],
            'lang': r['lang'],
            'lines': r['lines'],
            'bytes': r['size'],
            'est_tokens': r['size'] // 4,
        })
    orphan_files.sort(key=lambda x: (-x['bytes'], x['repo'], x['relpath']))

    # --- Section C: bloat_hotspots ---
    bloat_rows = con.execute(
        "SELECT repo, relpath, lang, lines, size FROM files "
        "WHERE lang != 'skip' AND is_test = 0" + (' AND repo=?' if repo else '') +
        ' ORDER BY size DESC, repo, relpath LIMIT ?',
        ([repo] if repo else []) + [top * 2],
    ).fetchall()
    bloat_hotspots = []
    for r in bloat_rows:
        if _is_test_path(r['relpath']):
            continue
        bloat_hotspots.append({
            'repo': r['repo'],
            'relpath': r['relpath'],
            'lang': r['lang'],
            'lines': r['lines'],
            'bytes': r['size'],
            'est_tokens': r['size'] // 4,
        })
        if len(bloat_hotspots) >= top:
            break

    total_dead_lines = sum(x['lines'] for x in dead_symbols)
    total_dead_tokens = sum(x['est_tokens'] for x in dead_symbols)
    total_orphan_bytes = sum(x['bytes'] for x in orphan_files)
    query_ms = round((time.perf_counter() - t0) * 1000, 2)

    return {
        'repo': repo,
        'min_lines': min_lines,
        'top': top,
        'dead_symbols': dead_symbols[:top],
        'dead_symbols_total': len(dead_symbols),
        'orphan_files': orphan_files[:top],
        'orphan_files_total': len(orphan_files),
        'bloat_hotspots': bloat_hotspots,
        'summary': {
            'total_dead_lines': total_dead_lines,
            'total_dead_tokens': total_dead_tokens,
            'total_orphan_bytes': total_orphan_bytes,
            'total_orphan_tokens': total_orphan_bytes // 4,
            'dead_symbols_count': len(dead_symbols),
            'orphan_files_count': len(orphan_files),
            'query_ms': query_ms,
        },
        'total_dead_lines': total_dead_lines,
        'total_dead_tokens': total_dead_tokens,
        'total_orphan_bytes': total_orphan_bytes,
        'query_ms': query_ms,
        'ms': query_ms,
    }
