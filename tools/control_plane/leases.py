"""Shared path and intent claims blackboard: one SQLite (WAL) list on the Mini over a bearer-token
HTTP API, with an HTTP-only client that retries once on transient failure and never writes a local
fallback database.

Privacy wall: leases hold only declared metadata (owner, machine, repo, path globs, short goal,
branch, PR). No prompt, transcript, credential, or client data.
"""

import contextlib
import functools
import hmac
import http.client
import http.server
import ipaddress
import json
import os
import posixpath
import re
import socket
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

VAULT = "/Volumes/SISO-STORAGE-VAULT/siso-control"
DEFAULT_PORT = 18441
DEFAULT_TTL_MIN = 60.0
DEFAULT_TIMEOUT_S = 2.5
GOAL_THRESHOLD = 0.45
MAX_GOAL = 200
MAX_PATHS = 64
MAX_BODY = 64 * 1024
SCOPE_SHARED = "shared_remote"
SCOPE_LOCAL = "local_only"
LOCAL_WARNING = "local-only SQLite store; does not prove cross-machine exclusivity"
UNREACHABLE_MSG = (
    "The claims server on the Mini did not answer. Nothing was recorded. "
    "Carry on, and claim again when it is back."
)
TAILSCALE_V4 = ipaddress.ip_network("100.64.0.0/10")
TAILSCALE_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
STOP = {
    "the",
    "and",
    "for",
    "with",
    "that",
    "this",
    "from",
    "into",
    "onto",
    "are",
    "was",
    "were",
    "has",
    "have",
    "had",
    "add",
    "fix",
    "use",
    "new",
    "make",
    "update",
    "using",
    "via",
    "per",
    "our",
    "your",
    "its",
    "not",
    "but",
    "all",
    "any",
    "can",
    "will",
    "just",
}
PUBLIC_KEYS = (
    "id",
    "owner",
    "machine",
    "repo",
    "paths",
    "goal",
    "branch",
    "pr",
    "work_id",
    "thread_id",
    "kind",
    "created_at_iso",
    "expires_at_iso",
    "expires_in_s",
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS leases (
  id TEXT PRIMARY KEY, owner TEXT NOT NULL, machine TEXT NOT NULL, repo TEXT NOT NULL,
  paths TEXT NOT NULL, goal TEXT NOT NULL, branch TEXT, pr TEXT, kind TEXT NOT NULL DEFAULT 'claimed',
  created_at REAL NOT NULL, heartbeat_at REAL NOT NULL, expires_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS leases_repo_idx ON leases(repo, expires_at);
CREATE TABLE IF NOT EXISTS lease_links (
  lease_id TEXT PRIMARY KEY, work_id TEXT, thread_id TEXT);
CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class LeaseError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class _TransientError(LeaseError):
    """Timeout, dropped connection, or 5xx response from the claims server."""


# ---------------------------------------------------------------- helpers


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def default_client_config():
    return os.path.expanduser("~/.config/siso-control/lease-client.json")


def default_db_path():
    if os.environ.get("SISO_LEASE_DB"):
        return os.environ["SISO_LEASE_DB"]
    with contextlib.suppress(OSError):
        if os.path.ismount("/Volumes/SISO-STORAGE-VAULT"):
            os.makedirs(VAULT, exist_ok=True)
            if os.access(VAULT, os.W_OK):
                return os.path.join(VAULT, "leases.sqlite")
    return os.path.expanduser("~/.local/state/siso-control/leases.sqlite")


@functools.lru_cache(maxsize=1024)
def repo_key(repo):
    """(org, name) in lower case. org is "" when the spelling does not say, as in "acme-app" or a folder path."""
    r = str(repo or "").strip().replace("\\", "/").rstrip("/").removesuffix(".git")
    parts = r.replace(":", "/").lower().split("/")
    name = parts[-1]
    org = parts[-2] if len(parts) > 1 and not r.startswith(("/", "~", ".")) else ""
    if name in ("siso-os", "siso-omarchy") and org in ("", "sisodias"):
        return "sisodias", "siso-omarchy"
    return org, name


def norm_repo(repo):
    """Canonical storage form ("org/name" or "name" in lower case) so all spellings store uniformly."""
    org, name = repo_key(repo)
    if not name:
        return str(repo or "").strip()
    return f"{org}/{name}" if org else name


def canonical_repo(repo):
    name = repo_key(repo)[1]
    return "siso-omarchy" if name == "siso-os" else name


def same_repo(a, b):
    """Agents write one repo as "acme-app", "ACME/acme-app" or its URL. All of them must clash."""
    (org_a, name_a), (org_b, name_b) = repo_key(a), repo_key(b)
    return bool(name_a) and name_a == name_b and (not org_a or not org_b or org_a == org_b)


def norm_path(p):
    p = re.sub(r"/+", "/", str(p).strip().replace("\\", "/"))
    return posixpath.normpath(p) if p else p


def split_paths(value):
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    paths = list(dict.fromkeys(p for p in map(norm_path, items) if p))
    if len(paths) > MAX_PATHS:  # the rest was dropped in silence, and whoever claimed it believed it was theirs
        raise LeaseError(f"{len(paths)} paths in one claim, at most {MAX_PATHS}: name a folder, or claim the rest on its own")
    return paths


@functools.lru_cache(maxsize=4096)
def path_pattern(path):
    """A claim as text with only `*` (anything, `/` too) and `?` (one character). `[id]` may be a folder's own name or a set of
    letters, so it stands for anything. Capitals do not count: on a Mac `A.ts` and `a.ts` are one file."""
    p = norm_path(path)
    return "*" if p in ("", ".") else re.sub(r"\[!?\]?[^\]]*\]", "*", p).lower()


def _some_path_fits_both(p, q):
    seen, todo = set(), [(0, 0)]
    while todo:
        at = todo.pop()
        if at in seen:
            continue
        seen.add(at)
        i, j = at
        a, b = p[i : i + 1], q[j : j + 1]
        if not a and not b:
            return True
        if a == "*":
            todo.append((i + 1, j))
            if b:
                todo.append((i, j + 1))
        elif b == "*":
            todo.append((i, j + 1))
            if a:
                todo.append((i + 1, j))
        elif a and b and (a == b or "?" in (a, b)):
            todo.append((i + 1, j + 1))
    return False


def patterns_clash(a, b):
    """Proved in proofs/claims-core (Rattle): False only when no path is covered by both, for every pair of patterns."""
    return any(_some_path_fits_both(p, q) for p, q in ((a, b), (a + "/*", b), (a, b + "/*")))


@functools.lru_cache(maxsize=65536)
def paths_overlap(a, b):
    """Is there a path that both claims cover? A claim covers what it matches and everything under that."""
    a, b = path_pattern(a), path_pattern(b)
    if a.startswith("/") != b.startswith("/"):  # nobody says where the repo is: a full path may end in the short one, or hold the repo
        a, b = (a, "*/" + b) if a.startswith("/") else ("*/" + a, b)
    return patterns_clash(a, b)


def overlapping_paths(pa, pb):
    return [[a, b] for a in pa for b in pb if paths_overlap(a, b)]


@functools.lru_cache(maxsize=1024)
def goal_words(goal):
    return frozenset(re.findall(r"[a-z0-9]{3,}", goal.lower())) - frozenset(STOP)


def goal_similarity(g1, g2):
    t1, t2 = goal_words(g1 or ""), goal_words(g2 or "")
    return (len(t1 & t2) / len(t1 | t2)) if (t1 and t2) else 0.0


def bind_scope(host):
    if host == "localhost":
        return "loopback"
    if not host or not isinstance(host, str):
        return "disallowed"
    try:
        ip = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return "disallowed"
    if ip.is_loopback:
        return "loopback"
    net = TAILSCALE_V4 if ip.version == 4 else TAILSCALE_V6
    return "tailscale" if ip in net else "disallowed"


def resolve_bind_host(host):
    h = (host or "127.0.0.1").strip()
    if h.lower() != "tailscale":
        return h
    env_ip = (os.environ.get("SISO_TAILSCALE_IP") or "").strip()
    if env_ip:
        if bind_scope(env_ip) != "tailscale":
            raise LeaseError(f"SISO_TAILSCALE_IP is not a valid Tailscale IP: {env_ip!r}", 403)
        return env_ip
    try:
        out = (
            subprocess.run(
                ["tailscale", "ip", "-4"], check=False, capture_output=True, text=True, timeout=3
            ).stdout
            or ""
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise LeaseError(f"cannot resolve Tailscale IP: {e}", 503)
    for line in out.splitlines():
        if bind_scope(line.strip()) == "tailscale":
            return line.strip()
    raise LeaseError("no active Tailscale IPv4 found; bring up Tailscale or bind 127.0.0.1", 503)


def read_token_file(path):
    p = os.path.expanduser(str(path))
    try:
        with open(p, encoding="utf-8") as f:
            raw = f.read()
    except OSError as e:
        raise LeaseError(f"cannot read lease token file {p}: {e.strerror or e}", 403)
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "=" in s:
            k, _, v = s.partition("=")
            if k.strip() not in ("SISO_CONTROL_TOKEN", "SISO_LEASE_TOKEN", "TOKEN", "BEARER_TOKEN"):
                continue
            s = v.strip().strip("'\"")
        if s:
            return s
    raise LeaseError(f"lease token file {p} is empty", 403)


def resolve_token(token=None, token_file=None):
    if token is not None:
        return str(token).strip()
    if os.environ.get("SISO_CONTROL_TOKEN"):
        return os.environ["SISO_CONTROL_TOKEN"].strip()
    tf = token_file or os.environ.get("SISO_CONTROL_TOKEN_FILE")
    return read_token_file(tf) if tf else None


def split_urls(value):
    if not value:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    return list(dict.fromkeys(str(u).strip().rstrip("/") for u in items if str(u).strip()))


def load_client_config(config_path=None):
    env_cfg = os.environ.get("SISO_LEASE_CONFIG")
    if config_path:
        p = os.path.expanduser(config_path)
    elif env_cfg is not None:
        if env_cfg.strip().lower() in ("", "0", "none", "off", "false"):
            return {}
        p = os.path.expanduser(env_cfg)
    else:
        p = None if os.environ.get("SISO_LEASE_DB") else default_client_config()
    if not p or not os.path.isfile(p):
        if config_path or env_cfg:
            raise LeaseError(f"lease client config not found: {p}", 503)
        return {}
    try:
        with open(p, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise LeaseError(f"invalid lease client config {p}: {e}", 503)
    if not isinstance(data, dict):
        raise LeaseError(f"lease client config {p} must be a JSON object", 503)
    return data


def safe_url(url):
    try:
        u = urllib.parse.urlsplit(url)
        host = f"[{u.hostname}]" if (u.hostname and ":" in u.hostname) else (u.hostname or "")
        return f"{u.scheme}://{host}" + (f":{u.port}" if u.port else "")
    except ValueError:
        return "invalid-url"


def row_to_lease(row, now=None):
    d = dict(row)
    d["paths"] = json.loads(d["paths"])
    d["created_at_iso"] = iso(d["created_at"])
    d["expires_at_iso"] = iso(d["expires_at"])
    d["expires_in_s"] = int(d["expires_at"] - now) if now is not None else None
    return d


def public(lease):
    return {k: lease[k] for k in PUBLIC_KEYS if k in lease}


def _merge_warning(a, b, drop_local=False):
    parts = []
    for text in (a, b):
        if not text:
            continue
        s = str(text)
        if drop_local:
            s = s.replace(LOCAL_WARNING, "")
        for piece in s.split("; "):
            piece = piece.strip("; ")
            if piece and piece not in parts:
                parts.append(piece)
    return "; ".join(parts) or None


def with_scope(res, scope):
    if isinstance(res, dict):
        drop_local = scope.get("scope") == SCOPE_SHARED
        prev = res.get("warning")
        res.update(scope)
        warning = _merge_warning(prev, scope.get("warning"), drop_local=drop_local)
        if warning:
            res["warning"] = warning
        else:
            res.pop("warning", None)
    return res


def _match_pair(pa, ga, pb, gb):
    return overlapping_paths(pa, pb), (goal_similarity(ga, gb) if (ga and gb) else 0.0)


def _is_db_busy(exc):
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


# ---------------------------------------------------------------- SQLite store


class LeaseStore:
    def __init__(self, db_path=None, coordinator_id=None, busy_timeout_s=10.0):
        self.db_path = db_path or default_db_path()
        self._lock = threading.Lock()
        self._busy_timeout_s = float(busy_timeout_s)
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            want = (coordinator_id or os.environ.get("SISO_LEASE_COORDINATOR_ID") or "").strip()
            row = c.execute("SELECT value FROM meta WHERE key='coordinator_id'").fetchone()
            if want:
                c.execute(
                    "INSERT INTO meta(key,value) VALUES('coordinator_id',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (want,),
                )
                self.coordinator_id = want
            elif row and row["value"]:
                self.coordinator_id = row["value"]
            else:
                cid = "coord-" + uuid.uuid4().hex[:12]
                c.execute("INSERT OR IGNORE INTO meta(key,value) VALUES('coordinator_id',?)", (cid,))
                r2 = c.execute("SELECT value FROM meta WHERE key='coordinator_id'").fetchone()
                self.coordinator_id = r2["value"] if r2 else cid

    @contextlib.contextmanager
    def _conn(self):
        with self._lock:
            c = sqlite3.connect(self.db_path, timeout=self._busy_timeout_s, isolation_level=None)
            c.row_factory = sqlite3.Row
            with contextlib.suppress(sqlite3.DatabaseError):
                c.execute("PRAGMA journal_mode=WAL")
            c.execute(f"PRAGMA busy_timeout={int(self._busy_timeout_s * 1000)}")
            try:
                yield c
            finally:
                c.close()

    def scope_info(self):
        coord = {
            "kind": "sqlite",
            "machine": socket.gethostname(),
            "id": self.coordinator_id,
            "vault": os.path.abspath(self.db_path).startswith(VAULT + "/"),
            "lease_url_set": bool(os.environ.get("SISO_LEASE_URL") or os.environ.get("SISO_LEASE_URLS")),
        }
        return {
            "scope": SCOPE_LOCAL,
            "shared": False,
            "authoritative": False,
            "warning": LOCAL_WARNING,
            "coordinator": coord,
        }

    def _reap(self, c, now):
        c.execute("DELETE FROM lease_links WHERE lease_id IN (SELECT id FROM leases WHERE expires_at <= ?)", (now,))
        return c.execute("DELETE FROM leases WHERE expires_at <= ?", (now,)).rowcount

    def _active(self, c, now, repo=None):
        rows = c.execute(
            "SELECT l.*, k.work_id, k.thread_id FROM leases l "
            "LEFT JOIN lease_links k ON k.lease_id = l.id "
            "WHERE l.expires_at > ? ORDER BY l.created_at",
            (now,),
        )
        return [row_to_lease(r, now) for r in rows if not repo or same_repo(r["repo"], repo)]

    @staticmethod
    def _conflicts(active, repo, paths, goal, owner):
        found = []
        for lease in active:
            if not same_repo(lease["repo"], repo) or (owner and lease["owner"] == owner):
                continue
            ov, sim = _match_pair(paths, goal, lease["paths"], lease["goal"])
            reasons = []
            if ov:
                reasons.append({"type": "path", "overlap": ov[:5]})
            if sim >= GOAL_THRESHOLD:
                reasons.append({"type": "goal", "similarity": round(sim, 2)})
            if reasons:
                item = public(lease)
                item["lease_id"] = item.pop("id")
                item["reasons"] = reasons
                found.append(item)
        return found

    @staticmethod
    def _overlaps(active):
        out = []
        for i, a in enumerate(active):
            for b in active[i + 1 :]:
                if a["owner"] == b["owner"] or not same_repo(a["repo"], b["repo"]):
                    continue
                ov, sim = _match_pair(a["paths"], a["goal"], b["paths"], b["goal"])
                if ov or sim >= GOAL_THRESHOLD:
                    entry = {
                        "lease_ids": [a["id"], b["id"]],
                        "owners": [a["owner"], b["owner"]],
                        "machines": [a["machine"], b["machine"]],
                        "repo": a["repo"],
                    }
                    if ov:
                        entry["paths"] = ov[:5]
                    if sim >= GOAL_THRESHOLD:
                        entry["goal_similarity"] = round(sim, 2)
                    out.append(entry)
        return out

    def claim(
        self,
        owner,
        machine,
        repo,
        paths,
        goal="",
        branch=None,
        pr=None,
        ttl_min=DEFAULT_TTL_MIN,
        force=False,
        now=None,
        lease_id=None,
        work_id=None,
        thread_id=None,
    ):
        if not owner or not repo:
            raise LeaseError("owner and repo are required")
        repo = norm_repo(repo)
        paths = split_paths(paths)
        goal = (goal or "").strip()[:MAX_GOAL]
        if not paths:
            raise LeaseError("at least one path (or '*') is required")
        now = time.time() if now is None else now
        machine = machine or socket.gethostname()
        ttl_s = max(0.05, float(ttl_min) * 60.0)
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                reaped = self._reap(c, now)
                active = self._active(c, now, repo)
                existing = (
                    c.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone() if lease_id else None
                )
                if existing and existing["owner"] != owner:
                    c.execute("COMMIT")
                    raise LeaseError(f"lease id {lease_id} already owned by {existing['owner']}", 409)
                conflicts = self._conflicts(active, repo, paths, goal, owner)
                if not existing and conflicts and not force:
                    c.execute("COMMIT")
                    return with_scope(
                        {"status": "conflict", "reaped": reaped, "conflicts": conflicts, "lease": None},
                        self.scope_info(),
                    )
                mine = (owner, paths, goal, "claimed")
                same = [x["id"] for x in active if (x["owner"], x["paths"], x["goal"], x["kind"]) == mine]
                if existing:
                    lid = existing["id"]
                else:
                    lid = same[0] if same else lease_id or ("ls-" + uuid.uuid4().hex[:12])
                c.execute(
                    "INSERT INTO leases(id,owner,machine,repo,paths,goal,branch,pr,kind,"
                    "created_at,heartbeat_at,expires_at) VALUES(?,?,?,?,?,?,?,?,'claimed',?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET heartbeat_at=excluded.heartbeat_at, "
                    "expires_at=excluded.expires_at, branch=COALESCE(excluded.branch,leases.branch), "
                    "pr=COALESCE(excluded.pr,leases.pr)",
                    (lid, owner, machine, repo, json.dumps(paths), goal, branch, pr, now, now, now + ttl_s),
                )
                if work_id is not None or thread_id is not None:
                    c.execute(
                        "INSERT INTO lease_links(lease_id, work_id, thread_id) VALUES(?,?,?) "
                        "ON CONFLICT(lease_id) DO UPDATE SET "
                        "work_id=COALESCE(excluded.work_id, lease_links.work_id), "
                        "thread_id=COALESCE(excluded.thread_id, lease_links.thread_id)",
                        (lid, work_id, thread_id),
                    )
                row = c.execute(
                    "SELECT l.*, k.work_id, k.thread_id FROM leases l "
                    "LEFT JOIN lease_links k ON k.lease_id = l.id WHERE l.id=?",
                    (lid,),
                ).fetchone()
                c.execute("COMMIT")
            except BaseException:
                if c.in_transaction:
                    c.execute("ROLLBACK")
                raise
        out = {
            "status": "ok",
            "reaped": reaped,
            "conflicts": conflicts,
            "lease": public(row_to_lease(row, now)),
        }
        if existing:
            out["idempotent"] = True
        if conflicts and force:
            out["forced"] = True
        return with_scope(out, self.scope_info())

    def check(self, repo, paths=None, goal=None, owner=None, branch=None, now=None):
        now = time.time() if now is None else now
        with self._conn() as c:
            active = self._active(c, now, repo)
            conflicts = self._conflicts(
                active, repo, split_paths(paths) or ["*"], (goal or "")[:MAX_GOAL], owner
            )
        return with_scope(
            {"status": "conflict" if conflicts else "ok", "conflicts": conflicts}, self.scope_info()
        )

    def heartbeat(self, lease_id, ttl_min=DEFAULT_TTL_MIN, now=None):
        now = time.time() if now is None else now
        ttl_s = max(0.05, float(ttl_min) * 60.0)
        with self._conn() as c:
            n = c.execute(
                "UPDATE leases SET heartbeat_at=?, expires_at=? WHERE id=? AND expires_at>?",
                (now, now + ttl_s, lease_id, now),
            ).rowcount
            row = c.execute("SELECT * FROM leases WHERE id=?", (lease_id,)).fetchone()
            if not n:
                raise LeaseError(f"lease {lease_id} not found or expired", 404)
            lease = row_to_lease(row, now)
            active = self._active(c, now, lease["repo"])
            conflicts = self._conflicts(active, lease["repo"], lease["paths"], lease["goal"], lease["owner"])
        out = {"status": "ok", "lease": public(lease)}
        if conflicts:
            owners = ", ".join(sorted({x["owner"] for x in conflicts}))
            out["conflicts"] = conflicts
            out["warning"] = f"lease {lease_id} overlaps {len(conflicts)} active claim(s): {owners}"
        return with_scope(out, self.scope_info())

    def release(self, lease_id=None, owner=None, repo=None, now=None):
        if not lease_id and not owner:
            raise LeaseError("release needs an id or an owner")
        with self._conn() as c:
            ids = [
                (r["id"],)
                for r in c.execute("SELECT id, owner, repo FROM leases")
                if (not lease_id or r["id"] == lease_id)
                and (not owner or r["owner"] == owner)
                and (not repo or same_repo(r["repo"], repo))
            ]
            if ids:
                c.executemany("DELETE FROM lease_links WHERE lease_id=?", ids)
            n = c.executemany("DELETE FROM leases WHERE id=?", ids).rowcount if ids else 0
        return with_scope({"status": "ok" if n else "not_found", "released": n}, self.scope_info())

    def list(self, repo=None, include_expired=False, now=None):
        now = time.time() if now is None else now
        with self._conn() as c:
            if include_expired:
                found = c.execute(
                    "SELECT l.*, k.work_id, k.thread_id FROM leases l "
                    "LEFT JOIN lease_links k ON k.lease_id = l.id ORDER BY l.created_at"
                )
                rows = [row_to_lease(r, now) for r in found if not repo or same_repo(r["repo"], repo)]
                active = [r for r in rows if r["expires_at"] > now]
            else:
                self._reap(c, now)
                rows = active = self._active(c, now, repo)
        overlaps = self._overlaps(active)
        out = {"status": "ok", "count": len(rows), "leases": [public(r) for r in rows]}
        if overlaps:
            out["overlaps"] = overlaps
            out["warning"] = f"{len(overlaps)} overlapping active claim(s)"
        return with_scope(out, self.scope_info())

    def dispatch(self, op, p, now=None):
        p = p or {}
        if op == "claim":
            return self.claim(
                p.get("owner"),
                p.get("machine"),
                p.get("repo"),
                p.get("paths"),
                p.get("goal", ""),
                p.get("branch"),
                p.get("pr"),
                float(p.get("ttl_min", DEFAULT_TTL_MIN)),
                bool(p.get("force")),
                now=now,
                lease_id=p.get("id") or p.get("lease_id"),
                work_id=p.get("work_id"),
                thread_id=p.get("thread_id"),
            )
        if op == "check":
            return self.check(
                p.get("repo"), p.get("paths"), p.get("goal"), p.get("owner"), p.get("branch"), now=now
            )
        if op == "heartbeat":
            return self.heartbeat(
                p.get("id") or p.get("lease_id"), float(p.get("ttl_min", DEFAULT_TTL_MIN)), now=now
            )
        if op == "release":
            return self.release(p.get("id") or p.get("lease_id"), p.get("owner"), p.get("repo"), now=now)
        if op == "list":
            return self.list(p.get("repo"), bool(p.get("include_expired")), now=now)
        raise LeaseError(f"unknown operation {op}", 404)


# ---------------------------------------------------------------- HTTP client


class RemoteStore:
    """HTTP-only client for the shared claims list on the Mini.

    Tries once, retries once on timeout, dropped connection, or 5xx, and otherwise raises
    LeaseError(UNREACHABLE_MSG, 503). Never opens or writes a local SQLite database.
    """

    def __init__(
        self,
        url,
        token=None,
        urls=None,
        expected_coordinator=None,
        timeout=DEFAULT_TIMEOUT_S,
        token_file=None,
    ):
        all_urls = split_urls(url) or split_urls(urls)
        if not all_urls:
            raise LeaseError("RemoteStore requires a lease server URL", 400)
        self.url = all_urls[0]
        self.token = resolve_token(token, token_file)
        self.expected_coordinator = (expected_coordinator or "").strip() or None
        self.timeout = float(timeout)

    def scope_info(self, server_coord=None):
        coord = {"kind": "http", "url": safe_url(self.url)}
        if isinstance(server_coord, dict):
            for key in ("id", "machine", "bind_scope"):
                if server_coord.get(key):
                    coord[key] = str(server_coord[key])[:80]
        return {"scope": SCOPE_SHARED, "shared": True, "authoritative": True, "coordinator": coord}

    def _req_one(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        if self.token:
            req.add_header("Authorization", "Bearer " + self.token)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read())
            except ValueError:
                payload = {}
            finally:
                e.close()
            if e.code == 409 and payload.get("status") == "conflict":
                return payload
            err_cls = _TransientError if 500 <= e.code < 600 else LeaseError
            raise err_cls(payload.get("error") or f"HTTP {e.code}", e.code)
        except (urllib.error.URLError, http.client.HTTPException, OSError, TimeoutError) as e:
            raise _TransientError(f"lease server unreachable at {safe_url(self.url)}: {e}", 503)

    def _req(self, method, path, body=None):
        for attempt in range(2):
            try:
                res = self._req_one(method, path, body)
                if self.expected_coordinator and isinstance(res, dict):
                    coord = res.get("coordinator") if isinstance(res.get("coordinator"), dict) else {}
                    cid = coord.get("id") or res.get("coordinator_id")
                    mach = coord.get("machine") or res.get("machine")
                    if cid != self.expected_coordinator and mach != self.expected_coordinator:
                        raise LeaseError(
                            f"coordinator identity mismatch at {safe_url(self.url)}: "
                            f"expected {self.expected_coordinator!r}, got id={cid!r} machine={mach!r}",
                            503,
                        )
                return res
            except _TransientError:
                if attempt == 1:
                    raise LeaseError(UNREACHABLE_MSG, 503) from None

    def dispatch(self, op, p):
        p = dict(p or {})
        if op == "claim":
            p["id"] = p.pop("lease_id", None) or p.get("id") or ("ls-" + uuid.uuid4().hex[:12])
            if p.get("goal") is None:
                p["goal"] = ""
        elif op in ("heartbeat", "release") and "lease_id" in p and "id" not in p:
            p["id"] = p.pop("lease_id")
        if op == "list":
            params = [("repo", p.get("repo")), ("include_expired", "1" if p.get("include_expired") else None)]
            qs = "&".join(f"{k}={urllib.parse.quote(str(v), safe='')}" for k, v in params if v)
            res = self._req("GET", "/leases" + (f"?{qs}" if qs else ""))
        else:
            if self.expected_coordinator and "expected_coordinator" not in p:
                p["expected_coordinator"] = self.expected_coordinator
            res = self._req("POST", "/" + op, p)
        server_coord = res.get("coordinator") if isinstance(res, dict) else None
        return with_scope(res, self.scope_info(server_coord))

    def claim(
        self,
        owner=None,
        machine=None,
        repo=None,
        paths=None,
        goal="",
        branch=None,
        pr=None,
        ttl_min=DEFAULT_TTL_MIN,
        force=False,
        lease_id=None,
        id=None,
    ):
        return self.dispatch(
            "claim",
            {
                "owner": owner,
                "machine": machine or socket.gethostname(),
                "repo": repo,
                "paths": paths,
                "goal": goal,
                "branch": branch,
                "pr": pr,
                "ttl_min": ttl_min,
                "force": force,
                "id": id or lease_id,
            },
        )

    def check(self, repo=None, paths=None, goal=None, owner=None, branch=None):
        return self.dispatch(
            "check", {"repo": repo, "paths": paths, "goal": goal, "owner": owner, "branch": branch}
        )

    def heartbeat(self, lease_id=None, ttl_min=DEFAULT_TTL_MIN, id=None):
        return self.dispatch("heartbeat", {"id": id or lease_id, "ttl_min": ttl_min})

    def release(self, lease_id=None, owner=None, repo=None, id=None):
        return self.dispatch("release", {"id": id or lease_id, "owner": owner, "repo": repo})

    def list(self, repo=None, include_expired=False):
        return self.dispatch("list", {"repo": repo, "include_expired": include_expired})

    def health(self):
        res = self._req("GET", "/health")
        if isinstance(res, dict):
            res.setdefault("scope", SCOPE_SHARED)
            res.setdefault("shared", True)
            res.setdefault("url", safe_url(self.url))
        return res


def get_store(db=None, url=None, token=None, token_file=None, expected_coordinator=None, config_path=None):
    cfg = {} if (db and not config_path) else load_client_config(config_path)
    urls = (
        split_urls(url)
        or split_urls(os.environ.get("SISO_LEASE_URL"))
        or split_urls(os.environ.get("SISO_LEASE_URLS"))
        or split_urls(cfg.get("urls"))
        or split_urls(cfg.get("url"))
    )
    if urls:
        return RemoteStore(
            urls[0],
            resolve_token(token, token_file or cfg.get("token_file")),
            expected_coordinator=expected_coordinator
            or os.environ.get("SISO_LEASE_COORDINATOR_ID")
            or cfg.get("expected_coordinator"),
            timeout=float(
                os.environ.get("SISO_LEASE_TIMEOUT_S") or cfg.get("timeout_s") or DEFAULT_TIMEOUT_S
            ),
        )
    explicit_db = db or os.environ.get("SISO_LEASE_DB")
    if explicit_db:
        return LeaseStore(explicit_db)
    raise LeaseError(
        f"this machine is not connected to the shared claims server ({default_client_config()} "
        "not found and SISO_LEASE_URL is unset). Connect it by creating "
        "~/.config/siso-control/lease-client.json with url and token_file (or setting SISO_LEASE_URL), "
        "or pass --db / SISO_LEASE_DB for an explicit local store.",
        503,
    )


# ---------------------------------------------------------------- HTTP server


def make_handler(store, token, bind_host="127.0.0.1"):
    scope_tag = bind_scope(bind_host)

    class H(http.server.BaseHTTPRequestHandler):
        server_version = "siso-lease-plane"

        def log_message(self, *args):
            pass

        def _authed(self):
            if not token:
                return True
            got = self.headers.get("Authorization", "").encode()
            return hmac.compare_digest(got, ("Bearer " + token).encode())

        def _coord(self):
            return {
                "kind": "http",
                "service": "siso-lease-plane",
                "id": store.coordinator_id,
                "machine": socket.gethostname(),
                "bind_scope": scope_tag,
            }

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self, op, payload):
            payload = dict(payload or {})
            exp = payload.get("expected_coordinator")
            if exp and exp not in (store.coordinator_id, socket.gethostname()):
                return self._send(
                    409,
                    {
                        "error": f"coordinator identity mismatch: expected {exp!r}, got {store.coordinator_id!r}",
                        "coordinator": self._coord(),
                    },
                )
            try:
                res = store.dispatch(op, payload)
            except LeaseError as e:
                return self._send(e.status, {"error": str(e), "coordinator": self._coord()})
            except sqlite3.OperationalError as e:
                if _is_db_busy(e):
                    return self._send(
                        503, {"error": "lease database busy; retry", "coordinator": self._coord()}
                    )
                return self._send(400, {"error": f"bad request: {type(e).__name__}"})
            except (ValueError, TypeError, sqlite3.Error) as e:
                return self._send(400, {"error": f"bad request: {type(e).__name__}"})
            res = with_scope(
                res,
                {"scope": SCOPE_SHARED, "shared": True, "authoritative": True, "coordinator": self._coord()},
            )
            self._send(409 if res.get("status") == "conflict" else 200, res)

        def do_GET(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            path, _, qs = self.path.partition("?")
            q = {
                k: urllib.parse.unquote(v) for k, v in (kv.split("=", 1) for kv in qs.split("&") if "=" in kv)
            }
            if path == "/health":
                return self._send(
                    200,
                    {
                        "status": "ok",
                        "service": "siso-lease-plane",
                        "coordinator_id": store.coordinator_id,
                        "machine": socket.gethostname(),
                        "bind_scope": scope_tag,
                        "coordinator": self._coord(),
                        "now": iso(time.time()),
                    },
                )
            if path == "/leases":
                return self._handle(
                    "list", {"repo": q.get("repo"), "include_expired": q.get("include_expired") == "1"}
                )
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._authed():
                return self._send(401, {"error": "unauthorized"})
            op = self.path.partition("?")[0].lstrip("/")
            if op not in ("claim", "check", "release", "heartbeat"):
                return self._send(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length") or 0)
                if n > MAX_BODY:
                    return self._send(413, {"error": "body too large"})
                payload = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "invalid JSON"})
            self._handle(op, payload)

    return H


def make_server(store, host="127.0.0.1", port=DEFAULT_PORT, token=None, token_file=None):
    host = resolve_bind_host(host)
    token = resolve_token(token, token_file)
    scope = bind_scope(host)
    if scope != "loopback" and not token:
        raise LeaseError("refusing to bind non-loopback address without SISO_CONTROL_TOKEN", 403)
    if scope == "disallowed":
        raise LeaseError(
            f"refusing to bind non-loopback/non-Tailscale host {host!r}; "
            "bind loopback or a Tailscale IP (100.64.0.0/10, fd7a:115c:a1e0::/48)",
            403,
        )

    class _Server(http.server.ThreadingHTTPServer):
        address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        allow_reuse_address = True
        daemon_threads = True
        request_queue_size = 128

    return _Server((host, port), make_handler(store, token, bind_host=host))
