"""Stdio MCP server for siso-codegraph.

Transport: newline-delimited JSON-RPC 2.0 (the MCP stdio transport, 2024-11-05 and later). A client that frames
messages with LSP-style `Content-Length:` headers gets answers framed the same way. Logs go to stderr only.
Methods: initialize, notifications/initialized, ping, tools/list, tools/call (+ empty resources/prompts lists).
Before each query tool, an index older than 60 s is brought up to date by a separate process (queries answer from the
current index meanwhile; an empty index is built inline).
"""
import json, os, sys, threading, time, traceback
from . import __version__, cli, config, db as dbm, dead, indexer, query, salvage

PROTOCOLS = ('2025-11-25', '2025-06-18', '2025-03-26', '2024-11-05')
FLUSH_EVERY = float(os.environ.get('SISO_CODEGRAPH_FLUSH_EVERY', '120'))


def memory_mode(db_path):
    """Serve from a RAM copy of the index (SISO_CODEGRAPH_MEMORY=1). Off by default: the compacted on-disk index answers
    cold queries in milliseconds even on the USB vault, and a RAM copy costs a full sequential read at startup."""
    return os.environ.get('SISO_CODEGRAPH_MEMORY', '').lower() in ('1', 'true', 'yes', 'on')

_FMT = {'type': 'string', 'enum': ['text', 'json'], 'description': 'text (compact, default) or json'}
_CWD = {'type': 'string', 'description': 'your working dir: when it is a git worktree of an indexed repo, its modified/'
                                         'untracked/branch files are re-parsed so line numbers match what you are '
                                         'editing (the index on disk is not changed)'}
TOOLS = [
    {'name': 'codegraph_status', 'description': 'Index status: DB path/size, indexed repos and ages, symbol/edge counts.',
     'inputSchema': {'type': 'object', 'properties': {'format': _FMT}}},
    {'name': 'codegraph_find',
     'description': 'Ranked symbol search (functions, classes, methods, types) across all SISO repos. Returns '
                    'repo:relpath:start-end + signature. Use before grepping, and before building: say what you need in a few '
                    'words ("qr code payment") and the files that cover most of them come first.',
     'inputSchema': {'type': 'object', 'required': ['query'], 'properties': {
         'query': {'type': 'string', 'description': 'name, qualified name, or a few words saying what the code does'},
         'repo': {'type': 'string'}, 'kind': {'type': 'string', 'description': 'function,class,method,interface,type,...'},
         'limit': {'type': 'integer', 'default': 20}, 'cwd': _CWD, 'format': _FMT}}},
    {'name': 'codegraph_callers',
     'description': 'Cross-repo call sites and importers of a symbol, each with file:line and the line of code.',
     'inputSchema': {'type': 'object', 'required': ['symbol'], 'properties': {
         'symbol': {'type': 'string', 'description': 'name or Class.method / module.func'},
         'repo': {'type': 'string', 'description': 'only callers in this repo'},
         'limit': {'type': 'integer', 'default': 30}, 'cwd': _CWD, 'format': _FMT}}},
    {'name': 'codegraph_slice',
     'description': 'Read ONLY the lines of one symbol (with line numbers) plus its top callers, instead of the whole '
                    'file. target: symbol | repo:relpath:line | repo:relpath:symbol | /abs/path:symbol.',
     'inputSchema': {'type': 'object', 'required': ['target'], 'properties': {
         'target': {'type': 'string'}, 'context': {'type': 'integer', 'default': 2},
         'with_callers': {'type': 'integer', 'default': 5}, 'repo': {'type': 'string'},
         'full': {'type': 'boolean', 'description': 'whole body even for big classes (default: outline)'},
         'max_lines': {'type': 'integer', 'default': 400}, 'cwd': _CWD, 'format': _FMT}}},
    {'name': 'codegraph_slice_batch',
     'description': 'Up to 15 slices in ONE call (instead of 5-10 codegraph_slice calls or whole-file reads). targets: '
                    '["repo:relpath:symbol", ...] (anything codegraph_slice takes). Numbered compact slices; identical '
                    'slices returned once; receipt returned_bytes vs full_files_bytes and saved_pct.',
     'inputSchema': {'type': 'object', 'required': ['targets'], 'properties': {
         'targets': {'type': 'array', 'items': {'type': 'string'}, 'maxItems': 15},
         'context': {'type': 'integer', 'default': 2},
         'with_callers': {'type': 'integer', 'default': 0, 'description': 'top N callers per slice (0 = none)'},
         'repo': {'type': 'string'}, 'full': {'type': 'boolean'}, 'max_lines': {'type': 'integer', 'default': 400},
         'cwd': _CWD, 'format': _FMT}}},
    {'name': 'codegraph_blast',
     'description': 'Blast radius of changing a file: transitive importers (depth), covering tests, and '
                    'string/CLI references (target repo by default; set cross_repo=true to scan all repos).',
     'inputSchema': {'type': 'object', 'required': ['repo', 'relpath'], 'properties': {
         'repo': {'type': 'string'}, 'relpath': {'type': 'string'}, 'depth': {'type': 'integer', 'default': 2},
         'limit': {'type': 'integer', 'default': 40},
         'cross_repo': {'type': 'boolean', 'default': False,
                        'description': 'also scan string/CLI references across other indexed repos'},
         'cwd': _CWD, 'format': _FMT}}},
    {'name': 'codegraph_dupes',
     'description': 'Exact and structural duplicate functions (and duplicate files) across repos, ranked.',
     'inputSchema': {'type': 'object', 'properties': {
         'min_lines': {'type': 'integer', 'default': 12}, 'cross_repo_only': {'type': 'boolean', 'default': False},
         'limit': {'type': 'integer', 'default': 25}, 'include_tests': {'type': 'boolean', 'default': False},
         'format': _FMT}}},
    {'name': 'codegraph_dead',
     'description': 'Dead/unreferenced top-level/exported functions & classes, orphan source files, and bloat '
                    'hotspots across repos (pure SQLite graph + fast ref scan).',
     'inputSchema': {'type': 'object', 'properties': {
         'repo': {'type': 'string', 'description': 'filter reported results to this repo (refs checked across all repos)'},
         'min_lines': {'type': 'integer', 'default': 15},
         'top': {'type': 'integer', 'default': 30},
         'format': _FMT}}},
    {'name': 'codegraph_salvage',
     'description': 'Distill dead symbols & orphan files into unwired-gold, superseded-salvage (with distilled ideas '
                    'and why-it-died git forensics), and pure-cruft before pruning.',
     'inputSchema': {'type': 'object', 'properties': {
         'repo': {'type': 'string', 'description': 'filter reported results to this repo'},
         'min_lines': {'type': 'integer', 'default': 15},
         'top': {'type': 'integer', 'default': 30},
         'include_git': {'type': 'boolean', 'default': True},
         'format': _FMT}}},
    {'name': 'codegraph_impact_tests',
     'description': 'Find ONLY the tests impacted by changed files via transitive importers, sibling tests, and '
                    'string/CLI refs. Fails closed (fallback_full=true) on shared contracts/configs or unmapped files.',
     'inputSchema': {'type': 'object', 'properties': {
         'repo': {'type': 'string', 'description': 'target repo name (inferred from files or cwd if omitted)'},
         'base': {'type': 'string', 'default': 'origin/main', 'description': 'git diff base ref when files is omitted'},
         'files': {'type': 'array', 'items': {'type': 'string'},
                   'description': 'explicit changed file paths (relpath, repo:relpath, or abs path)'},
         'format': _FMT}}},
    {'name': 'codegraph_reindex',
     'description': 'Incremental reindex now (only changed files are re-parsed).',
     'inputSchema': {'type': 'object', 'properties': {
         'full_scan': {'type': 'boolean', 'description': 'also look for new untracked files'},
         'repos': {'type': 'string', 'description': 'comma list of registry names (default: the indexed set)'},
         'format': _FMT}}},
]


class Server:
    def __init__(self, db_path=None):
        self.db_path = config.db_path(db_path)
        self.con = None
        self.lock = threading.Lock()
        self.memory = memory_mode(self.db_path)
        self.dirty = False
        self.flushed_at = time.time()
        if not self.memory and config.on_slow_volume(self.db_path):
            threading.Thread(target=warm_cache, args=(self.db_path,), daemon=True).start()

    def _con(self):
        if self.con is None:
            if self.memory:
                t = time.perf_counter()
                self.con = dbm.load_memory(self.db_path)
                log('loaded index into memory in %d ms' % ((time.perf_counter() - t) * 1000))
            else:
                self.con = dbm.connect(self.db_path)
        return self.con

    def _note(self, stats):
        if stats and (stats.get('updated') or stats.get('deleted') or stats.get('touched') or stats.get('skipped')):
            self.dirty = True
        self.flush()

    def flush(self, force=False):
        """Memory mode: write changes back to the disk file at most every FLUSH_EVERY seconds (and at exit)."""
        if not (self.memory and self.dirty and self.con is not None):
            return
        if not force and time.time() - self.flushed_at < FLUSH_EVERY:
            return
        try:
            dbm.flush_memory(self.con, self.db_path)
            self.dirty = False
            self.flushed_at = time.time()
        except Exception as e:
            log('flush failed: %s' % e)

    def _fresh(self):
        """Bring an old index up to date: behind the query when it is on disk (WAL lets queries keep reading), before it
        when it is empty or held in memory. A failed refresh must not block queries on the existing index."""
        con = self._con()
        try:
            if self.memory or query.is_empty(con):
                self._note(query.ensure_fresh(con, lambda: cli.repos_for(con)))
            else:
                query.refresh_behind(con, self.db_path)
        except Exception as e:
            log('refresh failed: %s' % e)

    def call(self, name, a):
        con = self._con()
        fmt = a.get('format', 'text')
        if name == 'codegraph_reindex':
            if a.get('repos') and '=' in a['repos']:
                dbm.set_meta(con, 'registry_spec', a['repos'])
            repos = cli.repos_for(con, a.get('repos') or None, refresh=bool(a.get('repos')))
            r, f = indexer.index(con, repos, untracked='always' if a.get('full_scan') else 'auto'), cli.fmt_index
            self._note(r)
        elif name == 'codegraph_status':
            r, f = query.status(con, self.db_path), cli.fmt_status
        else:
            self._fresh()
            cwd = a.get('cwd')
            if name == 'codegraph_find':
                r = query.with_cwd(con, cwd, query.find, a['query'], a.get('repo'), a.get('kind'),
                                   int(a.get('limit', 20)))
                f = cli.with_overlay(cli.fmt_find)
            elif name == 'codegraph_callers':
                r = query.with_cwd(con, cwd, query.callers, a['symbol'], a.get('repo'), int(a.get('limit', 30)))
                f = cli.with_overlay(cli.fmt_callers)
            elif name == 'codegraph_slice':
                r = query.with_cwd(con, cwd, query.slice_, a['target'], int(a.get('context', 2)),
                                   int(a.get('with_callers', 5)), a.get('repo'), bool(a.get('full')),
                                   int(a.get('max_lines', 400)))
                f = cli.with_overlay(cli.fmt_slice)
            elif name == 'codegraph_slice_batch':
                tg = a['targets']
                if isinstance(tg, str):
                    tg = [x for x in tg.replace('\n', ',').split(',')]
                r = query.with_cwd(con, cwd, query.slice_batch, tg, int(a.get('context', 2)),
                                   int(a.get('with_callers', 0)), a.get('repo'), bool(a.get('full')),
                                   int(a.get('max_lines', 400)))
                f = cli.with_overlay(cli.fmt_slice_batch)
            elif name == 'codegraph_blast':
                r = query.with_cwd(con, cwd, query.blast, a['repo'], a['relpath'], int(a.get('depth', 2)),
                                   int(a.get('limit', 40)), cross_repo=bool(a.get('cross_repo', False)))
                f = cli.with_overlay(cli.fmt_blast)
            elif name == 'codegraph_dupes':
                r, f = query.dupes(con, int(a.get('min_lines', 12)), bool(a.get('cross_repo_only')),
                                   int(a.get('limit', 25)), bool(a.get('include_tests'))), cli.fmt_dupes
            elif name == 'codegraph_dead':
                r, f = dead.dead(con, a.get('repo'), int(a.get('min_lines', 15)), int(a.get('top', 30))), cli.fmt_dead
            elif name == 'codegraph_salvage':
                r, f = salvage.salvage(con, a.get('repo'), int(a.get('min_lines', 15)), int(a.get('top', 30)),
                                       include_git=bool(a.get('include_git', True))), salvage.fmt_salvage
            elif name == 'codegraph_impact_tests':
                r, f = query.impact_tests(con, a.get('repo'), a.get('base', 'origin/main'), a.get('files')), \
                    cli.fmt_impact_tests
            else:
                raise KeyError(name)
        text = json.dumps(r, default=str) if fmt == 'json' else f(r)
        err = isinstance(r, dict) and (r.get('error') or (name == 'codegraph_slice_batch' and r['errors'] and not r['ok']))
        return {'content': [{'type': 'text', 'text': text}], 'isError': bool(err)}

    def handle(self, msg):
        """One JSON-RPC message -> response dict or None (notifications)."""
        if not isinstance(msg, dict):
            return _err(None, -32600, 'Invalid Request')
        mid, method, params = msg.get('id'), msg.get('method'), msg.get('params') or {}
        is_note = 'id' not in msg
        if method is None:
            return None   # a response to something we never sent
        try:
            if method == 'initialize':
                want = params.get('protocolVersion')
                res = {'protocolVersion': want if want in PROTOCOLS else PROTOCOLS[0],
                       'capabilities': {'tools': {'listChanged': False}},
                       'serverInfo': {'name': 'siso-codegraph', 'version': __version__},
                       'instructions': 'Cross-repo SISO code index. Use codegraph_find / codegraph_slice instead of '
                                       'grepping and reading whole files; codegraph_slice_batch for several symbols in '
                                       'one call; pass cwd when editing in a worktree so line numbers are fresh; codegraph_callers and codegraph_blast before '
                                       'changing shared code; codegraph_dupes before writing a helper; codegraph_dead '
                                       'to spot unreferenced bloat; codegraph_impact_tests to pick minimal test runs.'}
            elif method == 'ping':
                res = {}
            elif method == 'tools/list':
                res = {'tools': TOOLS}
            elif method == 'tools/call':
                name = params.get('name')
                if name not in {t['name'] for t in TOOLS}:
                    return None if is_note else _err(mid, -32602, 'Unknown tool: %s' % name)
                try:
                    with self.lock:
                        res = self.call(name, params.get('arguments') or {})
                except KeyError as e:
                    res = {'content': [{'type': 'text', 'text': 'missing argument: %s' % e}], 'isError': True}
                except Exception as e:
                    log(traceback.format_exc())
                    res = {'content': [{'type': 'text', 'text': '%s: %s' % (type(e).__name__, e)}], 'isError': True}
            elif method in ('resources/list',):
                res = {'resources': []}
            elif method in ('prompts/list',):
                res = {'prompts': []}
            elif method.startswith('notifications/'):
                return None
            else:
                return None if is_note else _err(mid, -32601, 'Method not found: %s' % method)
        except Exception as e:
            log(traceback.format_exc())
            return None if is_note else _err(mid, -32603, str(e))
        return None if is_note else {'jsonrpc': '2.0', 'id': mid, 'result': res}


def warm_cache(path):
    """One sequential read of the DB so the OS page cache serves later random reads: on the busy USB vault a cold
    random read costs tens of ms, and an FTS query touches many pages. Runs in the background; queries never wait."""
    t = time.perf_counter()
    try:
        with open(path, 'rb', buffering=0) as f:
            while f.read(4 << 20):
                pass
        log('warmed page cache in %d ms' % ((time.perf_counter() - t) * 1000))
    except OSError:
        pass


def _err(mid, code, message):
    return {'jsonrpc': '2.0', 'id': mid, 'error': {'code': code, 'message': message}}


def log(s):
    sys.stderr.write('[siso-codegraph-mcp] %s\n' % s)
    sys.stderr.flush()


def _read_message(inp):
    """-> (message_bytes, framed) or (None, None) at EOF. Accepts NDJSON lines and Content-Length frames."""
    while True:
        line = inp.readline()
        if not line:
            return None, None
        s = line.strip()
        if not s:
            continue
        if s.lower().startswith(b'content-length:'):
            n = int(s.split(b':', 1)[1].strip())
            while True:   # remaining headers until the blank line
                h = inp.readline()
                if not h or not h.strip():
                    break
            return inp.read(n), True
        return s, False


def _write(out, obj, framed):
    data = json.dumps(obj, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    if framed:
        out.write(b'Content-Length: %d\r\n\r\n' % len(data) + data)
    else:
        out.write(data + b'\n')
    out.flush()


def serve(inp=None, out=None, db_path=None):
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer
    srv = Server(db_path)
    log('db %s' % srv.db_path)
    while True:
        raw, framed = _read_message(inp)
        if raw is None:
            break
        try:
            msg = json.loads(raw)
        except ValueError:
            _write(out, _err(None, -32700, 'Parse error'), framed)
            continue
        if isinstance(msg, list):   # JSON-RPC batch (2025-03-26)
            res = [r for r in (srv.handle(m) for m in msg) if r is not None]
            if res:
                _write(out, res, framed)
            continue
        res = srv.handle(msg)
        if res is not None:
            _write(out, res, framed)
    srv.flush(force=True)
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    db_path = None
    if '--db' in argv:
        i = argv.index('--db')
        db_path = argv[i + 1] if i + 1 < len(argv) else None
    if '--help' in argv or '-h' in argv:
        sys.stdout.write('siso-codegraph-mcp [--db PATH]: MCP stdio server (tools: %s)\n'
                         % ', '.join(t['name'] for t in TOOLS))
        return 0
    try:
        return serve(db_path=db_path)
    except KeyboardInterrupt:
        return 0
