"""Zero-turn context compiler: one deterministic, byte-budgeted Turn-0 bundle for a set of paths and/or symbols.

A fresh agent spends ~25 requests orienting (grep, read, git log, find the test, find the check command) before its
first useful edit. compile_bundle() does that orientation locally in one shot, with zero network and zero LLM tokens:

  * definitions of each symbol (signature + short code frame), its 1-hop callers and callees, and the test files that
    exercise it: from the siso-codegraph SQLite index when the repo is indexed (opened read-only; line numbers are
    re-validated against the working tree), else a `git grep` slice;
  * the last 5 commits (`git log --oneline`) touching the resolved files: the scars;
  * active siso-control leases whose paths overlap them (lease DB opened read-only; never claims, reaps or writes);
  * the nearest AGENTS.md / module.json check command and the exact targeted test invocation.

Sections are filled greedily in priority order until --budget-bytes is reached, so the same inputs always produce the
same bundle. Privacy walls (tools/codegraph/filters.py): secret-shaped values are redacted from every emitted line,
and .credentials/, .env*, key files, frozen trees and client/private data never appear; a frozen repo is refused. Which trees
are frozen is in the private overlay. Without those walls a private checkout refuses to compile anything.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
TOOLS = os.path.dirname(HERE)
if TOOLS not in sys.path:
    sys.path.insert(0, TOOLS)

from control_plane.overlay import overlay_root

try:   # reuse the codegraph walls when present; the fallbacks below keep this module portable
    from codegraph import filters as _F, query as _Q
except Exception:
    if overlay_root() is not None:   # a private checkout: its client walls are in codegraph.filters, so never go on without
        raise
    _F = _Q = None

try:
    from control_plane import leases as _L
except Exception:   # pragma: no cover - exercised only outside siso-omarchy
    _L = None

SCHEMA = "siso.context-bundle/1"
DEFAULT_BUDGET = 8000
DEFAULT_RECENT_HOURS = 48
MAX_AUTO_FILES = 12
SCARS = 5
MAX_DEFS, MAX_CALLERS, MAX_CALLEES, MAX_TESTS, MAX_LEASES = 4, 12, 12, 6, 12
FRAME_LINES = 10
FROZEN_RE = _F.FROZEN_RE if _F else re.compile(r"(?!)")   # trees that never enter a bundle, by path or branch
WORKTREE_ROOTS = _F.PRIVATE["worktree_roots"] if _F else []
REPO_ALIASES = {"siso-omarchy": "siso-os", "sisodias/siso-omarchy": "siso-os"}

_SECRET_LINE_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\bsk-ant-[A-Za-z0-9_\-]{20,}|\bsk-(?:proj-)?[A-Za-z0-9]{32,}|"
    r"\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bAKIA[0-9A-Z]{16}\b|\bxox[baprs]-[A-Za-z0-9\-]{20,}|"
    r"\bAIza[0-9A-Za-z_\-]{35}\b|\bglpat-[A-Za-z0-9_\-]{20,}")
_SECRET_ASSIGN_RE = re.compile(
    r"""((?:api[_-]?key|secret|token|passw(?:or)?d|private[_-]?key|auth)[\w-]*["']?\s*[:=]\s*)(["'])([^"'\s]{8,})\2""",
    re.I)
_PRIVATE_PATH_RE = re.compile(r"(^|/)(\.?credentials?|\.secrets?|secrets|personal|\.env[^/]*|id_(rsa|dsa|ecdsa|ed25519)"
                              r"|[^/]*\.(pem|key|p12|pfx|kdbx))(/|$)", re.I)
_PY_DEF = r"^\s*(?:async\s+)?(?:def|class)\s+{n}\b"
_JS_DEF = (r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function\*?\s+{n}\b|class\s+{n}\b|(?:const|let|var)\s+{n}\s*[=:]"
           r"|(?:interface|type|enum)\s+{n}\b)")
_SH_DEF = r"^\s*(?:function\s+)?{n}\s*\(\)"
_KEYWORDS = set("""if for while return print len str int dict list set tuple range isinstance super self cls not and or
in is lambda yield await async new typeof function catch switch throw else elif with assert del pass import from""".split())


# ------------------------------------------------------------------ walls

def path_allowed(rel):
    rel = rel.replace(os.sep, "/")
    if FROZEN_RE.search(rel) or _PRIVATE_PATH_RE.search(rel):
        return False
    if _F is not None:
        return _F.path_allowed(rel)
    return True


def redact(text):
    text = _SECRET_LINE_RE.sub("[REDACTED]", text)
    return _SECRET_ASSIGN_RE.sub(lambda m: m.group(1) + m.group(2) + "[REDACTED]" + m.group(2), text)


# ------------------------------------------------------------------ git helpers

def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C", "GIT_PAGER": "cat", "PAGER": "cat", "LESS": "-FRX"})
    return env


def _git(repo, *args, timeout=10):
    try:
        p = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=timeout, env=_env())
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return p.stdout if p.returncode in (0, 1) else ""


def resolve_repo(spec):
    """A path, or a codegraph registry name (siso-os, t3code, ...). Refuses a frozen tree."""
    path = os.path.abspath(os.path.expanduser(spec))
    if not os.path.isdir(path):
        path = None
        name = REPO_ALIASES.get(spec, spec)
        home = os.path.expanduser("~")
        for cand in (os.path.join(home, "Projects", spec), os.path.join(home, "Projects", name),
                     os.path.join(home, "SISO_Workspace", "_data", "worktrees", spec, "main"),
                     os.path.join(home, "SISO_Workspace", "_data", "worktrees", name, "main"),
                     *(os.path.join(home, d, spec, "main") for d in WORKTREE_ROOTS)):
            if os.path.isdir(os.path.join(cand, ".git")) or os.path.isfile(os.path.join(cand, ".git")):
                path = cand   # fast path: the canonical lanes, without the registry's per-repo git probes
                break
        try:
            if path is None:
                from codegraph import config as C
                for r in C.default_registry():
                    if r["name"] == spec or r["name"] == REPO_ALIASES.get(spec):
                        path = r["root"]
                        break
        except Exception:
            pass
        if path is None:
            raise ValueError(f"no such repo path or registry name: {spec}")
    top = _git(path, "rev-parse", "--show-toplevel").strip()
    if not top:
        raise ValueError(f"not a git repository: {path}")
    if FROZEN_RE.search(os.path.realpath(top)) or FROZEN_RE.search(_git(top, "branch", "--show-current")):
        raise ValueError("refused: this repo is frozen and never enters a context bundle")
    return top


def repo_slug(repo):
    url = _git(repo, "config", "--get", "remote.origin.url").strip()
    m = re.search(r"[:/]([^/:]+/[^/]+?)(?:\.git)?$", url)
    return m.group(1) if m else os.path.basename(repo)


# ------------------------------------------------------------------ codegraph (read-only)

def _codegraph_dbs(override=None):
    """Candidate index files, best first. An override ('' = none) or $SISO_CODEGRAPH_DB is the only candidate."""
    if override is not None:
        return [override] if override else []
    env = os.environ.get("SISO_CODEGRAPH_DB")
    if env:
        return [env]
    return ["/Volumes/SISO-STORAGE-VAULT/SISO-VAULT/_data/siso-codegraph/index.sqlite",
            os.path.expanduser("~/.cache/siso-codegraph/index.sqlite")]


class Index:
    """Read-only view of the codegraph index for one repo, or a null object when the repo is unindexed. Tries each
    candidate DB (the vault copy can exist but be unreadable under macOS privacy) and keeps the first that has it."""

    def __init__(self, repo, slug, db=None):
        self.con, self.name = None, None
        real = os.path.realpath(repo)
        names = {slug, slug.split("/")[-1], REPO_ALIASES.get(slug), REPO_ALIASES.get(slug.split("/")[-1]),
                 os.path.basename(real)}
        for path in _codegraph_dbs(db):
            try:
                if not os.path.isfile(path):
                    continue
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
                con.row_factory = sqlite3.Row
                rows = con.execute("SELECT name, root FROM repos").fetchall()
            except (sqlite3.Error, OSError):
                continue
            name = next((r["name"] for r in rows if os.path.realpath(r["root"]) == real), None) or \
                next((r["name"] for r in rows if r["name"] in names), None)
            if name:
                self.con, self.name = con, name
                if db is None and _Q:   # lookups use another index since 25 Dec 2026, so nobody else keeps this one fresh
                    _Q.refresh_behind(con, path, max_age=3600)
                return
            con.close()

    def __bool__(self):
        return self.con is not None

    def q(self, sql, *args):
        try:
            return self.con.execute(sql, args).fetchall()
        except sqlite3.Error:
            return []

    def close(self):
        if self.con:
            self.con.close()


# ------------------------------------------------------------------ file helpers

_FILE_CACHE = {}


def _lines(repo, rel):
    key = (repo, rel)
    if key not in _FILE_CACHE:
        try:
            with open(os.path.join(repo, rel), encoding="utf-8", errors="replace") as fh:
                _FILE_CACHE[key] = fh.read().split("\n")
        except OSError:
            _FILE_CACHE[key] = []
    return _FILE_CACHE[key]


def _lang(rel):
    ext = os.path.splitext(rel)[1].lower()
    if ext in (".py", ".pyi"):
        return "py"
    if ext in (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        return "js"
    if ext in (".sh", ".bash", ".zsh"):
        return "sh"
    return None


def _def_regex(name, lang=None):
    n = re.escape(name)
    pats = {"py": [_PY_DEF], "js": [_JS_DEF], "sh": [_SH_DEF]}.get(lang, [_PY_DEF, _JS_DEF, _SH_DEF])
    return re.compile("|".join(p.format(n=n) for p in pats))


def _block_end(lines, start):
    """End line (1-based) of the def starting at `start`: by indentation for Python, by brace depth otherwise."""
    first = lines[start - 1]
    ind = len(first) - len(first.lstrip())
    if first.rstrip().endswith(":") or re.match(r"\s*(async\s+)?(def|class)\b", first):
        end = start
        for i in range(start, min(len(lines), start + 400)):
            ln = lines[i]
            if ln.strip() and (len(ln) - len(ln.lstrip())) <= ind and not ln.lstrip().startswith((")", "#")):
                break
            end = i + 1
        while end > start and not lines[end - 1].strip():   # trailing blank lines belong to nobody
            end -= 1
        return end
    depth, seen = 0, False
    for i in range(start - 1, min(len(lines), start + 400)):
        s = re.sub(r"(['\"`]).*?\1", "", lines[i])
        depth += s.count("{") - s.count("}")
        seen = seen or "{" in s
        if seen and depth <= 0:
            return i + 1
    return start


def is_test_path(rel):
    if _F is not None:
        return _F.is_test(rel) and "fixture" not in rel.lower()
    return bool(re.search(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.py$|\.(test|spec)\.[a-z]+$",
                          rel))


# ------------------------------------------------------------------ slices

def find_definitions(repo, idx, name):
    out = []
    if idx:
        rows = idx.q("SELECT relpath, kind, start_line, end_line, signature FROM symbols WHERE repo=? AND "
                     "(name=? OR qname=?) ORDER BY is_test, relpath, start_line LIMIT 20", idx.name, name, name)
        for r in rows:
            rel = r["relpath"]
            if not path_allowed(rel):
                continue
            lines = _lines(repo, rel)
            start = r["start_line"]
            short = name.split(".")[-1]
            if not (0 < start <= len(lines) and re.search(r"\b" + re.escape(short) + r"\b", lines[start - 1])):
                rx = _def_regex(short, _lang(rel))
                start = next((i + 1 for i, ln in enumerate(lines) if rx.search(ln)), None)   # index is stale here
                if not start:
                    continue
                end = _block_end(lines, start)
            else:
                end = max(start, min(r["end_line"], len(lines)))
            out.append({"path": rel, "line": start, "end": end, "kind": r["kind"], "source": "codegraph"})
    if not out:
        short = name.split(".")[-1]
        rx = _def_regex(short)
        # git grep -E has no \s / \b on every platform build; use -P when available, else a loose word match then
        # filter in Python with the strict regex.
        raw = _git(repo, "grep", "-n", "-I", "-w", "-e", short)
        if not any(rx.search(ln.split(":", 2)[-1]) for ln in raw.splitlines()):   # new, not-yet-committed file
            raw = _git(repo, "grep", "-n", "-I", "-w", "--untracked", "-e", short)
        for ln in raw.splitlines():
            parts = ln.split(":", 2)
            if len(parts) < 3 or not path_allowed(parts[0]) or not rx.search(parts[2]):
                continue
            rel, line = parts[0], int(parts[1])
            out.append({"path": rel, "line": line, "end": _block_end(_lines(repo, rel), line),
                        "kind": "definition", "source": "git-grep"})
    out.sort(key=lambda d: (is_test_path(d["path"]), d["path"], d["line"]))
    seen, uniq = set(), []
    for d in out:
        if (d["path"], d["line"]) not in seen:
            seen.add((d["path"], d["line"]))
            uniq.append(d)
    return uniq[:MAX_DEFS]


def _enclosing(lines, lineno):
    rx = re.compile(r"^\s*(?:async\s+)?(?:def|class|function\*?)\s+([A-Za-z_$][\w$]*)|"
                    r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\(|"
                    r"^\s*([A-Za-z_][\w]*)\s*\(\)\s*\{")
    for i in range(min(lineno, len(lines)) - 1, -1, -1):
        m = rx.match(lines[i])
        if m:
            return next(g for g in m.groups() if g)
    return "<module>"


def find_callers(repo, idx, name, defs):
    short = name.split(".")[-1]
    def_lines = {(d["path"], d["line"]) for d in defs}
    out = []
    if idx:
        for r in idx.q("SELECT relpath, caller, line FROM refs WHERE repo=? AND callee=? ORDER BY relpath, line "
                       "LIMIT 200", idx.name, short):
            if path_allowed(r["relpath"]):
                out.append({"path": r["relpath"], "line": r["line"], "caller": r["caller"] or "<module>"})
    if not out:
        rx = re.compile(r"\b" + re.escape(short) + r"\s*\(")
        for ln in _git(repo, "grep", "-n", "-I", "-w", "-e", short).splitlines()[:400]:
            parts = ln.split(":", 2)
            if len(parts) < 3 or not path_allowed(parts[0]):
                continue
            rel, line = parts[0], int(parts[1])
            if (rel, line) in def_lines or not rx.search(parts[2]):
                continue
            out.append({"path": rel, "line": line, "caller": _enclosing(_lines(repo, rel), line)})
    out = [c for c in out if (c["path"], c["line"]) not in def_lines and c["caller"] != short]
    out.sort(key=lambda c: (is_test_path(c["path"]), c["path"], c["line"]))
    return out


def find_callees(repo, idx, name, d):
    short = name.split(".")[-1]
    names = []
    if idx:
        for r in idx.q("SELECT DISTINCT r.callee FROM refs r JOIN files f ON f.id=r.file_id WHERE f.repo=? AND "
                       "f.relpath=? AND r.line BETWEEN ? AND ? ORDER BY r.line", idx.name, d["path"], d["line"],
                       d["end"]):
            names.append(r["callee"])
    if not names:
        body = "\n".join(_lines(repo, d["path"])[d["line"]:d["end"]])
        body = re.sub(r"(['\"`])(?:\\.|(?!\1).)*\1", "", body)
        names = re.findall(r"(?<![\w$.])([A-Za-z_$][\w$]*)\s*\(", body)
        names += re.findall(r"\.([A-Za-z_$][\w$]*)\s*\(", body)
    seen, out = set(), []
    for n in names:
        n = n.split(".")[-1]
        if n in seen or n in _KEYWORDS or n == short or len(n) < 2:
            continue
        seen.add(n)
        out.append(n)
    return out[:MAX_CALLEES]


def find_tests(repo, idx, terms, files):
    """Test files that mention any symbol, or the stem of any target file."""
    stems = {os.path.splitext(os.path.basename(f))[0].replace("-", "_") for f in files}
    stems |= {os.path.basename(f) for f in files if "." not in os.path.basename(f)}
    needles = sorted({t.split(".")[-1] for t in terms} | {s for s in stems if len(s) > 2})
    hits = {}
    if needles:
        args = ["grep", "-l", "-I", "-w"]
        for n in needles:
            args += ["-e", n]
        for rel in _git(repo, *args).splitlines():
            if is_test_path(rel) and path_allowed(rel) and _lang(rel):
                hits[rel] = 0
    for rel in list(hits) + [f for f in files if is_test_path(f)]:
        base = os.path.splitext(os.path.basename(rel))[0].lower()
        score = 0 if any(s.lower() in base for s in stems) else 1   # name match first
        hits[rel] = score
    for f in files:
        if is_test_path(f):
            hits[f] = -1
    return [r for r, _ in sorted(hits.items(), key=lambda kv: (kv[1], kv[0]))][:MAX_TESTS]


def test_invocation(repo, rel):
    ext = os.path.splitext(rel)[1].lower()
    head = "\n".join(_lines(repo, rel)[:60])
    if ext == ".py":
        if "import unittest" in head or "from unittest" in head:
            return f"python3 -m unittest {rel}"
        return f"python3 -m pytest -q {rel}"
    if ext in (".ts", ".tsx", ".mts", ".js", ".mjs", ".cjs", ".jsx"):
        if re.search(r"from ['\"]vitest['\"]", head):
            return f"npx vitest run {rel}"
        if re.search(r"from ['\"]bun:test['\"]", head):
            return f"bun test {rel}"
        flag = "--experimental-strip-types " if ext in (".ts", ".mts") else ""
        return f"node {flag}--test {rel}"
    if ext == ".sh":
        return f"bash {rel}"
    return None


def nearest_checks(repo, files):
    """Closest AGENTS.md / module.json above the files: module.json `check`/`test` keys, else the first backticked
    command in AGENTS.md that runs a test or check."""
    out, seen = [], set()
    for f in files:
        d = os.path.dirname(f)
        while True:
            for name in ("module.json", "AGENTS.md"):
                rel = os.path.join(d, name) if d else name
                if rel in seen or not os.path.isfile(os.path.join(repo, rel)):
                    continue
                seen.add(rel)
                cmd = None
                if name == "module.json":
                    try:
                        with open(os.path.join(repo, rel)) as fh:
                            data = json.load(fh)
                        for k in ("check", "verify", "test", "checks"):
                            v = data.get(k) if isinstance(data, dict) else None
                            if isinstance(v, list):
                                v = " && ".join(map(str, v))
                            if isinstance(v, dict):
                                v = v.get("cmd") or v.get("command")
                            if v:
                                cmd = str(v)
                                break
                    except (OSError, ValueError):
                        pass
                else:
                    for ln in _lines(repo, rel)[:200]:
                        m = re.search(r"`([^`\n]{4,160}(?:unittest|pytest|vitest|node --test|npm (?:run )?test|"
                                      r"pnpm (?:run )?(?:test|check)|make (?:test|check)|"
                                      r"bun test|cargo test|go test)[^`\n]*)`", ln)
                        if m:
                            cmd = m.group(1)
                            break
                if cmd:
                    out.append({"from": rel, "cmd": cmd})
            if not d:
                break
            d = os.path.dirname(d)
    return out[:4]


def _lease_dbs(override=None):
    """Candidate lease SQLite files (opened read-only; never creates, writes, or touches the network)."""
    if override is not None:
        return [override] if override else []
    env = os.environ.get("SISO_LEASE_DB")
    if env:
        return [env]
    return ["/Volumes/SISO-STORAGE-VAULT/siso-control/leases.sqlite",
            os.path.expanduser("~/.local/state/siso-control/leases.sqlite")]


def _same_repo(a, b):
    if _L is not None:
        return _L.same_repo(a, b)
    na = str(a or "").rstrip("/").removesuffix(".git").split("/")[-1].lower()
    nb = str(b or "").rstrip("/").removesuffix(".git").split("/")[-1].lower()
    return bool(na) and na == nb


def _paths_overlap(pa, pb):
    if _L is not None:
        return _L.overlapping_paths(pa, pb)
    return [[a, b] for a in pa for b in pb if a == b or b == "*" or a == "*"]


def _goal_sim(g1, g2):
    if _L is not None:
        return _L.goal_similarity(g1, g2)
    return 0.0


def find_overlapping_leases(slug, touched, goal=None, lease_db=None, now=None, include_repo_active=False):
    """Read-only lookup of active leases on this repo whose paths overlap `touched` or whose goal matches `goal`.
    Opens SQLite with `?mode=ro`; never writes, reaps, creates files, or makes network requests."""
    ts = float(now) if now is not None else time.time()
    threshold = _L.GOAL_THRESHOLD if _L is not None else 0.45
    for path in _lease_dbs(lease_db):
        if not os.path.isfile(path):
            continue
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
            con.row_factory = sqlite3.Row
            rows = con.execute(
                "SELECT id, owner, machine, repo, paths, goal, branch, pr, expires_at "
                "FROM leases WHERE expires_at > ? ORDER BY created_at",
                (ts,),
            ).fetchall()
            con.close()
        except (sqlite3.Error, OSError):
            continue
        out = []
        for r in rows:
            if not _same_repo(r["repo"], slug):
                continue
            try:
                lpaths = json.loads(r["paths"])
                if not isinstance(lpaths, list):
                    continue
            except (TypeError, ValueError):
                continue
            lpaths = [str(p) for p in lpaths if str(p)]
            lgoal = redact(str(r["goal"] or ""))
            ov = _paths_overlap(touched, lpaths) if touched else []
            sim = _goal_sim(goal, lgoal) if goal else 0.0
            reasons = []
            if ov:
                reasons.append("path")
            if sim >= threshold:
                reasons.append(f"goal:{round(sim, 2)}")
            if not reasons:
                if not include_repo_active:
                    continue
                reasons.append("repo")
            out.append({
                "id": r["id"],
                "owner": r["owner"],
                "machine": r["machine"],
                "paths": lpaths[:6],
                "goal": lgoal,
                "branch": r["branch"],
                "overlap": ov[:4],
                "reasons": reasons,
            })
        out.sort(key=lambda item: (0 if "path" in item["reasons"] else 1 if any(
            x.startswith("goal:") for x in item["reasons"]) else 2, item["owner"], item["id"]))
        return out[:MAX_LEASES]
    return []


def discover_auto_targets(repo, recent_hours=DEFAULT_RECENT_HOURS, limit=MAX_AUTO_FILES, now=None):
    """Turn-0 zero-arg file discovery: dirty/untracked files first, then files changed in the last `recent_hours`."""
    found = []

    def add(rel):
        rel = re.sub(r"^(\./)+", "", rel.strip().strip('"'))
        if not rel or rel in found or not path_allowed(rel):
            return
        full = os.path.join(repo, rel)
        if not os.path.isfile(full):
            return
        try:
            with open(full, "rb") as fh:
                if b"\x00" in fh.read(512):
                    return
        except OSError:
            return
        found.append(rel)

    for ln in _git(repo, "status", "--porcelain", "-uall").splitlines():
        if len(ln) < 4:
            continue
        item = ln[3:]
        if " -> " in item:
            item = item.split(" -> ", 1)[1]
        add(item)

    if len(found) < limit and recent_hours > 0:
        ts = float(now) if now is not None else time.time()
        since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(max(0.0, ts - recent_hours * 3600.0)))
        for ln in _git(repo, "log", f"--since={since}", "--name-only", "--format=", "--diff-filter=AM").splitlines():
            add(ln)
            if len(found) >= limit:
                break

    if not found:
        for ln in _git(repo, "log", "-5", "--name-only", "--format=", "--diff-filter=AM").splitlines():
            add(ln)
            if len(found) >= limit:
                break

    recent = [redact(ln) for ln in _git(repo, "log", "-8", "--format=%h %ad %s", "--date=short").splitlines()
              if ln.strip()]
    return found[:limit], recent


# ------------------------------------------------------------------ assembly

def _frame(repo, d, n=FRAME_LINES):
    lines = _lines(repo, d["path"])
    end = min(d["end"], d["line"] + n - 1, len(lines))
    frame = [f"  {i:>5} | {lines[i - 1]}" for i in range(d["line"], end + 1)]
    if d["end"] > end:
        frame.append(f"        ... ({d['end'] - end} more lines, through line {d['end']})")
    return frame


def _fit(sections, budget):
    """Greedy, order-preserving fill: a section header is emitted only with its first item. Deterministic."""
    kept, used, dropped = [], 0, 0
    for title, items in sections:
        if not items:
            continue
        sec, header = [], f"## {title}"
        for item in items:
            cost = len(item.encode()) + 1 + (0 if sec else len(header.encode()) + 1)
            if used + cost > budget:
                dropped += 1
                continue
            sec.append(item)
            used += cost
        if sec:
            kept.append((title, sec))
    return kept, used, dropped


def compile_bundle(repo_spec, targets, budget_bytes=DEFAULT_BUDGET, codegraph_db=None, now=None,
                   lease_db=None, goal=None, auto=False, recent_hours=DEFAULT_RECENT_HOURS):
    t0 = time.perf_counter()
    _FILE_CACHE.clear()
    repo = resolve_repo(repo_spec)
    slug = repo_slug(repo)
    raw_targets = list(targets or [])
    recent_commits = []
    if auto:
        auto_files, recent_commits = discover_auto_targets(repo, recent_hours=recent_hours, now=now)
        raw_targets = list(dict.fromkeys(raw_targets + auto_files))
    elif not raw_targets:
        raise ValueError("pass at least one target path/symbol, or use --auto")
    idx = Index(repo, slug, codegraph_db)
    files, symbols, refused = [], [], []
    for t in raw_targets:
        rel = os.path.relpath(t, repo) if os.path.isabs(t) else re.sub(r"^(\./)+", "", t)
        if os.path.exists(os.path.join(repo, rel)) and not rel.startswith(".."):
            (files if path_allowed(rel) else refused).append(rel)
        elif re.fullmatch(r"[A-Za-z_$][\w$.]*", t):
            symbols.append(t)
        else:
            refused.append(t)
    sym_data = []
    for s in symbols:
        defs = find_definitions(repo, idx, s)
        callers = find_callers(repo, idx, s, defs)
        callees = find_callees(repo, idx, s, defs[0]) if defs else []
        sym_data.append({"symbol": s, "definitions": defs, "callers": callers, "callees": callees})
    # file targets: list what they define so the agent sees the shape without reading the file
    file_syms = {}
    for f in files:
        rows = idx.q("SELECT name, kind, start_line FROM symbols WHERE repo=? AND relpath=? AND name NOT LIKE '%.%' "
                     "ORDER BY start_line LIMIT 40", idx.name, f) if idx else []
        if rows:
            file_syms[f] = [f"{r['kind']} {r['name']} :{r['start_line']}" for r in rows]
        else:
            rx = re.compile(r"^(?:\s{0,4})(?:export\s+)?(?:async\s+)?(def|class|function)\s+([A-Za-z_$][\w$]*)")
            file_syms[f] = [f"{m.group(1)} {m.group(2)} :{i + 1}" for i, ln in enumerate(_lines(repo, f))
                            for m in [rx.match(ln)] if m][:40]
    touched = list(dict.fromkeys(files + [d["path"] for s in sym_data for d in s["definitions"]]))
    tests = find_tests(repo, idx, symbols, touched)
    scars = []
    if touched:
        log = _git(repo, "log", f"-{SCARS}", "--format=%h %ad %s", "--date=short", "--", *touched)
        scars = [redact(ln) for ln in log.splitlines() if ln.strip()]
    checks = nearest_checks(repo, touched or ["."])
    invocations = [c for c in (test_invocation(repo, t) for t in tests) if c]
    leases = find_overlapping_leases(
        slug, touched, goal=goal, lease_db=lease_db, now=now, include_repo_active=bool(auto)
    )

    sections = []
    head = [f"repo {slug} @ {_git(repo, 'rev-parse', '--short', 'HEAD').strip()} "
            f"({_git(repo, 'branch', '--show-current').strip() or 'detached'})",
            f"index: {'codegraph:' + idx.name if idx else 'git-grep fallback (unindexed)'}"]
    if auto:
        head.append(f"mode: auto (last {recent_hours}h + dirty, {len(files)} file(s))")
    if refused:
        head.append(f"refused/not found: {', '.join(refused)}")
    sections.append(("target", head))
    verify = [f"run: {c}" for c in invocations[:3]] + [f"check ({c['from']}): {c['cmd']}" for c in checks]
    sections.append(("verify", verify))
    if leases:
        lease_lines = [
            f"{l['owner']}@{l['machine']} [{','.join(l['reasons'])}] ({', '.join(l['paths'])})"
            + (f": {l['goal']}" if l['goal'] else "")
            for l in leases
        ]
        sections.append(("leases (active claims)", lease_lines))
    if auto and recent_commits:
        sections.append(("recent commits", recent_commits))
    defs_items = []
    for s in sym_data:
        if not s["definitions"]:
            defs_items.append(f"{s['symbol']}: no definition found")
        for i, d in enumerate(s["definitions"]):
            block = [f"{s['symbol']} {d['kind']} {d['path']}:{d['line']}-{d['end']}"]
            if i == 0:
                block += _frame(repo, d)
            defs_items.append("\n".join(block))
    sections.append(("definitions", defs_items))
    sections.append(("files", [
        f"{f}: " + ", ".join(file_syms[f][:25]) if file_syms.get(f) else f
        for f in files
    ]))
    sections.append(("tests", tests))
    sections.append(("scars (last commits on these paths)", scars))
    for s in sym_data:
        sections.append((f"callers of {s['symbol']} ({len(s['callers'])})",
                         [f"{c['path']}:{c['line']} in {c['caller']}" for c in s["callers"][:MAX_CALLERS]]))
        sections.append((f"callees of {s['symbol']}", [", ".join(s["callees"])] if s["callees"] else []))
    sections = [(t, [redact(i) for i in items]) for t, items in sections]
    kept, used, dropped = _fit(sections, max(256, budget_bytes - 120))
    text = "\n".join(f"## {t}\n" + "\n".join(items) for t, items in kept)
    if dropped:
        text += f"\n(budget {budget_bytes} B: {dropped} lower-priority line(s) dropped)"
    idx.close()
    ms = round((time.perf_counter() - t0) * 1000, 1)
    return {"schema": SCHEMA, "repo": slug, "targets": raw_targets, "index": idx.name or "git-grep",
            "symbols": [{"symbol": s["symbol"], "definitions": s["definitions"],
                         "callers": s["callers"][:MAX_CALLERS], "callees": s["callees"]} for s in sym_data],
            "files": files, "tests": tests, "invocations": invocations, "checks": checks, "scars": scars,
            "leases": leases, "recent": recent_commits, "refused": refused, "budget_bytes": budget_bytes,
            "dropped": dropped, "bundle": text, "bundle_bytes": len(text.encode()), "ms": ms}
