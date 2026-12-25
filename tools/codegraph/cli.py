"""siso-codegraph CLI. Compact human output by default (few tokens); --json for machines."""
import argparse, json, os, sys, time
from . import config, db as dbm, dead, indexer, query, salvage

# Answer from the index as it is; the update runs behind them. The rest (dead code, duplicates, which tests to run) wait.
LOOKUPS = {'find', 'callers', 'slice', 'slice-batch', 'blast'}
REGISTRY_TTL = 900   # s: how long a resolved repo registry is reused (resolving runs git in each worktree)


def repos_for(con, spec=None, refresh=False):
    """Resolve the repo list, cached in the DB. spec=None reuses explicit custom `name=/path` bindings from
    `registry_spec`, but ignores name-only subsets so a one-off `index --repos siso-os` never locks out the estate."""
    if spec is None:
        saved = dbm.get_meta(con, 'registry_spec') or None
        spec = saved if (saved and '=' in saved) else None
    key = 'registry:' + (spec or '')
    if not refresh:
        raw = dbm.get_meta(con, key)
        if raw:
            try:
                at, repos = json.loads(raw)
                if time.time() - at < REGISTRY_TTL and all(os.path.isdir(r['root']) for r in repos):
                    return repos
            except (ValueError, KeyError, TypeError):
                pass
    repos = config.resolve_repos(spec)
    dbm.set_meta(con, key, json.dumps([time.time(), repos]))
    return repos


# --- formatting (shared with mcp.py) ------------------------------------------------------------------------------
def fmt_bytes(n):
    for u in ('B', 'KB', 'MB', 'GB'):
        if n < 1024 or u == 'GB':
            return ('%d %s' % (n, u)) if u == 'B' else ('%.1f %s' % (n, u))
        n /= 1024.0


def fmt_index(s):
    extra = ''.join(', %s %d ms' % (k[:-3], s[k]) for k in ('load_ms', 'vacuum_ms', 'flush_ms') if k in s)
    out = ['indexed %d files in %d ms (list %d ms%s): %d parsed, %d touched, %d deleted, %d skipped; '
           '+%d symbols, +%d edges' % (s['scanned'], s['elapsed_ms'], s.get('list_ms', 0), extra, s['updated'],
                                       s['touched'], s['deleted'], s['skipped'], s['symbols_written'],
                                       s['edges_written'])]
    for r in s['repos']:
        out.append('  %-18s %6d files  %5d changed  %4d deleted  %s' % (r['name'], r['files'], r['changed'],
                                                                         r['deleted'], r['root']))
    return '\n'.join(out)


def fmt_status(s):
    out = ['db %s (%s)' % (s['db'], fmt_bytes(s['db_bytes'])),
           'files %d  symbols %d  edges %d (refs %d, imports %d)  packages %d  last index %s ago (%d ms)' % (
               s['files'], s['symbols'], s['edges'], s['refs'], s['imports'], s['packages'],
               ('%ds' % s['last_index_age_s']) if s['last_index_age_s'] is not None else 'never', s['last_index_ms']),
           'langs ' + ' '.join('%s=%d' % kv for kv in sorted(s['langs'].items()))]
    for r in s['repos']:
        out.append('  %-18s %6d files  %s%s  (%s ago)' % (r['name'], r['files'] or 0, r['root'],
                                                         (' [' + r['include'] + ']') if r['include'] else '',
                                                         ('%ds' % r['age_s']) if r['age_s'] is not None else 'never'))
    return '\n'.join(out)


def fmt_coverage(c):
    out = ['coverage: %d/%d repos, %d/%d code files indexed (%.2f%% covered, %.2f%% unindexed, %.1f ms)' % (
        c['indexed_repos'], c['discoverable_repos'], c['indexed_code_files'], c['discoverable_code_files'],
        c['code_coverage_pct'], c['unindexed_code_pct'], c['ms'])]
    if c['missing_repos']:
        out.append('missing repos: ' + ', '.join(c['missing_repos']))
    for r in c['repos']:
        out.append('  %-22s %6d/%-6d code  %6d syms  %5.1f%%  %s' % (
            r['name'], r['indexed_code'], r['discoverable_code'], r['symbols'], r['code_coverage_pct'], r['root']))
    return '\n'.join(out)


def fmt_find(r):
    out = ['%d results for %r (%.1f ms)' % (r['count'], r['query'], r['ms'])]
    for x in r['results']:
        out.append('%s %s %s%s' % (x['loc'], x['kind'], x['qname'],
                                   ('  | ' + x['signature']) if x['signature'] and x['signature'] != x['qname'] else ''))
        if x.get('copies'):
            more = len(x['copies']) - 3
            out.append('    same code: ' + ', '.join(x['copies'][:3]) + (' and %d more' % more if more > 0 else ''))
    return '\n'.join(out)


def fmt_callers(r):
    out = ['%d refs to %s across %s (%.1f ms)%s%s' % (
        r['total'], r['symbol'], ', '.join(r['repos']) or '-', r['ms'],
        '; showing %d' % len(r['results']) if r['total'] > len(r['results']) else '',
        ('; def %s' % r['definition']) if r.get('definition') else
        ('; %d same-name defs (pass Class.name or slice the def for linked callers)' % r['definitions']
         if r.get('definitions', 0) > 1 else ''))]
    for x in r['results']:
        tag = (' (test)' if x['test'] else '') + (' (other def)' if x.get('shadowed') else '')
        out.append('%s:%s:%d [%s]%s %s' % (x['repo'], x['relpath'], x['line'], x['caller'], tag, x['code']))
    return '\n'.join(out)


def fmt_slice(r):
    if r.get('error'):
        return 'error: %s%s' % (r['error'], ''.join('\n  ' + a for a in r.get('alternatives') or []))
    s = r.get('symbol')
    head = '# %s:%s:%d-%d' % (r['repo'], r['relpath'], r['start'], r['end'])
    if s:
        head += ' %s %s' % (s['kind'], s['qname'])
    head += '  (%d of %d bytes, %.0f%% saved)' % (r['bytes'], r['file_bytes'], r['saved_pct'])
    out = [head, r['code']]
    if r.get('callers'):
        out.append('# callers (%d of %d):' % (len(r['callers']), r['callers_total']))
        for x in r['callers']:
            out.append('%s:%s:%d [%s]%s %s' % (x['repo'], x['relpath'], x['line'], x['caller'],
                                               ' (other def)' if x.get('shadowed') else '', x['code']))
    elif s and 'callers_total' in r:
        out.append('# callers: none found')
    if r.get('alternatives'):
        out.append('# also: ' + '; '.join(r['alternatives']))
    return '\n'.join(out)


def fmt_slice_batch(r):
    out = ['# slice-batch: %d targets -> %d slices (%d dup, %d errors) from %d files: %s returned vs %s full files, '
           '%.1f%% saved (%.1f ms)' % (r['targets'], r['ok'], r['duplicates'], r['errors'], r['files'],
                                       fmt_bytes(r['returned_bytes']), fmt_bytes(r['full_files_bytes']), r['saved_pct'],
                                       r['ms'])]
    if r['skipped']:
        out.append('# capped at %d targets; not sliced: %s' % (r['max_targets'], ', '.join(r['skipped'])))
    for x in r['slices']:
        if x.get('duplicate_of'):
            out.append('[%d] = [%d] %s' % (x['n'], x['duplicate_of'], x['target']))
        else:
            out.append('[%d] %s' % (x['n'], fmt_slice(x)))
    return '\n'.join(out)


def with_overlay(f):
    """Formatter wrapper: one header line when a --cwd worktree overlay was applied."""
    def g(r):
        ov = r.get('overlay') if isinstance(r, dict) else None
        if not ov:
            return f(r)
        if ov.get('error'):
            head = '# overlay: none (%s)' % ov['error']
        else:
            head = '# overlay: %s @ %s (%d changed, %d deleted%s, %.0f ms)' % (
                ov['repo'], ov['worktree'], ov['changed'], ov['deleted'],
                (', %d not parsed' % ov['partial']) if ov['partial'] else '', ov['ms'])
        return head + '\n' + f(r)
    return g


def fmt_blast(r):
    if r.get('error'):
        return 'error: ' + r['error']
    out = ['blast %s:%s depth %d: %d importers, %d tests, %d string refs, cross-repo: %s (%.1f ms)' % (
        r['repo'], r['relpath'], r['depth'], r['importers_total'], r['tests_total'], r['string_refs_total'],
        ', '.join(r['cross_repos']) or 'none', r['ms'])]
    for i, lv in enumerate(r['levels'], 1):
        out.append('## level %d importers (%d)' % (i, len(lv)))
        for x in lv:
            out.append('%s:%s:%d  <- %s%s' % (x['repo'], x['relpath'], x['line'], x['via'], ' (test)' if x['test'] else ''))
    if r['tests']:
        out.append('## tests (%d)' % r['tests_total'])
        for x in r['tests']:
            out.append('%s:%s  [%s]' % (x['repo'], x['relpath'], x['why']))
    if r['string_refs']:
        out.append('## string/CLI refs to %s (%d)' % (' | '.join(r['tokens']), r['string_refs_total']))
        for x in r['string_refs']:
            out.append('%s:%s:%d %s' % (x['repo'], x['relpath'], x['line'], x['code']))
    return '\n'.join(out)


def fmt_dupes(r):
    out = ['%d duplicate groups >=%d lines (%d cross-repo, ~%d duplicated lines), %d duplicate-file groups (%.1f ms)' % (
        r['groups_total'], r['min_lines'], r['cross_repo_groups'], r['dup_lines'], r['file_groups_total'], r['ms'])]
    for i, g in enumerate(r['groups'], 1):
        out.append('%d. [%s] %d lines x%d %s%s' % (i, g['kind'], g['lines'], g['copies'], ', '.join(g['repos']),
                                                   ' CROSS-REPO' if g['cross_repo'] else ''))
        for m in g['members']:
            out.append('   %s %s' % (m['loc'], m['qname']))
    if r['file_groups']:
        out.append('## duplicate files')
        for g in r['file_groups']:
            out.append('- %d lines x%d%s: %s' % (g['lines'], g['copies'], ' CROSS-REPO' if g['cross_repo'] else '',
                                                 ', '.join(g['files'])))
    return '\n'.join(out)


def fmt_dead(r):
    scope = (' repo=%s' % r['repo']) if r.get('repo') else ' all repos'
    out = [
        'dead%s (>=%d lines): %d dead symbols (%d lines, ~%d tok), %d orphan files (%s, ~%d tok) (%.1f ms)' % (
            scope, r['min_lines'], r['dead_symbols_total'], r['total_dead_lines'], r['total_dead_tokens'],
            r['orphan_files_total'], fmt_bytes(r['total_orphan_bytes']), r['total_orphan_bytes'] // 4, r['query_ms'])
    ]
    if r['dead_symbols']:
        out.append('## dead_symbols (%d of %d)' % (len(r['dead_symbols']), r['dead_symbols_total']))
        for s in r['dead_symbols']:
            out.append('  %4dL ~%5d tok  %s %s %s' % (s['lines'], s['est_tokens'], s['loc'], s['kind'], s['qname']))
    if r['orphan_files']:
        out.append('## orphan_files (%d of %d)' % (len(r['orphan_files']), r['orphan_files_total']))
        for f in r['orphan_files']:
            out.append('  %8s ~%5d tok  %s:%s (%dL)' % (
                fmt_bytes(f['bytes']), f['est_tokens'], f['repo'], f['relpath'], f['lines']))
    if r['bloat_hotspots']:
        out.append('## bloat_hotspots (top %d)' % len(r['bloat_hotspots']))
        for b in r['bloat_hotspots']:
            out.append('  %8s ~%6d tok  %s:%s (%dL, %s)' % (
                fmt_bytes(b['bytes']), b['est_tokens'], b['repo'], b['relpath'], b['lines'], b['lang']))
    return '\n'.join(out)


def fmt_impact_tests(r):
    if r.get('error'):
        return 'error: %s (fallback_full=true)' % r['error']
    out = [
        'impact-tests %s: %d changed -> %d/%d tests (%.2fx reduction, fallback_full=%s, %.1f ms)' % (
            r['repo'] or 'multi', len(r['changed_files']), r['impacted_count'], r['total_repo_tests'],
            r['reduction_ratio'], 'true' if r['fallback_full'] else 'false', r['ms'])
    ]
    if r['fallback_reasons']:
        out.append('## fallback_reasons')
        for reason in r['fallback_reasons']:
            out.append('  - %s' % reason)
    if r['impacted_tests']:
        out.append('## impacted_tests (%d)' % r['impacted_count'])
        for t in r['impacted_tests']:
            out.append('  %s:%s  [%s]' % (t['repo'], t['relpath'], ','.join(t['reasons'])))
    if r.get('suggested_cmd'):
        out.append('## suggested_cmd')
        out.append('  ' + r['suggested_cmd'])
    return '\n'.join(out)


# --- main -------------------------------------------------------------------------------------------------------
def build_parser():
    p = argparse.ArgumentParser(prog='siso-codegraph', description='Cross-repo code/symbol/call-graph index for agents.')
    p.add_argument('--db', help='index path (default: vault, else ~/.cache; env SISO_CODEGRAPH_DB)')
    p.add_argument('--json', action='store_true', help='machine output')
    p.add_argument('--no-refresh', action='store_true', help="don't update an index older than 60 s")
    p.add_argument('--verbose', action='store_true', help='print index-location diagnostics on stderr')
    sub = p.add_subparsers(dest='cmd', required=True)
    s = sub.add_parser('index', help='incremental build/refresh')
    s.add_argument('--repos', help='comma list of registry names or name=/path[#sub+sub]')
    s.add_argument('--full-scan', action='store_true', help='always look for new untracked files')
    s.add_argument('--serial', action='store_true', help='no process pool')
    s.add_argument('--catch-up', action='store_true', help='low priority, one process; a lookup starts this behind itself')
    s.add_argument('--prune', action='store_true', help='drop indexed repos that are not in this repo list')
    s.add_argument('--rediscover', action='store_true', help='re-resolve the default registry now')
    s.add_argument('--on-disk', action='store_true', help='never use the RAM build path')
    s.add_argument('--compact', action='store_true',
                   help='also rewrite the DB contiguously (VACUUM; on the vault this runs in RAM, then one copy back)')
    sub.add_parser('status', help='DB path/size, repos, counts')
    sub.add_parser('coverage', help='indexed vs discoverable estate repo & code coverage')
    sub.add_parser('repos', help='print the resolved repo registry')
    cwd_help = 'overlay the uncommitted/branch changes of the git worktree at PATH (fresh line numbers while editing)'
    s = sub.add_parser('find', help='ranked symbol search')
    s.add_argument('query', nargs='+'); s.add_argument('--repo'); s.add_argument('--kind'); s.add_argument('--limit', type=int, default=20)
    s.add_argument('--cwd', metavar='PATH', help=cwd_help)
    s = sub.add_parser('callers', help='cross-repo callers and importers of a symbol')
    s.add_argument('symbol'); s.add_argument('--repo'); s.add_argument('--limit', type=int, default=30)
    s.add_argument('--cwd', metavar='PATH', help=cwd_help)
    s = sub.add_parser('slice', help='just the lines of a symbol (+ top callers)')
    s.add_argument('target', help='symbol | repo:relpath:line | repo:relpath:symbol | /abs/path:symbol')
    s.add_argument('--context', type=int, default=2); s.add_argument('--with-callers', type=int, default=5)
    s.add_argument('--repo'); s.add_argument('--full', action='store_true'); s.add_argument('--max-lines', type=int, default=400)
    s.add_argument('--cwd', metavar='PATH', help=cwd_help)
    s = sub.add_parser('slice-batch', help='up to %d slices in one call, with a bytes-saved receipt' % query.MAX_BATCH)
    s.add_argument('targets', nargs='+', help='repo:relpath:symbol (or anything slice takes), up to %d' % query.MAX_BATCH)
    s.add_argument('--context', type=int, default=2); s.add_argument('--with-callers', type=int, default=0)
    s.add_argument('--repo'); s.add_argument('--full', action='store_true'); s.add_argument('--max-lines', type=int, default=400)
    s.add_argument('--cwd', metavar='PATH', help=cwd_help)
    s = sub.add_parser('blast', help='transitive importers + tests + string/CLI refs of a file')
    s.add_argument('repo', help='repo name (or repo:relpath, or an absolute path)'); s.add_argument('relpath', nargs='?')
    s.add_argument('--depth', type=int, default=2); s.add_argument('--limit', type=int, default=40)
    s.add_argument('--cross-repo', action='store_true',
                   help='also scan string/CLI references across other indexed repos')
    s.add_argument('--cwd', metavar='PATH', help=cwd_help)
    s = sub.add_parser('dupes', help='duplicate / near-duplicate functions across repos')
    s.add_argument('--min-lines', type=int, default=12); s.add_argument('--cross-repo-only', action='store_true')
    s.add_argument('--limit', type=int, default=25); s.add_argument('--include-tests', action='store_true')
    s.add_argument('--no-files', action='store_true')
    s = sub.add_parser('dead', help='dead top-level/exported symbols, orphan files, and bloat hotspots')
    s.add_argument('--repo', help='filter reported results to this repo (refs checked across all repos)')
    s.add_argument('--min-lines', type=int, default=15); s.add_argument('--top', type=int, default=30)
    s = sub.add_parser('salvage', help='distill ideas, why-it-died, and unwired-gold dossiers before pruning dead code')
    s.add_argument('--repo', help='filter reported results to this repo (refs checked across all repos)')
    s.add_argument('--min-lines', type=int, default=15); s.add_argument('--top', type=int, default=40)
    s.add_argument('--max-items', type=int, default=60); s.add_argument('--no-git', action='store_true')
    s.add_argument('--catalog', help='write JSON salvage catalog (e.g. ~/.local/share/siso/salvage-catalog.json)')
    s.add_argument('--out', help='write Markdown Salvage Dossier to this path')
    s = sub.add_parser('impact-tests', help='impacted test files for changed paths (fail-closed on contracts/configs)')
    s.add_argument('--repo', help='target repo name')
    s.add_argument('--base', default='origin/main', help='git diff base ref when --files is omitted')
    s.add_argument('--files', nargs='+', action='extend', help='explicit changed file paths')
    return p


def run(args, out=sys.stdout):
    path = config.db_path(args.db)
    if getattr(args, 'verbose', False) and path == config.CACHE_DB and config.vault_state() == 'blocked':
        # IDEA-033: never advise bypassing macOS privacy; the local cache is the sanctioned, faster default.
        sys.stderr.write('siso-codegraph: %s is not readable by this process (macOS privacy); using %s\n'
                         % (config.VAULT, path))
    con = dbm.connect(path)
    emit = (lambda d, f: out.write(json.dumps(d, indent=1, default=str) + '\n')) if args.json else \
        (lambda d, f: out.write(f(d) + '\n'))
    if args.cmd == 'index' and args.catch_up:
        os.nice(10)
        query.ensure_fresh(con, lambda: repos_for(con), workers=1)
        return 0
    if args.cmd == 'index':
        if args.repos and '=' in args.repos:
            dbm.set_meta(con, 'registry_spec', args.repos)
        elif args.rediscover:
            dbm.set_meta(con, 'registry_spec', '')
        repos = repos_for(con, args.repos or None, refresh=args.rediscover or bool(args.repos))
        work = con
        fresh = con.execute('SELECT count(*) FROM files').fetchone()[0] == 0
        in_memory = not args.on_disk and config.on_slow_volume(path) and (fresh or args.compact)
        if in_memory:   # slow USB vault: build/compact in RAM, then one page copy back (no seeks on the disk)
            tl = time.perf_counter()
            work = dbm.load_memory(path)
            load_ms = int((time.perf_counter() - tl) * 1000)
        st = indexer.index(work, repos, workers=1 if args.serial else None,
                           untracked='always' if args.full_scan else 'auto')
        if args.prune:
            st['pruned'] = indexer.prune_repos(work, {r['name'] for r in repos})
        if in_memory:
            st['load_ms'] = load_ms
            if args.compact and 'vacuum_ms' not in st:
                tv = time.perf_counter()
                work.execute('VACUUM')
                st['vacuum_ms'] = int((time.perf_counter() - tv) * 1000)
            if args.compact or st['updated'] or st['deleted'] or st['touched'] or st['skipped'] or st.get('pruned'):
                tf = time.perf_counter()
                dbm.flush_memory(work, path)
                st['flush_ms'] = int((time.perf_counter() - tf) * 1000)
            else:   # nothing changed: only the timestamps move
                for k in ('last_index_at', 'last_index_ms', 'parser_version'):
                    v = dbm.get_meta(work, k)
                    if v is not None:
                        dbm.set_meta(con, k, v)
                for r in work.execute('SELECT name, root, include, indexed_at, files FROM repos'):
                    con.execute('INSERT OR REPLACE INTO repos(name, root, include, indexed_at, files) VALUES(?,?,?,?,?)',
                                tuple(r))
        st['db'] = path
        emit(st, fmt_index)
        return 0
    if args.cmd == 'repos':
        emit(repos_for(con, refresh=True), lambda rs: '\n'.join(
            '%-18s %s%s' % (r['name'], r['root'], (' [' + '+'.join(r['include']) + ']') if r['include'] else '') for r in rs))
        return 0
    if not args.no_refresh and args.cmd not in ('status', 'coverage'):
        if args.cmd in LOOKUPS and not query.is_empty(con):
            age = query.index_age(con)
            query.refresh_behind(con, path)
            if age > 600:
                sys.stderr.write('siso-codegraph: this index is %d min old and is being updated now; run again for newer code\n'
                                 % (age / 60))
        else:
            query.ensure_fresh(con, lambda: repos_for(con))
    if args.cmd == 'status':
        emit(query.status(con, path), fmt_status)
    elif args.cmd == 'coverage':
        emit(query.coverage(con, repos_for(con, refresh=True)), fmt_coverage)
    elif args.cmd == 'find':
        emit(query.with_cwd(con, args.cwd, query.find, ' '.join(args.query), args.repo, args.kind, args.limit),
             with_overlay(fmt_find))
    elif args.cmd == 'callers':
        emit(query.with_cwd(con, args.cwd, query.callers, args.symbol, args.repo, args.limit), with_overlay(fmt_callers))
    elif args.cmd == 'slice':
        r = query.with_cwd(con, args.cwd, query.slice_, args.target, args.context, args.with_callers, args.repo,
                           args.full, args.max_lines)
        emit(r, with_overlay(fmt_slice))
        return 1 if r.get('error') else 0
    elif args.cmd == 'slice-batch':
        r = query.with_cwd(con, args.cwd, query.slice_batch, args.targets, args.context, args.with_callers, args.repo,
                           args.full, args.max_lines)
        emit(r, with_overlay(fmt_slice_batch))
        return 1 if r['errors'] and not r['ok'] else 0
    elif args.cmd == 'blast':
        repo, rel = args.repo, args.relpath
        if rel is None and ':' in repo and not repo.startswith(('/', '~')):
            repo, rel = repo.split(':', 1)
        elif rel is None:
            repo, rel = None, repo
        r = query.with_cwd(con, args.cwd, query.blast, repo, rel, args.depth, args.limit, cross_repo=args.cross_repo)
        emit(r, with_overlay(fmt_blast))
        return 1 if r.get('error') else 0
    elif args.cmd == 'dupes':
        emit(query.dupes(con, args.min_lines, args.cross_repo_only, args.limit, args.include_tests,
                         not args.no_files), fmt_dupes)
    elif args.cmd == 'dead':
        emit(dead.dead(con, args.repo, args.min_lines, args.top), fmt_dead)
    elif args.cmd == 'salvage':
        r = salvage.salvage(con, args.repo, args.min_lines, args.top, include_git=not args.no_git,
                            max_items=args.max_items)
        if args.catalog or args.out:
            r['written'] = salvage.write_catalog(r, args.catalog, args.out)
        emit(r, salvage.fmt_salvage)
    elif args.cmd == 'impact-tests':
        r = query.impact_tests(con, args.repo, args.base, args.files)
        emit(r, fmt_impact_tests)
        return 1 if r.get('error') else 0
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    pre = []
    for flag in ('--json', '--no-refresh', '--verbose'):   # allowed anywhere on the line
        if flag in argv:
            argv.remove(flag); pre.append(flag)
    for i, a in enumerate(list(argv)):
        if a == '--db' and i + 1 < len(argv):
            pre += argv[i:i + 2]; del argv[i:i + 2]
            break
        if a.startswith('--db='):
            pre.append(a); del argv[i]
            break
    args = build_parser().parse_args(pre + argv)
    try:
        return run(args)
    except BrokenPipeError:
        return 0
