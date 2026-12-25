"""SQLite schema. One file, WAL mode, safe for a CLI and the MCP server reading/writing at the same time."""
import os, re, sqlite3

SCHEMA_VERSION = '1'

SCHEMA = '''
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS repos (
  name TEXT PRIMARY KEY, root TEXT NOT NULL, include TEXT NOT NULL DEFAULT '', indexed_at REAL, files INTEGER DEFAULT 0,
  index_ms INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS files (
  id INTEGER PRIMARY KEY, repo TEXT NOT NULL, relpath TEXT NOT NULL, lang TEXT NOT NULL, mtime_ns INTEGER NOT NULL,
  size INTEGER NOT NULL, sha256 TEXT NOT NULL, lines INTEGER NOT NULL DEFAULT 0, is_test INTEGER NOT NULL DEFAULT 0,
  fp_hash TEXT, fp_lines INTEGER DEFAULT 0, parse_error TEXT, indexed_at REAL, UNIQUE(repo, relpath));
CREATE INDEX IF NOT EXISTS files_base ON files(repo, lang);
-- covering index: the incremental scan reads only this (contiguous after VACUUM), never the table
CREATE INDEX IF NOT EXISTS files_scan ON files(repo, relpath, id, mtime_ns, size, sha256);
CREATE INDEX IF NOT EXISTS files_fp ON files(fp_hash);
CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, repo TEXT NOT NULL, relpath TEXT NOT NULL, name TEXT NOT NULL,
  qname TEXT NOT NULL, kind TEXT NOT NULL, start_line INTEGER NOT NULL, end_line INTEGER NOT NULL, signature TEXT,
  doc TEXT, norm_hash TEXT, struct_hash TEXT, body_lines INTEGER DEFAULT 0, exported INTEGER DEFAULT 0,
  is_test INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS symbols_file ON symbols(file_id);
CREATE INDEX IF NOT EXISTS symbols_name ON symbols(name COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS symbols_qname ON symbols(qname COLLATE NOCASE);
CREATE INDEX IF NOT EXISTS symbols_norm ON symbols(norm_hash) WHERE norm_hash IS NOT NULL;
CREATE INDEX IF NOT EXISTS symbols_struct ON symbols(struct_hash) WHERE struct_hash IS NOT NULL;
CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, repo TEXT NOT NULL, relpath TEXT NOT NULL, module TEXT NOT NULL,
  tail TEXT NOT NULL, names TEXT NOT NULL DEFAULT '', line INTEGER NOT NULL, kind TEXT);
CREATE INDEX IF NOT EXISTS imports_file ON imports(file_id);
CREATE INDEX IF NOT EXISTS imports_tail ON imports(tail);
CREATE INDEX IF NOT EXISTS imports_module ON imports(module);
CREATE TABLE IF NOT EXISTS import_names (import_id INTEGER NOT NULL, file_id INTEGER NOT NULL, name TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS import_names_name ON import_names(name);
CREATE INDEX IF NOT EXISTS import_names_file ON import_names(file_id);
CREATE TABLE IF NOT EXISTS refs (
  id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL, repo TEXT NOT NULL, relpath TEXT NOT NULL, caller TEXT,
  callee TEXT NOT NULL, full TEXT, line INTEGER NOT NULL, kind TEXT);
CREATE INDEX IF NOT EXISTS refs_file ON refs(file_id);
CREATE INDEX IF NOT EXISTS refs_callee ON refs(callee);
CREATE TABLE IF NOT EXISTS packages (repo TEXT NOT NULL, name TEXT NOT NULL, dir TEXT NOT NULL, main TEXT,
  PRIMARY KEY(repo, dir));
CREATE INDEX IF NOT EXISTS packages_name ON packages(name);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
  name, words, qname, repo, relpath, signature, doc, tokenize = "unicode61 remove_diacritics 2 tokenchars '_'",
  prefix = '2 3 4');
'''


def connect(path, create=True):
    if create:
        os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
    elif not os.path.exists(path):
        raise FileNotFoundError(path)
    con = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA busy_timeout=15000')
    try:
        con.execute('PRAGMA journal_mode=WAL')
    except sqlite3.OperationalError:
        pass
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA temp_store=MEMORY')
    con.execute('PRAGMA cache_size=-32000')
    con.execute('PRAGMA mmap_size=268435456')   # let the OS page cache serve reads (matters on the USB vault)
    con.executescript(SCHEMA)
    cur = con.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
    if cur is None:
        con.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema', ?)", (SCHEMA_VERSION,))
    return con


def get_meta(con, key, default=None):
    r = con.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def set_meta(con, key, value):
    con.execute('INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)', (key, str(value)))


_CAMEL = re.compile(r'[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+\d*|[A-Z]+\d*|\d+')


def words(name):
    """'parseHTTPRequest_v2' -> 'parse http request v2' so FTS matches word prefixes inside identifiers."""
    parts = []
    for chunk in re.split(r'[_\-.$#/]+', name):
        parts.extend(p.lower() for p in _CAMEL.findall(chunk))
    return ' '.join(parts)


def load_memory(path):
    """Copy the on-disk index into RAM (one sequential read) -> in-memory connection. For long-lived servers whose
    DB sits on a slow disk (the USB vault): queries never touch the disk; flush_memory() writes changes back."""
    disk = connect(path)
    mem = sqlite3.connect(':memory:', isolation_level=None, check_same_thread=False)
    disk.backup(mem)
    disk.close()
    mem.row_factory = sqlite3.Row
    mem.execute('PRAGMA temp_store=MEMORY')
    mem.executescript(SCHEMA)
    return mem


def flush_memory(mem, path):
    """Write an in-memory index back to its disk file (page-level copy, then a WAL checkpoint)."""
    disk = connect(path)
    try:
        mem.backup(disk)
        disk.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        disk.close()
