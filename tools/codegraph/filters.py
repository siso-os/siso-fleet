"""What never enters the index.

Walls (the owner's rules): no secrets, no .credentials/, no .env*, no personal/, no client data. Noise: no
node_modules, .git, _archive, third_party, dist, build, .out, caches, lockfiles, minified bundles or binaries. A file that
passes the path rules is still dropped if its content looks like it carries a credential.

The names of this fleet's clients, and the walls around them, are in the private overlay: factory/overlay/tools-codegraph.json.
"""
import os, re
from control_plane.overlay import load_overlay_json, overlay_root

OVERLAY = 'factory/overlay/tools-codegraph.json'
NO_CLIENTS = {
    'frozen_re': '',          # a checkout whose path or branch matches is never registered, read or bundled
    'skip_dirs': [], 'skip_path_re': '', 'skip_name_re': '', 'skip_discover_re': '',
    'trunk_branches': [], 'aliases': {},
    'worktree_roots': [],     # folders under ~ that hold <repo>/<lane> checkouts, searched for more repos
    'repos': [],              # {name, canonical, worktrees, fallback}: the arguments of config.pick_trunk, as paths under ~
    'stem_prefixes': [],
}


def _private():
    """The overlay's names and walls, or NO_CLIENTS without an overlay. A private checkout whose file is missing, broken or
    incomplete raises: an index made without its walls would take in a client's files, and nobody would see it happen."""
    root = overlay_root()
    if root is None or not (os.environ.get('SISO_OVERLAY') or (root / 'factory').is_dir()):
        return NO_CLIENTS
    try:
        found = load_overlay_json(OVERLAY)
    except (OSError, ValueError) as e:
        raise ValueError('refused: the client walls in %s cannot be read: %s' % (root / OVERLAY, e)) from e
    if not isinstance(found, dict):
        raise ValueError('refused: the client walls are not in %s' % (root / OVERLAY))
    bad = sorted(k for k, v in NO_CLIENTS.items() if type(found.get(k)) is not type(v))
    if bad:
        raise ValueError('refused: %s has no usable %s' % (root / OVERLAY, ', '.join(bad)))
    return found


def _also(pattern):
    return pattern + '|' if pattern else ''


PRIVATE = _private()
FROZEN_RE = re.compile(PRIVATE['frozen_re'] or r'(?!)', re.I)

SKIP_DIRS = {
    'node_modules', '.git', '_archive', 'third_party', 'third-party', 'dist', 'build', '.out', 'out', '.next', '.turbo',
    '.cache', '__pycache__', '.venv', 'venv', '.tox', '.mypy_cache', '.pytest_cache', '.ruff_cache', 'coverage',
    '.credentials', 'credentials', '.secrets', 'secrets', 'personal', '.SystemDB', 'vendor', '.svelte-kit', '.vercel',
    '.wrangler', '_reference', '.reference', '.parcel-cache', 'target', '.gradle', 'Pods', 'DerivedData', '.idea', '.vscode', 'bower_components',
    'clients', 'client-data', 'client_data', 'customer-data', 'customer_data', '.agents-cache', 'transcripts',
    # generated / recorded test data: big, never what an agent edits
    '__snapshots__', 'snapshots', '__fixtures__', 'fixtures', '.expo', '.output', '.nuxt', '.docusaurus', 'storybook-static',
    # vendored upstream source mirrors (t3code/.repos holds effect + alchemy-effect: 21k files) and codegen output
    '.repos', 'generated', '__generated__', '.pnpm-store', 'vendored', 'vendor-dumps', 'vendor_dumps',
    # massive static design-bank and evidence dumps
    '21st-dev', '21st_dev', 'astra-evidence', 'astra_evidence', 'fp-ref', 'fp_ref',
    *PRIVATE['skip_dirs'],
}
# Private data stays where it is. The overlay's own trees, live proofs (.agents/live-proofs), and captured fixtures and private
# media or recordings (data/recordings, recordings-offbox) never enter the index.
SKIP_PATH_RE = re.compile(r'(^|/)(' + _also(PRIVATE['skip_path_re']) + r'live[-_]proofs?|private|'
                          r'\.?credentials|data/recordings?|recordings?[-_]offbox|21st[-_]dev|astra[-_]evidence|fp[-_]ref|'
                          r'library/banks/component[-_]b[^/]*)(/|$)', re.I)
# A recordings/ folder holds both recorder code (kept) and captured fixtures and private media. Only code files survive under
# it; captured .json/.jsonl/.html never do.
RECORDING_DIRS = {'recordings', 'recording'}
SKIP_NAME_RE = re.compile(
    r'^(' + _also(PRIVATE['skip_name_re']) +   # a frozen tree's tooling, by file name
    r'\.env(\..*)?|.*\.env|\.npmrc|\.netrc|\.pypirc|\.htpasswd|id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|known_hosts|'
    r'.*\.(pem|key|p12|pfx|jks|keystore|crt|cer|der|gpg|asc|kdbx)|.*secret.*|.*credential.*|.*password.*|'
    r'.*\.(min|bundle|chunk)\.(js|mjs|cjs|css)|.*\.map|.*\.lock|pnpm-lock\.yaml|package-lock\.json|yarn\.lock|bun\.lockb|'
    r'.*\.sqlite3?|.*\.db|.*\.duckdb|.*\.parquet|.*\.arrow|.*\.wasm|.*\.tar(\.gz|\.zst|\.bz2)?|.*\.tgz|.*\.zip|'
    r'.*\.pyc|.*\.snap|.*\.tsbuildinfo|.*\.gen\.(ts|js)|.*generated\.(ts|tsx|js))$', re.I)

CODE_EXT = {
    '.py': 'py', '.pyi': 'py',
    '.ts': 'ts', '.tsx': 'ts', '.mts': 'ts', '.cts': 'ts',
    '.js': 'js', '.jsx': 'js', '.mjs': 'js', '.cjs': 'js',
    '.sh': 'sh', '.bash': 'sh', '.zsh': 'sh',
}
TEXT_EXT = {'.md', '.json', '.yaml', '.yml', '.toml', '.txt', '.plist', '.service', '.timer', '.conf', '.ini', '.lua',
            '.sql', '.html', '.css', '.mdx'}
MAX_CODE_BYTES = 1536 * 1024   # t3code's ClaudeAdapterV2.ts is ~751 KB / 18k lines and must be sliceable
MAX_TEXT_BYTES = 256 * 1024

# High-confidence credential shapes: a file containing one is not indexed at all.
SECRET_RE = re.compile(
    rb'-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-ant-[A-Za-z0-9_\-]{20,}|\bsk-(proj-)?[A-Za-z0-9]{32,}|'
    rb'\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9\-]{20,}|'
    rb'\bAIza[0-9A-Za-z_\-]{35}\b|\bglpat-[A-Za-z0-9_\-]{20,}')

TEST_RE = re.compile(r'(^|/)(tests?|__tests__|spec|specs|fixtures?|__fixtures__|__mocks__|e2e)(/|$)|'
                     r'(^|/)(test_[^/]*\.py|[^/]*_test\.py|[^/]*\.(test|spec)\.[a-z]+|conftest\.py)$', re.I)


def skip_dir(name):
    return name in SKIP_DIRS or name.startswith('.env')


def path_allowed(relpath):
    """Path-only gate. relpath uses '/' separators."""
    parts = relpath.split('/')
    for d in parts[:-1]:
        if skip_dir(d):
            return False
    if SKIP_PATH_RE.search(relpath):
        return False
    if SKIP_NAME_RE.match(parts[-1]):
        return False
    if any(d.lower() in RECORDING_DIRS for d in parts[:-1]) and os.path.splitext(parts[-1])[1].lower() not in CODE_EXT:
        return False
    return True


def lang_for(relpath, head=b''):
    """'py' | 'ts' | 'js' | 'sh' | 'text' | None. head = first bytes, used for extensionless scripts."""
    base = relpath.rsplit('/', 1)[-1]
    ext = os.path.splitext(base)[1].lower()
    if ext in CODE_EXT:
        return CODE_EXT[ext]
    if ext in TEXT_EXT:
        return 'text'
    if not ext and head.startswith(b'#!'):
        line = head.split(b'\n', 1)[0]
        if b'python' in line:
            return 'py'
        if b'node' in line or b'bun' in line or b'deno' in line:
            return 'js'
        if b'sh' in line:
            return 'sh'
    return None


def maybe_lang(relpath):
    """Cheap pre-check before reading: known extension, or extensionless (needs a shebang peek)."""
    base = relpath.rsplit('/', 1)[-1]
    ext = os.path.splitext(base)[1].lower()
    if ext in CODE_EXT or ext in TEXT_EXT:
        return True
    return ext == '' and not base.startswith('.')


def is_code(relpath):
    """Code, or a build or service file that can start it: what search and the dead-code check read."""
    base = relpath.rsplit('/', 1)[-1]
    ext = os.path.splitext(base)[1].lower()
    return ext in CODE_EXT or ext in ('.yaml', '.yml', '.toml', '.plist', '.service', '.timer', '') or base == 'package.json'


def is_binary(data):
    return b'\x00' in data[:8192]


_SECRET_HINTS = (b'PRIVATE KEY', b'sk-', b'ghp_', b'gho_', b'ghu_', b'ghs_', b'ghr_', b'github_pat_', b'AKIA', b'xox',
                 b'AIza', b'glpat-')


def has_secret(data):
    if not any(x in data for x in _SECRET_HINTS):   # bytes.find is ~100x faster than the regex
        return False
    return SECRET_RE.search(data) is not None


def is_test(relpath):
    return TEST_RE.search(relpath) is not None


def max_bytes(lang):
    return MAX_TEXT_BYTES if lang == 'text' else MAX_CODE_BYTES
