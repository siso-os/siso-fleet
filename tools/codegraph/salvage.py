"""Dead-code salvage & 'unwired gold' distiller over the SQLite codegraph index.

Runs deterministically (0 LLM tokens) over `dead.dead()` candidates to classify every dead symbol and orphan file
BEFORE anything is pruned:
  - unwired-gold:       substantial/tested/recent infra capability built with 0 callers -> evaluate wiring!
  - superseded-salvage: replaced by a live sibling/owner or sitting under legacy/installed/backtest/curated ->
                        distill purpose, exports, env vars & why_it_died into a permanent Salvage Dossier first!
  - pure-cruft:         small/trivial unused code safe to prune without loss.
"""
import datetime, json, os, posixpath, re, subprocess, time
from . import dead, query
from .filters import PRIVATE

SCHEMA = 'siso.salvage-catalog/1'
_ARCHIVE_DIRS = ('legacy/', '_archive/', 'archive/', 'backtest/', 'inspiration/', 'curated/', 'examples/', 'installed/')
_INFRA_RE = re.compile(
    r'\b(?:sqlite|DatabaseSync|createServer|worker_threads|child_process|spawnSync|execFile|cache|Cache|'
    r'daemon|Daemon|pool|Pool|proxy|Proxy|shim|Shim|guard|Guard|verify|Verify|router|Router|catalog|Catalog|'
    r'scheduler|Scheduler|queue|Queue|lease|Lease|tombstone|Tombstone|benchmark|Benchmark|harness)\b'
)
_ENV_RE = re.compile(
    r'''(?:process\.env(?:\.([A-Z][A-Z0-9_]{2,})|\[\s*['"]([A-Z][A-Z0-9_]{2,})['"]\s*\])|'''
    r'''os\.(?:environ(?:\.get)?|getenv)\(\s*['"]([A-Z][A-Z0-9_]{2,})['"])'''
)
_IMPORT_MOD_RE = re.compile(
    r'''(?:^\s*import\s+.*?from\s+['"]([^'"]+)['"]|^\s*import\s+([a-zA-Z0-9_.]+)|^\s*from\s+([a-zA-Z0-9_.]+)\s+import\b)''',
    re.M,
)
_STEM_PREFIX_RE = re.compile(r'^(?:%s)' % '|'.join(map(re.escape, ['components_', *PRIVATE['stem_prefixes']])))
_DOC_PY_RE = re.compile(r'^\s*(?:#![^\n]*\n)?(?:\s*#[^\n]*\n)*\s*(?:"""(.*?)"""|\'\'\'(.*?)\'\'\')', re.S)
_DOC_JS_RE = re.compile(r'^\s*(?:#![^\n]*\n)?\s*(?:/\*\*?(.*?)\*/|((?:\s*//[^\n]*\n)+))', re.S)


def _clean_text(s, limit=220):
    if not s:
        return ''
    lines = []
    for raw in s.splitlines():
        t = re.sub(r'^\s*(?://+|#+|\*+)\s?', '', raw).strip()
        if t:
            lines.append(t)
    joined = re.sub(r'\s+', ' ', ' '.join(lines)).strip()
    return (joined[:limit - 1] + '…') if len(joined) > limit else joined


def _extract_purpose(text, lang):
    if not text:
        return ''
    if lang == 'py':
        m = _DOC_PY_RE.match(text)
        if m:
            return _clean_text(m.group(1) or m.group(2))
        hdr = []
        for ln in text.splitlines()[:12]:
            s = ln.strip()
            if s.startswith('#!'):
                continue
            if s.startswith('#'):
                hdr.append(s)
            elif s:
                break
        return _clean_text('\n'.join(hdr))
    m = _DOC_JS_RE.match(text)
    if m:
        return _clean_text(m.group(1) or m.group(2))
    return ''


def _extract_env_vars(text):
    out = set()
    for a, b, c in _ENV_RE.findall(text or ''):
        v = a or b or c
        if v:
            out.add(v)
    return sorted(out)[:12]


def _extract_key_imports(text):
    mods = set()
    for a, b, c in _IMPORT_MOD_RE.findall(text or ''):
        m = (a or b or c or '').strip()
        if not m or m.startswith('.'):
            continue
        mods.add(m.split('/')[0] if not m.startswith('node:') else m)
    return sorted(mods)[:12]


def _git_history(root, relpath, timeout_s=3.0):
    """Read bounded git history for one file (0 writes, no lazy fetch)."""
    if not root or not os.path.isdir(root):
        return None
    env = dict(os.environ)
    env.update({'GIT_OPTIONAL_LOCKS': '0', 'GIT_TERMINAL_PROMPT': '0', 'GIT_NO_LAZY_FETCH': '1'})
    try:
        proc = subprocess.run(
            ['git', '-C', root, 'log', '-n', '20', '--format=%H\x1f%aI\x1f%s', '--', relpath],
            capture_output=True, text=True, timeout=timeout_s, env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    rows = [ln.split('\x1f', 2) for ln in proc.stdout.splitlines() if '\x1f' in ln]
    if not rows:
        return None
    last_sha, last_date, last_subj = rows[0][0], rows[0][1], rows[0][2] if len(rows[0]) > 2 else ''
    first_date = rows[-1][1]
    age_days = None
    try:
        dt = datetime.datetime.fromisoformat(last_date.replace('Z', '+00:00'))
        age_days = max(0, int((datetime.datetime.now(datetime.timezone.utc) - dt).total_seconds() // 86400))
    except ValueError:
        age_days = None
    return {
        'commit_count': len(rows),
        'last_sha': last_sha[:10],
        'last_date': last_date[:10],
        'first_date': first_date[:10],
        'age_days': age_days,
        'last_subject': _clean_text(last_subj, 120),
    }


def _file_stem(relpath):
    base = posixpath.basename(relpath)
    stem = re.sub(r'\.(?:d\.ts|tsx|ts|mts|cts|jsx|js|mjs|cjs|py)$', '', base)
    stem = _STEM_PREFIX_RE.sub('', stem)
    return stem.lower()


def _find_live_replacements(con, repo, relpath, orphan_set):
    """Find indexed non-orphan files sharing the same normalized stem (potential canonical replacement)."""
    stem = _file_stem(relpath)
    if len(stem) < 4:
        return []
    rows = con.execute(
        "SELECT repo, relpath FROM files WHERE is_test = 0 AND lang IN ('ts','js','py') AND lower(relpath) LIKE ?",
        ('%' + stem + '%',),
    ).fetchall()
    hits = []
    for r in rows:
        if (r['repo'], r['relpath']) == (repo, relpath):
            continue
        if (r['repo'], r['relpath']) in orphan_set:
            continue
        if _file_stem(r['relpath']) == stem:
            hits.append(f"{r['repo']}:{r['relpath']}")
            if len(hits) >= 3:
                break
    return hits


def _has_sibling_test(con, repo, relpath):
    stem = _file_stem(relpath)
    if len(stem) < 3:
        return False
    d = posixpath.dirname(relpath)
    pat = f"{d}/%" if d else "%"
    rows = con.execute(
        "SELECT relpath FROM files WHERE repo=? AND is_test=1 AND relpath LIKE ? LIMIT 40",
        (repo, pat),
    ).fetchall()
    for r in rows:
        if stem in posixpath.basename(r['relpath']).lower():
            return True
    return False


def _in_archive_dir(relpath):
    low = relpath.lower()
    return any(tok in ('/' + low) for tok in ('/' + d for d in _ARCHIVE_DIRS))


def _classify(item, text, git_info, replacements, has_test):
    rel = item['relpath']
    lines = item.get('lines', 0)
    exports = item.get('exports') or []
    infra_hits = sorted(set(_INFRA_RE.findall(text or '')))[:8]
    in_archive = _in_archive_dir(rel)
    subj = (git_info or {}).get('last_subject', '')
    age = (git_info or {}).get('age_days')
    commits = (git_info or {}).get('commit_count', 0)
    subj_low = subj.lower()
    deprecated_msg = any(w in subj_low for w in ('deprecat', 'retire', 'revert', 'obsolete', 'disable'))

    if replacements:
        why = f"superseded-by-live-owner: live sibling {', '.join(replacements[:2])} exists"
        if subj:
            why += f" (last commit: {subj})"
        disp = 'superseded-salvage' if (lines >= 35 or len(exports) >= 2 or infra_hits) else 'pure-cruft'
        return disp, why, infra_hits

    if in_archive or deprecated_msg:
        bucket = next((d.rstrip('/') for d in _ARCHIVE_DIRS if ('/' + d) in ('/' + rel.lower())), 'deprecated')
        why = f"archived-or-reference-drop ({bucket})"
        if subj:
            why += f": {subj}"
        disp = 'superseded-salvage' if (lines >= 50 or len(infra_hits) >= 2) else 'pure-cruft'
        return disp, why, infra_hits

    # Non-archived, non-superseded with zero callers: check if this is built-but-never-wired gold!
    is_gold = (
        (has_test and lines >= 25)
        or (len(infra_hits) >= 2 and lines >= 45)
        or (lines >= 80 and len(exports) >= 2)
        or (age is not None and age <= 30 and lines >= 40)
    )
    if is_gold:
        reasons = []
        if has_test:
            reasons.append('has sibling test')
        if infra_hits:
            reasons.append(f"infra signals ({', '.join(infra_hits[:3])})")
        if age is not None and age <= 30:
            reasons.append(f'recent ({age}d old)')
        if commits == 1:
            reasons.append('single-commit drop')
        why = 'built-never-wired: 0 importers despite ' + (', '.join(reasons) or f'{lines}L / {len(exports)} exports')
        if subj:
            why += f' (last commit: {subj})'
        return 'unwired-gold', why, infra_hits

    why = f"unreferenced-helper: {lines}L, 0 callers"
    if age is not None:
        why += f', untouched {age}d'
    if subj:
        why += f' ({subj})'
    disp = 'superseded-salvage' if lines >= 80 else 'pure-cruft'
    return disp, why, infra_hits


def salvage(con, repo=None, min_lines=15, top=40, include_git=True, max_items=60):
    """Produce a structured Salvage Dossier over dead symbols & orphan files (0 LLM tokens)."""
    t0 = time.perf_counter()
    rep = dead.dead(con, repo=repo, min_lines=min_lines, top=top)
    ctx = query.Ctx(con)
    orphan_set = {(x['repo'], x['relpath']) for x in rep['orphan_files']}

    # Build deduplicated file + dead-symbol worklist (prioritize orphan files, then top files with dead symbols)
    by_file = {}
    for o in rep['orphan_files']:
        k = (o['repo'], o['relpath'])
        by_file[k] = {
            'kind': 'orphan_file',
            'repo': o['repo'],
            'relpath': o['relpath'],
            'lang': o['lang'],
            'lines': o['lines'],
            'bytes': o['bytes'],
            'est_tokens': o['est_tokens'],
            'dead_symbols': [],
        }
    for s in rep['dead_symbols']:
        k = (s['repo'], s['relpath'])
        entry = by_file.get(k)
        if entry is None:
            entry = {
                'kind': 'dead_symbol_host',
                'repo': s['repo'],
                'relpath': s['relpath'],
                'lang': s.get('lang') or '',
                'lines': s['lines'],
                'bytes': s['bytes'],
                'est_tokens': s['est_tokens'],
                'dead_symbols': [],
            }
            by_file[k] = entry
        entry['dead_symbols'].append({
            'name': s['name'],
            'kind': s['kind'],
            'start': s['start'],
            'end': s['end'],
            'lines': s['lines'],
            'est_tokens': s['est_tokens'],
        })

    ordered = sorted(
        by_file.values(),
        key=lambda x: (0 if x['kind'] == 'orphan_file' else 1, -x['est_tokens'], x['repo'], x['relpath']),
    )[:max_items]

    items = []
    counts = {'unwired-gold': 0, 'superseded-salvage': 0, 'pure-cruft': 0}
    for cand in ordered:
        rname, rel = cand['repo'], cand['relpath']
        abspath = ctx.readable(rname, rel)
        text = ''
        try:
            with open(abspath, 'r', encoding='utf-8', errors='replace') as f:
                text = f.read(65536)
        except OSError:
            text = ''
        sym_rows = con.execute(
            "SELECT name, kind, start_line, end_line FROM symbols WHERE repo=? AND relpath=? "
            "ORDER BY (end_line - start_line) DESC LIMIT 10",
            (rname, rel),
        ).fetchall()
        exports = [f"{sr['kind']} {sr['name']} ({sr['end_line'] - sr['start_line'] + 1}L)" for sr in sym_rows]
        cand['exports'] = exports
        purpose = _extract_purpose(text, cand['lang'])
        env_vars = _extract_env_vars(text)
        key_imports = _extract_key_imports(text)
        replacements = _find_live_replacements(con, rname, rel, orphan_set)
        has_test = _has_sibling_test(con, rname, rel)
        git_info = _git_history(ctx.roots.get(rname), rel) if include_git else None
        disp, why, infra_hits = _classify(cand, text, git_info, replacements, has_test)
        counts[disp] += 1
        items.append({
            'id': f"salvage:{rname}:{rel}",
            'disposition': disp,
            'kind': cand['kind'],
            'repo': rname,
            'relpath': rel,
            'lang': cand['lang'],
            'lines': cand['lines'],
            'bytes': cand['bytes'],
            'est_tokens': cand['est_tokens'],
            'purpose': purpose or (git_info['last_subject'] if git_info else ''),
            'why_it_died': why,
            'exports': exports[:6],
            'dead_symbols': cand['dead_symbols'][:5],
            'env_vars': env_vars,
            'key_imports': key_imports,
            'infra_signals': infra_hits,
            'live_replacements': replacements,
            'has_sibling_test': has_test,
            'git': git_info,
        })

    disp_order = {'unwired-gold': 0, 'superseded-salvage': 1, 'pure-cruft': 2}
    items.sort(key=lambda x: (disp_order[x['disposition']], -x['est_tokens'], x['repo'], x['relpath']))
    query_ms = round((time.perf_counter() - t0) * 1000, 2)
    return {
        'schema': SCHEMA,
        'generated_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'repo': repo,
        'counts': counts,
        'total_items': len(items),
        'total_est_tokens': sum(x['est_tokens'] for x in items),
        'unwired_gold': [x for x in items if x['disposition'] == 'unwired-gold'],
        'superseded_salvage': [x for x in items if x['disposition'] == 'superseded-salvage'],
        'pure_cruft': [x for x in items if x['disposition'] == 'pure-cruft'],
        'items': items,
        'dead_summary': rep['summary'],
        'query_ms': query_ms,
    }


def fmt_salvage(r):
    c = r['counts']
    out = [
        f"salvage ({r['total_items']} items, ~{r['total_est_tokens']} tok, {r['query_ms']} ms): "
        f"unwired-gold={c['unwired-gold']}  superseded-salvage={c['superseded-salvage']}  pure-cruft={c['pure-cruft']}"
    ]
    for title, key in (
        ('UNWIRED GOLD (built & never wired — evaluate wiring before deleting)', 'unwired_gold'),
        ('SUPERSEDED SALVAGE (distill ideas & why-it-died before pruning)', 'superseded_salvage'),
        ('PURE CRUFT (safe prune candidates)', 'pure_cruft'),
    ):
        rows = r.get(key) or []
        if not rows:
            continue
        out.append(f"\n## {title} ({len(rows)})")
        for x in rows[:15]:
            out.append(f"  {x['lines']:4d}L ~{x['est_tokens']:5d} tok  {x['repo']}:{x['relpath']}")
            if x['purpose']:
                out.append(f"       idea: {x['purpose']}")
            out.append(f"       why:  {x['why_it_died']}")
            if x['exports']:
                out.append(f"       api:  {', '.join(x['exports'][:4])}")
    return '\n'.join(out)


def fmt_salvage_markdown(r):
    c = r['counts']
    lines = [
        '# SISO Dead-Code Salvage & Unwired-Gold Dossier',
        '',
        f"- Generated: `{r['generated_at']}` ({r['query_ms']} ms, 0 LLM tokens)",
        f"- Counts: **{c['unwired-gold']} unwired-gold**, **{c['superseded-salvage']} superseded-salvage**, **{c['pure-cruft']} pure-cruft** (~{r['total_est_tokens']:,} est. tokens)",
        '',
    ]
    for heading, key in (
        ('## 1. Unwired Gold (Built, Zero Callers — Wire or Extract)', 'unwired_gold'),
        ('## 2. Superseded Salvage (Distill Ideas & Why It Died Before Pruning)', 'superseded_salvage'),
        ('## 3. Pure Cruft (Safe Prune Candidates)', 'pure_cruft'),
    ):
        rows = r.get(key) or []
        lines.append(f'{heading} ({len(rows)})')
        lines.append('')
        if not rows:
            lines.append('_None._')
            lines.append('')
            continue
        for x in rows:
            lines.append(f"### `{x['repo']}:{x['relpath']}` ({x['lines']}L, ~{x['est_tokens']:,} tok)")
            if x['purpose']:
                lines.append(f"- **Distilled idea:** {x['purpose']}")
            lines.append(f"- **Why it died:** {x['why_it_died']}")
            if x['exports']:
                lines.append(f"- **Key symbols:** {', '.join('`' + e + '`' for e in x['exports'][:5])}")
            if x['env_vars']:
                lines.append(f"- **Env vars:** {', '.join('`' + e + '`' for e in x['env_vars'][:6])}")
            if x['live_replacements']:
                lines.append(f"- **Live replacement(s):** {', '.join('`' + p + '`' for p in x['live_replacements'])}")
            lines.append('')
    return '\n'.join(lines)


def write_catalog(r, catalog_path=None, md_path=None):
    written = {}
    if catalog_path:
        os.makedirs(os.path.dirname(os.path.abspath(catalog_path)), exist_ok=True)
        tmp = f"{catalog_path}.tmp.{os.getpid()}"
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(r, f, indent=2, default=str)
            f.write('\n')
        os.chmod(tmp, 0o600)
        os.replace(tmp, catalog_path)
        written['catalog'] = catalog_path
    if md_path:
        os.makedirs(os.path.dirname(os.path.abspath(md_path)), exist_ok=True)
        tmp = f"{md_path}.tmp.{os.getpid()}"
        with open(tmp, 'w', encoding='utf-8') as f:
            f.write(fmt_salvage_markdown(r))
        os.chmod(tmp, 0o600)
        os.replace(tmp, md_path)
        written['markdown'] = md_path
    return written
