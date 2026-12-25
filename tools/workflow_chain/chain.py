"""siso-chain: compound agent workflows that replace 5-10 raw shell turns with one call.

Why: Dec 12-13 forensics (5.67B tokens) showed 95.5% of laptop Codex turns were raw `exec` micro-calls and 91.3% of
tokens burned in 200+ turn sessions, where every turn-1 byte is re-read ~71x. One compact call per workflow, and a
<4 KB relay packet to hand a long session to a fresh runner, cut both.

Subcommands (all take --repo PATH and --json; exits: 0 ok, 1 fail-closed verdict, 2 incomplete/invalid input):
  orient     git state + siso-brief + capability owner + codegraph outline + lease + graveyard (<2 KB)
  check      siso-overlap + nearby tests (merge-base default) + codegraph impact-tests [--run via quiet-pass]
  prep-pr    diff stat + branch cleanliness + secret/key/credential preflight + check -> PR verification summary
  relay-pack deterministic fresh-runner handoff packet (HEAD, files, leases, last verdict, goal, next) (<4 KB)
  run FILE   declarative recipe (TOML/JSON): one line per step, first failure stops the chain, resumable
  batch      several argv commands in one call: `batch -- CMD ::: CMD`, capped output with siso-spill handles

Privacy: reads only git metadata, diffs of the caller's own branch, and helper JSON. It never opens transcripts,
prompts, `.credentials/` contents or env secrets, and it reports secret findings as file:line:kind, never the value.
Optional helpers are resolved from $SISO_CHAIN_HELPERS_DIR (exclusive, for tests), the sibling bin/ of this checkout,
then $PATH; a missing one degrades to a `missing` status tag instead of crashing.
"""
from __future__ import annotations

import argparse
import ast
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import time

SCHEMA = "siso-chain/1"
EXIT_OK, EXIT_FAIL, EXIT_INCOMPLETE = 0, 1, 2
ORIENT_CAP = 2048
RELAY_CAP = 4096
LESSONS_MAX_ITEMS = 3
LESSONS_MAX_CHARS = 600
LESSONS_TIMEOUT = 1.5
HELPER_TIMEOUT = float(os.environ.get("SISO_CHAIN_TIMEOUT", "30"))
CHECKOUT_BIN = Path(__file__).resolve().parents[2] / "bin"
STATE_NAME = "siso-chain-last-check.json"

DOC_SUFFIXES = {".md", ".txt", ".rst", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf", ".csv"}
PERSONAL_MAIL = re.compile(r"@(?:gmail|googlemail|yahoo|hotmail|outlook|live|icloud|me|mac|proton|protonmail|aol|"
                           r"gmx|yandex|zoho)\.[a-z.]+$", re.I)
# Built by concatenation so this source file never matches its own patterns.
SECRET_PATTERNS = [
    ("private-key", re.compile("-----BEGIN " + r"(?:[A-Z0-9]+ )*PRIVATE" + " KEY-----")),
    ("aws-key", re.compile(r"\b(?:AKIA|ASIA)" + r"[0-9A-Z]{16}\b")),
    ("github-token", re.compile(r"\b(?:gh[pousr]_" + r"[A-Za-z0-9]{36,}|github_pat_" + r"[A-Za-z0-9_]{40,})")),
    ("slack-token", re.compile(r"\bxox[abprs]-" + r"[A-Za-z0-9-]{10,}")),
    ("api-key", re.compile(r"\bsk-(?:ant-|proj-)?" + r"[A-Za-z0-9_-]{24,}")),
    ("google-key", re.compile(r"\bAIza" + r"[0-9A-Za-z_-]{35}\b")),
    ("assigned-secret", re.compile(r"(?i)\b(?:api[_-]?key|secret|token|passw(?:or)?d)\w*\s*[:=]\s*['\"]"
                                   r"[^'\"\s$<{]{16,}['\"]")),
]
SECRET_PATH = re.compile(r"(?:^|/)(?:\.credentials/|\.env(?:\.[^/]*)?$|[^/]*\.pem$|[^/]*\.key$|[^/]*\.p12$|"
                         r"id_(?:rsa|ed25519|ecdsa|dsa)(?:\.[^/]*)?$|credentials\.json$|"
                         r"\.claude/settings\.local\.json$|secrets?\.(?:json|ya?ml|env)$)")
SECRET_PATH_OK = re.compile(r"\.env\.(?:example|sample|template)$|\.pub$")
ALLOW_MARK = "chain-secret-ok"


# ---------------------------------------------------------------- plumbing

def _env():
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_NO_LAZY_FETCH="1", GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    return env


def git(root, *args, timeout=15, feed=b""):
    """Return (rc, stdout). Never raises for git failure."""
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=false", *args], cwd=root,
                           env=_env(), capture_output=True, timeout=timeout, input=feed)
    except (OSError, subprocess.TimeoutExpired):
        return 124, ""
    return r.returncode, os.fsdecode(r.stdout)


def gitv(root, *args):
    rc, out = git(root, *args)
    return out.strip() if rc == 0 else ""


def repo_root(path):
    rc, out = git(path or ".", "rev-parse", "--show-toplevel")
    if rc:
        return None
    return Path(out.strip()).resolve()


def repo_name(root):
    url = gitv(root, "remote", "get-url", "origin")
    if url:
        name = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
        return name[:-4] if name.endswith(".git") else name
    return root.name


def find_helper(name):
    only = os.environ.get("SISO_CHAIN_HELPERS_DIR")
    cands = [Path(only) / name] if only is not None else [CHECKOUT_BIN / name]
    for c in cands:
        if c.is_file() and os.access(c, os.X_OK):
            return str(c)
    if only is None:
        return shutil.which(name)
    return None


def run_helper(name, args, cwd, timeout=None, env_extra=None):
    """Run an optional helper. Returns dict(status, rc, out, ms); status in ok|nonzero|missing|timeout|error."""
    path = find_helper(name)
    if not path:
        return {"status": "missing", "rc": None, "out": "", "ms": 0}
    env = _env()
    env.pop("PYTHONPATH", None)
    if env_extra:
        env.update(env_extra)
    t0 = time.monotonic()
    try:
        r = subprocess.run([path, *args], cwd=str(cwd), env=env, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=timeout or HELPER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "rc": None, "out": "", "ms": int((time.monotonic() - t0) * 1000)}
    except OSError:
        return {"status": "error", "rc": None, "out": "", "ms": 0}
    ms = int((time.monotonic() - t0) * 1000)
    return {"status": "ok" if r.returncode == 0 else "nonzero", "rc": r.returncode,
            "out": os.fsdecode(r.stdout), "ms": ms}


def load_json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def helper_dict(name, args, root):
    """(JSON object, None) from a helper, or (None, status) when it is missing, timed out or printed no object."""
    r = run_helper(name, args, root)
    if r["status"] in ("missing", "timeout", "error"):
        return None, r["status"]
    data = load_json(r["out"])
    return (data, None) if isinstance(data, dict) else (None, "error")


def one_line(text, cap):
    text = " ".join(str(text or "").split())
    return text if len(text) <= cap else text[: cap - 1] + "…"


def redact(text):
    for kind, pat in SECRET_PATTERNS:
        text = pat.sub(f"[redacted:{kind}]", text)
    return text


def mask_mail(addr):
    local, _, dom = addr.partition("@")
    return (local[:1] + "***@" + dom) if dom else "***"


def merge_base(root, base=None):
    """(merge-base, ref) for the first of: explicit base (prefer origin/<base>), origin/HEAD, origin/main, main."""
    cands = []
    if base:
        cands += [f"origin/{base}", base] if not base.startswith("origin/") else [base]
    cands += ["origin/HEAD", "origin/main", "origin/master", "main", "master"]
    # The usual case: the first candidate exists, so one question answers both (exit 1: it shares no history).
    rc, out = git(root, "merge-base", cands[0], "HEAD")
    if rc in (0, 1):
        return (out.strip() or None), cands[0]
    cands = [c for c in cands if "\n" not in c]
    found = git(root, "cat-file", "--batch-check", feed="".join(f"{c}^{{commit}}\n" for c in cands).encode())[1]
    ref = next((c for c, line in zip(cands, found.splitlines()) if line.split()[1:2] == ["commit"]), None)
    if not ref:
        return None, None
    return (gitv(root, "merge-base", ref, "HEAD") or None), ref


def untracked_files(root):
    rc, out = git(root, "ls-files", "-zo", "--exclude-standard")
    return [p for p in out.split("\0") if p] if rc == 0 else []


def changed_files(root, base, untracked=None):
    """Files changed from BASE (default HEAD) to the working tree plus untracked ones; a range A..B is commits only."""
    rc, out = git(root, "diff", "--name-only", "-z", "--no-renames", base or "HEAD", "--")
    files = {p for p in out.split("\0") if p and rc == 0}
    if ".." not in (base or ""):
        files.update(untracked_files(root) if untracked is None else untracked)
    return sorted(files)


def dirty_files(root):
    rc, out = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    if rc:
        return []
    items, parts, i = [], out.split("\0"), 0
    while i < len(parts):
        rec = parts[i]
        if len(rec) > 3:
            items.append(rec[3:])
            if rec[0] in "RC":
                i += 1
        i += 1
    return sorted(set(items))


def state_path(root):
    gd = gitv(root, "rev-parse", "--absolute-git-dir")
    return Path(gd) / STATE_NAME if gd else None


def head_branch(root):
    """(full HEAD sha, branch or "HEAD" when detached) from one git call; ("", "") before the first commit."""
    full, _, branch = gitv(root, "rev-parse", "HEAD", "--abbrev-ref", "HEAD").partition("\n")
    return full, branch


def git_state(root, commits=5, at=None, base=None):
    """AT and BASE are head_branch() and merge_base() answers the caller already has."""
    full, branch = at or head_branch(root)
    branch, head = branch or "?", full[:10] or "?"
    dirty = dirty_files(root)
    log = gitv(root, "log", f"-{commits}", "--format=%h %s")
    mb, ref = base or merge_base(root)
    ahead = behind = None
    if mb and ref:
        counts = gitv(root, "rev-list", "--left-right", "--count", f"{ref}...HEAD").split()
        if len(counts) == 2:
            behind, ahead = int(counts[0]), int(counts[1])
    return {"branch": branch, "head": head, "upstream": ref, "ahead": ahead, "behind": behind,
            "dirty_count": len(dirty), "dirty": dirty[:8],
            "commits": [one_line(l, 72) for l in log.splitlines()]}


# ---------------------------------------------------------------- leases

def lease_owner(args):
    return getattr(args, "owner", None) or os.environ.get("SISO_LEASE_OWNER") or None


def lease_check(root, name, paths, owner=None, branch=None):
    argv = ["--json", "check", "--repo", name, "--paths", ",".join(paths) if paths else "*"]
    if owner:
        argv += ["--owner", owner]
    if branch and branch not in ("HEAD", "?"):
        argv += ["--branch", branch]
    data, bad = helper_dict("siso-lease-plane", argv, root)
    if bad:
        return {"status": bad}
    conflicts = [{"lease": c.get("lease_id"), "owner": c.get("owner"),
                  "paths": (c.get("paths") or [])[:3]} for c in data.get("conflicts") or []]
    return {"status": "conflict" if conflicts else "ok", "conflicts": conflicts[:5]}


def lease_list(root, name):
    data, bad = helper_dict("siso-lease-plane", ["--json", "list", "--repo", name], root)
    if bad:
        return {"status": bad, "leases": []}
    leases = sorted(({"id": l.get("id"), "owner": l.get("owner"), "branch": l.get("branch"),
                      "paths": (l.get("paths") or [])[:2]} for l in data.get("leases") or []),
                    key=lambda l: str(l["id"]))
    return {"status": "ok", "leases": leases[:8], "count": len(leases)}


# ---------------------------------------------------------------- orient

def outline_local(path):
    try:
        if path.stat().st_size > 512 * 1024:
            return []
        tree = ast.parse(path.read_text(errors="replace"))
    except (OSError, SyntaxError, ValueError):
        return []
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            kind = "class" if isinstance(node, ast.ClassDef) else "def"
            out.append(f"{kind} {node.name}:{node.lineno}")
    return out


def is_python(path):
    if path.suffix == ".py":
        return True
    try:
        with open(path, "rb") as f:
            head = f.readline(128)
        return head.startswith(b"#!") and b"python" in head
    except OSError:
        return False


def outline(root, name, files):
    res = {"status": "skipped", "files": {}}
    if not files:
        return res
    tag = "missing"
    for rel in files[:4]:
        p = Path(rel)
        if p.is_absolute() or ".." in p.parts:
            res["files"][rel] = ["rejected: use repo-relative path"]
            continue
        syms = []
        r = run_helper("siso-codegraph", ["--json", "--no-refresh", "find", "--repo", name, "--limit", "60",
                                          p.stem], root)
        data = load_json(r["out"]) if r["status"] == "ok" else None
        if isinstance(data, dict):
            tag = "ok"
            for s in data.get("results") or []:
                if s.get("relpath") == rel and s.get("kind") in ("function", "class", "def", "method_top", "const"):
                    syms.append(f"{s.get('kind')} {s.get('name')}:{s.get('start')}")
        if not syms and (root / p).is_file() and is_python(root / p):
            syms = outline_local(root / p)
            if syms and tag != "ok":
                tag = "local-ast"
        res["files"][rel] = syms[:12] + ([f"+{len(syms) - 12} more"] if len(syms) > 12 else [])
    res["status"] = tag if tag != "missing" or any(res["files"].values()) else "missing"
    return res


def brief(root, topic):
    words = (topic or "").split()[:8]
    if not words:
        return {"status": "skipped"}
    data, bad = helper_dict("siso-brief", ["--repo", str(root), "--json", *words], root)
    if bad:
        return {"status": bad}
    skills = [s.get("name") if isinstance(s, dict) else str(s) for s in data.get("skills") or []][:4]
    refs = [one_line(r.get("path") or r.get("title") or r.get("source") if isinstance(r, dict) else r, 60)
            for r in (data.get("references") or [])[:4]]
    result = {"status": "ok", "skills": skills, "refs": refs, "errors": len(data.get("errors") or [])}
    lesson = data.get("corpus")
    if isinstance(lesson, dict) and isinstance(lesson.get("claim"), str) and any(
            ref.endswith("#" + str(lesson.get("id"))) for ref in refs):
        result["lesson"] = one_line(redact(lesson["claim"]), 200)
    return result


def capability(root, topic):
    """Top `siso-capabilities where` owner, kept only if 2+ topic words (1 for a 1-word topic) hit it."""
    terms = (topic or "").split()[:8]
    data, bad = helper_dict("siso-capabilities", ["where", "--json", "--", *terms], root) if terms else (None, "skipped")
    if bad:
        return {"status": bad}
    hits = [m for m in data.get("matches") or [] if (m.get("score") or 0) >= min(20, 10 * len(terms))][:1]
    return {"status": "ok" if hits else "none",
            "matches": [{k: one_line(m.get(k), 70) for k in ("capability", "owner", "entry")} for m in hits]}


def graveyard(root, topic):
    if not topic:
        return {"status": "skipped"}
    data, bad = helper_dict("siso-leverage", ["graveyard", "--query", one_line(topic, 80), "--json"], root)
    if bad:
        return {"status": bad}
    matches = [{"id": m.get("id"), "title": one_line(m.get("title") or "", 60),
                "resurrect_if": one_line(m.get("resurrect_if") or "", 60)} for m in data.get("matches") or []][:3]
    return {"status": "blocked" if data.get("blocked") else "ok", "count": data.get("count", len(matches)),
            "matches": matches}


def _lessons_script():
    """Resolve siso_lessons.py: explicit SISO_LESSONS_BIN, isolated helpers dir, else siso live/main checkout."""
    override = os.environ.get("SISO_LESSONS_BIN")
    if override is not None:
        p = Path(override)
        return p if override and p.is_file() else None
    only = os.environ.get("SISO_CHAIN_HELPERS_DIR")
    if only is not None:
        p = Path(only) / "siso_lessons.py"
        return p if p.is_file() else None
    home = Path.home()
    for rel in ("SISO_Workspace/_data/worktrees/siso/live/bin/siso_lessons.py",
                "Projects/siso/bin/siso_lessons.py"):
        p = home / rel
        if p.is_file():
            return p
    return None


def _clip_lessons(text, limit):
    if limit <= 0:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    lines = text.splitlines()
    kept = []
    used = 0
    for line in lines:
        add = len(line) + (1 if kept else 0)
        if used + add > limit:
            break
        kept.append(line)
        used += add
    if kept and not (len(kept) == 1 and kept[0].rstrip().endswith(":") and len(lines) > 1):
        return "\n".join(kept)
    if limit == 1:
        return text[:1]
    return text[: limit - 1].rstrip() + "…"


def _trim_utf8(text, max_bytes):
    if max_bytes <= 0:
        return ""
    if len(text.encode()) <= max_bytes:
        return text
    lines = text.splitlines()
    kept = []
    used = 0
    for line in lines:
        add = len(line.encode()) + (1 if kept else 0)
        if used + add > max_bytes:
            break
        kept.append(line)
        used += add
    if kept and not (len(kept) == 1 and kept[0].rstrip().endswith(":") and len(lines) > 1):
        return "\n".join(kept)
    return ""


def recent_lessons(root, topic=""):
    """Bounded, fail-open push digest from siso_lessons.py (<=3 items, <=600 chars, <=1.5s)."""
    script = _lessons_script()
    if not script:
        return ""
    if script.suffix == ".py":
        cmd = [sys.executable, "-B", str(script)]
    elif os.access(script, os.X_OK):
        cmd = [str(script)]
    else:
        return ""
    words = [w for w in (topic or "").split() if not w.startswith("-")][:8]
    cmd += ["--max-items", str(LESSONS_MAX_ITEMS), "--max-chars", str(LESSONS_MAX_CHARS), *words]
    env = _env()
    env.pop("PYTHONPATH", None)
    try:
        r = subprocess.run(cmd, cwd=str(root), env=env, capture_output=True, stdin=subprocess.DEVNULL,
                           timeout=LESSONS_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if r.returncode != 0:
        return ""
    text = os.fsdecode(r.stdout).replace("\r\n", "\n").strip()
    if not text:
        return ""
    return _clip_lessons(redact(text), LESSONS_MAX_CHARS)


def cmd_orient(args):
    root = repo_root(args.repo)
    if not root:
        return emit_error(args, "orient", "not a git checkout (use --repo)")
    name = repo_name(root)
    files = [f.strip() for f in (args.files or "").split(",") if f.strip()]
    st = git_state(root)
    lease_paths = files or st["dirty"] or ["*"]
    res = {"schema": SCHEMA, "cmd": "orient", "repo": name, "git": st,
           "brief": brief(root, args.topic or ""), "capability": capability(root, args.topic),
           "outline": outline(root, name, files),
           "lease": lease_check(root, name, lease_paths, lease_owner(args), st["branch"]),
           "graveyard": graveyard(root, args.topic)}
    lessons = recent_lessons(root, args.topic or "")
    if lessons:
        res["recent_lessons"] = lessons
    fails = []
    if res["lease"]["status"] == "conflict":
        fails.append("lease conflict")
    if res["graveyard"]["status"] == "blocked":
        fails.append("topic is in the leverage graveyard")
    res["verdict"] = "FAIL" if fails else "OK"
    res["fails"] = fails
    rc = EXIT_FAIL if fails else EXIT_OK
    return emit(args, res, render_orient(res), ORIENT_CAP, rc)


def render_orient(r):
    g = r["git"]
    L = [f"ORIENT {r['repo']} {g['branch']}@{g['head']} vs {g['upstream'] or '-'} "
         f"ahead={g['ahead']} behind={g['behind']} dirty={g['dirty_count']}"]
    if g["dirty"]:
        L.append("  dirty: " + ", ".join(g["dirty"]))
    for c in g["commits"]:
        L.append("  " + c)
    b = r["brief"]
    L.append(f"brief[{b['status']}]" + (f" skills={','.join(map(str, b['skills'])) or '-'} "
                                         f"refs={'; '.join(b['refs']) or '-'}" if b["status"] == "ok" else ""))
    L += [f"capability {m['capability']} -> {m['owner']}: {m['entry']}" for m in r["capability"].get("matches", [])]
    if b.get("lesson"):
        L.append(f"lesson {b['lesson']}")
    o = r["outline"]
    L.append(f"outline[{o['status']}]")
    for f, syms in o["files"].items():
        L.append(f"  {f}: {', '.join(syms) or '-'}")
    le = r["lease"]
    L.append(f"lease[{le['status']}]" + "".join(f" {c['lease']}({c['owner']}:{','.join(c['paths'])})"
                                                for c in le.get("conflicts", [])))
    gy = r["graveyard"]
    L.append(f"graveyard[{gy['status']}]" + "".join(f" {m['id']}:{m['title']}" for m in gy.get("matches", [])))
    verdict = f"VERDICT {r['verdict']}" + (": " + "; ".join(r["fails"]) if r["fails"] else "")
    rl = r.get("recent_lessons")
    if rl:
        room = ORIENT_CAP - len(("\n".join([*L, verdict])).encode()) - 1
        fitted = _trim_utf8(rl, room)
        if fitted:
            L.append(fitted)
    L.append(verdict)
    return "\n".join(L)


# ---------------------------------------------------------------- check

def resolve_check_base(root, diff):
    """Bare/absent --diff -> merge-base(origin/HEAD, HEAD) so committed-only branches are never an empty pass."""
    if diff:
        if diff.startswith("-"):
            raise ValueError("invalid --diff revision")
        if ".." in diff:
            return diff, "explicit-range"
        if git(root, "rev-parse", "--verify", "--quiet", f"{diff}^{{commit}}")[0]:
            raise ValueError(f"unknown --diff revision {diff!r}")
        return diff, "explicit"
    mb, ref = merge_base(root)
    if mb:
        return mb, f"merge-base({ref}, HEAD)"
    return "HEAD", "HEAD (no upstream ref)"


def test_command_for(rel):
    p = Path(rel)
    name = p.name
    if "fixtures" in p.parts or not p.as_posix().isprintable() or p.parts[0].startswith("-"):
        return None
    if re.fullmatch(r"test_\w+\.py", name):
        if "scene/rounds/" in str(p):
            return shlex.join(["python3", "-B", str(p)])
        return shlex.join(["python3", "-B", "-m", "unittest", "discover", "-s", str(p.parent), "-p", name])
    if re.fullmatch(r"(?:test(?:_.+)?|.+\.test)\.(?:mjs|js|ts)", name):
        prefix = "TZ=UTC " if p.parts[0] in {"lab", "factory"} else ""
        return prefix + shlex.join(["node", "--test", str(p)])
    if name.endswith(".test.sh") or name == "ci-smoke-seat-route.sh":
        return shlex.join(["bash", str(p)])
    return None


def py_test_command(rel):
    p = Path(rel)
    if p.suffix == ".py" and p.name.startswith("test_"):
        return shlex.join(["python3", "-B", "-m", "unittest", "discover", "-s", str(p.parent), "-p", p.name])
    return None


def discover_nearby_tests(root, files):
    """Map changed checkout-relative files to nearby tests directly (no external test-plan helper)."""
    tests, unmapped = {}, []
    for rel in files:
        p = Path(rel)
        cmd = test_command_for(rel)
        if cmd and (root / p).is_file():
            tests.setdefault(rel, {"test": rel, "command": cmd, "via": []})["via"].append("nearby")
            continue
        found = False
        if p.suffix in {"", ".py", ".sh", ".mjs", ".js", ".ts"}:
            key = p.stem.replace("-", "_")
            for folder in (p.parent, p.parent / "tests"):
                cands = [folder / f"test_{key}.{s}" for s in ("py", "mjs", "js", "ts")]
                cands += [folder / f"{p.stem}.test{s}" for s in (".sh", ".mjs", ".js", ".ts")]
                for cand in cands:
                    crel = cand.as_posix()
                    ccmd = test_command_for(crel)
                    if ccmd and (root / cand).is_file():
                        tests.setdefault(crel, {"test": crel, "command": ccmd, "via": []})["via"].append("nearby")
                        found = True
        if not found:
            unmapped.append(rel)
    return tests, unmapped


def run_check(root, diff=None, run=False, strict=False, quiet_out=None, known=None):
    """KNOWN is (repo name, changed files, short HEAD) when the caller has just asked git for them against DIFF."""
    if known:
        name, files, head = known
        base, base_src = diff, "explicit"
    else:
        name = repo_name(root)
        base, base_src = resolve_check_base(root, diff)
        files = changed_files(root, base)
        head = gitv(root, "rev-parse", "--short=10", "HEAD")
    res = {"schema": SCHEMA, "cmd": "check", "repo": name, "base": base[:12] if ".." not in base else base,
           "base_source": base_src, "head": head,
           "files": len(files), "steps": [], "tests": [], "unmapped": [], "docs_unmapped": [], "ran": []}
    steps = res["steps"]

    # 1. overlap with other local worktrees
    if not files:
        steps.append({"step": "overlap", "status": "skipped"})
    else:
        data, bad = helper_dict("siso-overlap", ["--repo", str(root), "--json", "--commits", *files[:200]], root)
        if bad:
            steps.append({"step": "overlap", "status": bad})
        else:
            matches = data.get("matches") or []
            st = "conflict" if matches else ("incomplete" if not data.get("complete", True) else "ok")
            steps.append({"step": "overlap", "status": st, "checked": data.get("checked"),
                          "unchecked": len(data.get("unchecked") or []),
                          "matches": [one_line(m.get("path") if isinstance(m, dict) else m, 80)
                                      for m in matches][:5]})

    # 2. nearby tests over changed files
    tests = {}
    if not files:
        steps.append({"step": "nearby-tests", "status": "empty"})
    else:
        tests, res["unmapped"] = discover_nearby_tests(root, files)
        steps.append({"step": "nearby-tests", "status": "ok", "tests": len(tests),
                      "unmapped": len(res["unmapped"])})

    # 3. codegraph impact-tests (optional)
    if files:
        data, bad = helper_dict("siso-codegraph", ["--json", "--no-refresh", "impact-tests", "--repo", name,
                                                   "--files", *files[:200]], root)
        if bad:
            steps.append({"step": "codegraph", "status": bad})
        else:
            added, mapped = 0, set()
            for t in data.get("impacted_tests") or []:
                rel = t.get("relpath")
                for v in t.get("via") or []:
                    mapped.add(v.split(":", 1)[-1])
                if rel and (root / rel).is_file():
                    if rel in tests:
                        tests[rel]["via"].append("codegraph")
                    elif py_test_command(rel):
                        tests[rel] = {"test": rel, "command": py_test_command(rel), "via": ["codegraph"]}
                        added += 1
            res["unmapped"] = [u for u in res["unmapped"] if u not in mapped]
            steps.append({"step": "codegraph", "status": "fallback-full" if data.get("fallback_full") else "ok",
                          "impacted": data.get("impacted_count", 0), "added": added,
                          "fallback_reasons": len(data.get("fallback_reasons") or [])})

    code_unmapped = [u for u in res["unmapped"]
                     if Path(u).suffix.lower() not in DOC_SUFFIXES and Path(u).name != "__init__.py"]
    res["docs_unmapped"] = [u for u in res["unmapped"] if u not in code_unmapped]
    res["unmapped"] = code_unmapped
    res["tests"] = [tests[k] for k in sorted(tests)]

    fails, warns = [], []
    ov = next((s for s in steps if s["step"] == "overlap"), {})
    if ov.get("status") == "conflict":
        fails.append("overlap conflict: " + ", ".join(ov.get("matches", [])))
    elif ov.get("status") == "incomplete":
        (fails if strict else warns).append(f"overlap scan incomplete ({ov.get('unchecked')} worktrees unchecked)")
    if not files:
        warns.append("EMPTY: no changes vs base")
    cg = next((s for s in steps if s["step"] == "codegraph"), {})
    if cg.get("status") == "fallback-full":
        warns.append(f"codegraph asks for the full suite ({cg.get('fallback_reasons')} reason(s), e.g. unindexed file)")

    if run and not fails:
        if not files or not res["tests"]:
            fails.append("EMPTY: no tests to run" + ("" if files else " (no changes)"))
        elif code_unmapped:
            fails.append(f"UNMAPPED: {len(code_unmapped)} changed code file(s) have no test: "
                         + ", ".join(code_unmapped[:5]))
        else:
            qp = find_helper("quiet-pass")
            for t in res["tests"]:
                cmd = [qp, "--label", t["test"], "--tail", "6", "--max", "8", "--", "sh", "-c", t["command"]] if qp \
                    else ["sh", "-c", t["command"]]
                t0 = time.monotonic()
                try:
                    p = subprocess.run(cmd, cwd=str(root), capture_output=True, stdin=subprocess.DEVNULL,
                                       env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"})
                    rc, out = p.returncode, os.fsdecode(p.stdout)[-1200:]
                except OSError:
                    rc, out = 127, "could not start quiet-pass"
                entry = {"test": t["test"], "rc": rc, "s": round(time.monotonic() - t0, 1)}
                res["ran"].append(entry)
                if rc:
                    entry["tail"] = out.strip().splitlines()[-10:]
                    fails.append(f"RED: {t['test']} (exit {rc})")
                    break
    if fails:
        verdict = "FAIL"
    elif run:
        verdict = "PASS"
    elif not files:
        verdict = "EMPTY"
    else:
        verdict = "PLAN"
    res.update(verdict=verdict, fails=fails, warns=warns)
    record_check(root, res)
    return res


def record_check(root, res):
    sp = state_path(root)
    if not sp:
        return
    rec = {"verdict": res["verdict"], "head": res["head"], "base": res["base"], "tests": len(res["tests"]),
           "ran": len(res["ran"]), "fails": [one_line(f, 120) for f in res["fails"]][:3]}
    try:
        sp.write_text(json.dumps(rec, sort_keys=True))
    except OSError:
        pass


def render_check(r):
    L = [f"CHECK {r['repo']} head={r['head']} base={r['base']} ({r['base_source']}) files={r['files']}"]
    for s in r["steps"]:
        extra = " ".join(f"{k}={v}" for k, v in s.items() if k not in ("step", "status") and v not in ([], None))
        L.append(f"  {s['step']}[{s['status']}] {extra}".rstrip())
    if r["unmapped"]:
        L.append(f"  UNMAPPED ({len(r['unmapped'])}): " + ", ".join(r["unmapped"][:6]))
    if r["docs_unmapped"]:
        L.append(f"  docs/package markers (no test needed): {len(r['docs_unmapped'])}")
    for t in r["tests"][:12]:
        ran = next((x for x in r["ran"] if x["test"] == t["test"]), None)
        mark = "" if not ran else (" PASS" if ran["rc"] == 0 else f" FAIL(exit {ran['rc']})")
        L.append(f"  test: {t['command']}{mark}")
        if ran and ran.get("tail"):
            L.extend("    " + one_line(x, 200) for x in ran["tail"])
    for w in r["warns"]:
        L.append("  warn: " + w)
    L.append(f"VERDICT {r['verdict']}" + (": " + "; ".join(r["fails"]) if r["fails"] else ""))
    return "\n".join(L)


def check_rc(r):
    return EXIT_FAIL if r["verdict"] == "FAIL" else EXIT_OK


def cmd_check(args):
    root = repo_root(args.repo)
    if not root:
        return emit_error(args, "check", "not a git checkout (use --repo)")
    try:
        r = run_check(root, args.diff, args.run, args.strict)
    except ValueError as e:
        return emit_error(args, "check", str(e))
    return emit(args, r, render_check(r), None, check_rc(r))


# ---------------------------------------------------------------- prep-pr

def secret_scan(root, base, files, untracked):
    """Return findings [{file, line, kind}] from changed paths and ADDED lines only. Never returns the value."""
    found = []
    for f in files:
        if SECRET_PATH.search(f) and not SECRET_PATH_OK.search(f):
            found.append({"file": f, "line": 0, "kind": "secret-path"})
    # Explicit prefixes: a user's diff.mnemonicprefix ("+++ w/f"), diff.noprefix ("+++ f") or diff.dstPrefix would
    # otherwise hide every file from the "+++ b/" parse below, and the scan would pass a planted key (18 Dec, laptop).
    rc, out = git(root, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-textconv", "--src-prefix=a/",
                  "--dst-prefix=b/", base, "--", timeout=30)
    cur, line = None, 0
    if rc == 0:
        for raw in out.splitlines():
            if raw.startswith("+++ "):
                cur = raw[6:] if raw.startswith("+++ b/") else None
            elif raw.startswith("@@"):
                m = re.search(r"\+(\d+)", raw)
                line = int(m.group(1)) if m else 0
            elif raw.startswith("+") and cur:
                scan_line(cur, line, raw[1:], found)
                line += 1
    # untracked files are not in `git diff`; scan their text (bounded) too
    for f in untracked:
        if SECRET_PATH.search(f):
            continue  # already flagged by path; never open it
        p = root / f
        try:
            if not p.is_file() or p.stat().st_size > 1024 * 1024:
                continue
            for i, text in enumerate(p.read_text(errors="replace").splitlines(), 1):
                scan_line(f, i, text, found)
        except OSError:
            continue
    seen, uniq = set(), []
    for x in found:
        key = (x["file"], x["line"], x["kind"])
        if key not in seen:
            seen.add(key)
            uniq.append(x)
    return uniq


def scan_line(f, n, text, found):
    if ALLOW_MARK in text:
        return
    for kind, pat in SECRET_PATTERNS:
        if pat.search(text):
            found.append({"file": f, "line": n, "kind": kind})


def author_flags(root, base):
    out = gitv(root, "log", f"{base}..HEAD", "--format=%ae%x00%ce")
    flagged = set()
    for line in out.splitlines():
        for addr in line.split("\0"):
            if addr and PERSONAL_MAIL.search(addr):
                flagged.add(mask_mail(addr))
    return sorted(flagged)


def cmd_prep_pr(args):
    root = repo_root(args.repo)
    if not root:
        return emit_error(args, "prep-pr", "not a git checkout (use --repo)")
    mb, ref = merge_base(root, args.base)
    if not mb:
        return emit_error(args, "prep-pr", f"no merge-base with {args.base!r} (fetch origin?)")
    full, branch = head_branch(root)
    head = full[:10]
    counts = gitv(root, "rev-list", "--left-right", "--count", f"{ref}...HEAD").split()
    behind, ahead = (int(counts[0]), int(counts[1])) if len(counts) == 2 else (0, 0)
    stat = gitv(root, "diff", "--shortstat", mb, "HEAD")
    untracked = untracked_files(root)
    files = changed_files(root, mb, untracked)
    dirty = dirty_files(root)
    fails, warns = [], []
    base_short = ref.removeprefix("origin/")
    if branch in ("HEAD", base_short, "main", "master"):
        fails.append(f"on {branch!r}: open PRs from a feature branch")
    if ahead == 0:
        fails.append(f"no commits ahead of {ref}")
    if dirty:
        fails.append(f"dirty tree ({len(dirty)} files): commit or drop before PR")
    if behind:
        warns.append(f"{behind} commits behind {ref}: rebase/merge before landing")
    secrets = secret_scan(root, mb, files, untracked)
    if secrets:
        fails.append(f"secret preflight: {len(secrets)} finding(s)")
    authors = author_flags(root, mb)
    if authors:
        (fails if args.strict else warns).append("personal email in commit author/committer: " + ", ".join(authors))
    brand = {"status": "skipped"}
    if args.brand:
        existing = [f for f in files if (root / f).is_file()]
        r = run_helper("partner-brand-check", existing[:400], root) if existing else {"status": "ok", "rc": 0}
        brand = {"status": "ok" if r.get("rc") == 0 else ("fail" if r.get("rc") == 1 else r["status"])}
        if brand["status"] != "ok":
            fails.append(f"partner-brand-check {brand['status']}")
    name = repo_name(root)
    chk = run_check(root, mb, args.run, args.strict, known=(name, files, head))
    fails += [f"check: {f}" for f in chk["fails"]]
    warns += [f"check: {w}" for w in chk["warns"]]
    verdict = "FAIL" if fails else "READY"
    res = {"schema": SCHEMA, "cmd": "prep-pr", "repo": name, "branch": branch, "head": head,
           "base": ref, "merge_base": mb[:10], "ahead": ahead, "behind": behind, "stat": stat,
           "files": files[:40], "file_count": len(files), "secrets": secrets[:20], "authors_flagged": authors,
           "brand": brand, "check": {k: chk[k] for k in ("verdict", "steps", "tests", "ran", "unmapped")},
           "verdict": verdict, "fails": fails, "warns": warns}
    res["pr_summary"] = pr_summary(res, chk)
    return emit(args, res, render_prep(res), None, EXIT_FAIL if fails else EXIT_OK)


def pr_summary(r, chk):
    L = ["## Verification", "",
         f"- Diff vs `{r['base']}` (merge-base `{r['merge_base']}`): {r['stat'] or 'no committed diff'}",
         f"- Secret/key/credential preflight: {'clean' if not r['secrets'] else str(len(r['secrets'])) + ' finding(s)'}",
         f"- Branch: `{r['branch']}` @ `{r['head']}`, {r['ahead']} ahead / {r['behind']} behind"]
    for s in chk["steps"]:
        L.append(f"- {s['step']}: {s['status']}")
    if chk["ran"]:
        for x in chk["ran"]:
            L.append(f"- `{x['test']}`: {'PASS' if x['rc'] == 0 else 'FAIL'} ({x['s']}s)")
    elif chk["tests"]:
        L.append(f"- Planned tests ({len(chk['tests'])}, not run here):")
        L.extend(f"  - `{t['command']}`" for t in chk["tests"][:10])
    if chk["unmapped"]:
        L.append(f"- Unmapped code files: {', '.join('`%s`' % u for u in chk['unmapped'][:6])}")
    L.append(f"- siso-chain prep-pr verdict: **{r['verdict']}**")
    return "\n".join(L)


def render_prep(r):
    L = [f"PREP-PR {r['repo']} {r['branch']}@{r['head']} vs {r['base']} ahead={r['ahead']} behind={r['behind']}",
         f"  stat: {r['stat'] or '-'}"]
    for s in r["secrets"][:10]:
        L.append(f"  SECRET {s['file']}:{s['line']} [{s['kind']}]")
    for w in r["warns"]:
        L.append("  warn: " + w)
    L.append(f"VERDICT {r['verdict']}" + (": " + "; ".join(r["fails"]) if r["fails"] else ""))
    if r["verdict"] == "READY":
        L += ["", "Paste into the PR body (open it with native T3 pull_request_create, or gh pr create):", "",
              r["pr_summary"]]
    return "\n".join(L)


# ---------------------------------------------------------------- relay-pack

WORKING_SET_CAP = 12
OPEN_WAITS_CAP = 5
DECISIONS_CAP = 5
DECISION_CHAR_CAP = 200
DO_NOT_REDO_CAP = 12
_WORKSET_RE = re.compile(r"^(?P<path>[A-Za-z0-9_@./+-]+)(?::(?P<start>\d+)(?:-(?P<end>\d+))?)?$")


def _parse_resume_event(ev):
    """Validate an open-wait resume event against siso-route's canonical resume grammar."""
    from control_plane import route as R
    parsed = R.parse_resume(ev)
    if parsed is None:
        raise ValueError(
            f"vague or invalid resume event {ev!r}; use a siso-route event such as "
            "'PR #N CI conclusion on <sha>', 'siso-room go on <host>', 'return from <who>', "
            "'at <ISO-UTC>', 'lease <ls-id> released', or 'PR #N merged'"
        )
    return parsed[0], R.describe_resume(parsed)


def normalize_working_set(items):
    """Validate <=12 repo-relative path[:start[-end]] pointers with NO file content."""
    out, seen = [], set()
    for raw in items or ():
        for part in str(raw).split(","):
            s = part.strip()
            if not s:
                continue
            if any(ch.isspace() for ch in s) or len(s) > 160:
                raise ValueError(f"working_set entry must be path[:start[-end]] with no content: {s[:40]!r}")
            m = _WORKSET_RE.match(s)
            if not m:
                raise ValueError(f"invalid working_set pointer (path[:start[-end]] only): {s[:40]!r}")
            rel = m.group("path")
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"working_set path must be repo-relative without '..': {rel!r}")
            if m.group("start") is not None:
                start = int(m.group("start"))
                end = int(m.group("end")) if m.group("end") is not None else start
                if start < 1 or end < start:
                    raise ValueError(f"invalid working_set line range in {s!r}")
            if s not in seen:
                seen.add(s)
                out.append(s)
                if len(out) >= WORKING_SET_CAP:
                    return out
    return out


def normalize_open_waits(items):
    """Validate <=5 open waits, each pairing an id with a canonical siso-route resume event."""
    out, seen = [], set()
    for raw in items or ():
        if isinstance(raw, dict):
            wid = str(raw.get("id") or "").strip()
            ev = raw.get("resume")
        elif isinstance(raw, str) and "=" in raw:
            wid, _, ev = raw.partition("=")
            wid, ev = wid.strip(), ev.strip()
        else:
            raise ValueError(f"open_waits entry must be ID=RESUME_EVENT or {{id, resume}}: {str(raw)[:40]!r}")
        if not wid or len(wid) > 64 or any(ch.isspace() for ch in wid):
            raise ValueError(f"invalid open_waits id {wid!r}")
        kind, canonical = _parse_resume_event(ev)
        if wid not in seen:
            seen.add(wid)
            out.append({"id": redact(wid), "kind": kind, "resume": redact(one_line(canonical, 120))})
            if len(out) >= OPEN_WAITS_CAP:
                return out
    return out


def normalize_decisions(items):
    """Normalize <=5 decisions, each redacted and <=200 chars."""
    out = []
    for raw in items or ():
        s = redact(one_line(raw, DECISION_CHAR_CAP))
        if s:
            out.append(s)
            if len(out) >= DECISIONS_CAP:
                break
    return out


def pass_steps_at_head(gd, full_head, short_head, last_check, extra=()):
    """Collect siso-chain PASS steps proved at the current HEAD (never stale) plus explicit caller steps."""
    steps, seen = [], set()

    def add(label):
        s = redact(one_line(label, 80))
        if s and s not in seen and len(steps) < DO_NOT_REDO_CAP:
            seen.add(s)
            steps.append(s)

    if isinstance(last_check, dict) and last_check.get("verdict") == "PASS" and not last_check.get("stale"):
        if str(last_check.get("head"))[:10] == short_head:
            add("check:PASS")

    if gd and full_head:
        cdir = Path(gd) / "siso-chain"
        if cdir.is_dir():
            for fp in sorted(cdir.glob("*.json")):
                data = load_json(fp.read_text(errors="replace"))
                if not isinstance(data, dict):
                    continue
                cname = str(data.get("chain") or fp.stem)
                raw_steps = data.get("steps")
                if not isinstance(raw_steps, dict):
                    continue
                for sid, info in sorted(raw_steps.items()):
                    if isinstance(info, dict) and info.get("verdict") == "PASS" and info.get("head") == full_head:
                        add(f"{cname}:{sid}")

    for raw in extra or ():
        add(raw)
    return steps


def build_relay(root, goal, nxt, blockers, *, parent=None, lineage_root=None, hop=None,
                working_set=None, open_waits=None, done_when=None, route=None,
                do_not_redo=None, decisions=None):
    name = repo_name(root)
    full_head, branch = head_branch(root)
    mb, ref = merge_base(root)
    st = git_state(root, commits=3, at=(full_head, branch), base=(mb, ref))
    files = changed_files(root, mb or "HEAD")
    leases = lease_list(root, name)
    last = None
    sp = state_path(root)
    if sp and sp.is_file():
        data = load_json(sp.read_text(errors="replace"))
        if isinstance(data, dict):
            last = {k: data.get(k) for k in ("verdict", "head", "base", "tests", "ran", "fails")}
            last["stale"] = str(data.get("head"))[:10] != st["head"]

    clean_parent = redact(one_line(parent, 80)) if parent else None
    clean_root = redact(one_line(lineage_root or parent, 80)) if (lineage_root or parent) else None
    if hop is None:
        hop_num = 2 if clean_parent else 1
    else:
        hop_num = int(hop)
        if hop_num < 1:
            raise ValueError("--hop must be >= 1")

    ws = normalize_working_set(working_set)
    waits = normalize_open_waits(open_waits)
    decs = normalize_decisions(decisions)
    dnr = pass_steps_at_head(sp.parent if sp else None, full_head, st["head"], last, do_not_redo)
    clean_done = redact(one_line(done_when, 200)) if done_when else None
    clean_route = redact(one_line(route, 200)) if route else None

    pack = {"schema": SCHEMA + "/relay", "repo": name, "root": str(root), "branch": st["branch"],
            "head": st["head"], "upstream": ref, "merge_base": (mb or "")[:10], "ahead": st["ahead"],
            "behind": st["behind"], "dirty_count": st["dirty_count"], "changed_files": files,
            "changed_count": len(files), "recent_commits": st["commits"],
            "leases": {"status": leases["status"], "ids": [l["id"] for l in leases["leases"]],
                       "detail": [f"{l['id']} {l['owner']} {','.join(l['paths'])}" for l in leases["leases"]]},
            "last_check": last or {"verdict": "none"},
            "goal": redact(one_line(goal, 500)), "next": redact(one_line(nxt or "", 400)),
            "blockers": [redact(one_line(b, 200)) for b in blockers[:5]],
            "lineage": {"parent": clean_parent, "root": clean_root, "hop": hop_num, "head": st["head"]},
            "working_set": ws,
            "open_waits": waits,
            "done_when": clean_done,
            "route": clean_route,
            "do_not_redo": dnr,
            "decisions": decs}
    return pack


def render_relay(p):
    lc = p["last_check"]
    lin = p.get("lineage") or {}
    L = ["# siso-chain relay pack (fresh runner: read this, not the old transcript)",
         f"repo: {p['repo']}  root: {p['root']}",
         f"branch: {p['branch']}  head: {p['head']}  vs {p['upstream'] or '-'} (merge-base {p['merge_base'] or '-'}) "
         f"ahead={p['ahead']} behind={p['behind']} dirty={p['dirty_count']}"]
    if lin.get("parent") or lin.get("root") or lin.get("hop", 1) > 1:
        L.append(f"lineage: hop={lin.get('hop', 1)} parent={lin.get('parent') or '-'} root={lin.get('root') or '-'}")
    L.append(f"goal: {p['goal']}")
    L.append(f"next: {p['next'] or '-'}")
    if p.get("done_when"):
        L.append(f"done_when: {p['done_when']}")
    if p.get("route"):
        L.append(f"route: {p['route']}")
    L.append("blockers: " + ("; ".join(p["blockers"]) if p["blockers"] else "none"))
    L.append(f"last check: {lc.get('verdict')}"
             + (f" @ {lc.get('head')}{' (STALE: head moved)' if lc.get('stale') else ''}"
                f" tests={lc.get('tests')} ran={lc.get('ran')}"
                if lc.get("verdict") != "none" else "")
             + ("".join(f"\n  fail: {f}" for f in lc.get("fails") or [])))
    if p.get("do_not_redo"):
        L.append("do_not_redo (PASS @ HEAD): " + ", ".join(p["do_not_redo"]))
    if p.get("working_set"):
        L.append(f"working_set ({len(p['working_set'])}):")
        L += [f"  {w}" for w in p["working_set"]]
    if p.get("open_waits"):
        L.append(f"open_waits ({len(p['open_waits'])}):")
        L += [f"  {w['id']}: {w['resume']}" for w in p["open_waits"]]
    if p.get("decisions"):
        L.append(f"decisions ({len(p['decisions'])}):")
        L += [f"  - {d}" for d in p["decisions"]]
    L.append(f"leases[{p['leases']['status']}]: " + (", ".join(p["leases"]["detail"]) or "none"))
    L.append("recent commits:")
    L += [f"  {c}" for c in p["recent_commits"]]
    L.append(f"changed files ({p['changed_count']}):")
    L += [f"  {f}" for f in p["changed_files"]]
    L.append("start: siso-orient --repo <root>  then  siso-chain check --repo <root>")
    return "\n".join(L)


def fit_relay(pack, as_json):
    """Deterministically shrink pack until <= RELAY_CAP (4096) bytes.

    Trim order (IDEA-097): changed_files -> working_set -> secondary metadata (commits, leases,
    do_not_redo, blockers, decisions, open_waits, done_when, route, next) -> goal text LAST.
    """
    def ser():
        return json.dumps(pack, sort_keys=True, separators=(",", ":")) if as_json else render_relay(pack)

    def over(text):
        return len(text.encode("utf-8")) > RELAY_CAP

    # 1. Trim changed_files first (preserving "... +N more" marker while non-empty)
    files = list(pack["changed_files"])
    keep = len(files)
    while True:
        pack["changed_files"] = files[:keep] + ([f"... +{len(files) - keep} more"] if keep < len(files) else [])
        text = ser()
        if not over(text) or keep == 0:
            break
        keep = max(0, keep - max(1, keep // 4))
    if not over(text):
        return text

    # 2. Trim working_set BEFORE touching goal text (IDEA-097)
    ws = list(pack.get("working_set") or [])
    while ws and over(text):
        ws.pop()
        pack["working_set"] = ws
        text = ser()
    if not over(text):
        return text

    # 3. Trim secondary lists before touching goal text
    if pack["changed_files"] and over(text):
        pack["changed_files"] = []
        text = ser()
    for step in (
        lambda: pack.__setitem__("recent_commits", pack["recent_commits"][:1]),
        lambda: pack.__setitem__("recent_commits", []),
        lambda: pack["leases"].__setitem__("detail", pack["leases"]["detail"][:2]),
        lambda: pack["leases"].__setitem__("detail", []),
        lambda: pack["leases"].__setitem__("ids", pack["leases"]["ids"][:2]),
        lambda: pack["leases"].__setitem__("ids", []),
    ):
        if not over(text):
            return text
        step()
        text = ser()

    for list_key in ("do_not_redo", "blockers"):
        vals = list(pack.get(list_key) or [])
        while vals and over(text):
            vals.pop()
            pack[list_key] = vals
            text = ser()

    if over(text) and pack.get("decisions"):
        pack["decisions"] = [one_line(d, 100) for d in pack["decisions"]]
        text = ser()
        decs = list(pack["decisions"])
        while decs and over(text):
            decs.pop()
            pack["decisions"] = decs
            text = ser()

    if over(text) and pack.get("open_waits"):
        waits = list(pack["open_waits"])
        while waits and over(text):
            waits.pop()
            pack["open_waits"] = waits
            text = ser()

    # 4. Trim done_when / route / next before goal
    for key, caps in (("done_when", (100, 0)), ("route", (100, 0)), ("next", (200, 80, 0))):
        for cap in caps:
            if not over(text):
                return text
            if pack.get(key):
                pack[key] = one_line(pack[key], cap) if cap > 0 else ("" if key == "next" else None)
                text = ser()

    # 5. Trim goal LAST
    for cap in (200, 120, 60, 24):
        if not over(text):
            return text
        pack["goal"] = one_line(pack["goal"], cap)
        text = ser()

    # 6. Final safety net (pathological root/branch length)
    if over(text):
        pack["root"] = Path(pack["root"]).name
        text = ser()
    if over(text) and not as_json:
        text = cap_text(text, RELAY_CAP)
    return text


RELAY_LOG = "~/.local/state/siso-chain/relays.jsonl"


def note_relay(args, size):
    """One line per relay-pack: time, hop, parent and lineage ids, pack bytes. Never the goal or any pack text.
    friction_report counts these against threads past the relay line. Best effort: a relay never fails on it."""
    path = Path(os.path.expanduser(os.environ.get("SISO_CHAIN_RELAY_LOG") or RELAY_LOG))
    row = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "hop": args.hop,
           "parent": (args.parent or None) and str(args.parent)[:80],
           "lineage_root": (args.lineage_root or None) and str(args.lineage_root)[:80], "bytes": size}
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, sort_keys=True) + "\n")
    except OSError:
        pass


def cmd_relay(args):
    root = repo_root(args.repo)
    if not root:
        return emit_error(args, "relay-pack", "not a git checkout (use --repo)")
    if not (args.goal or "").strip():
        return emit_error(args, "relay-pack", "--goal is required and non-empty")
    try:
        pack = build_relay(
            root, args.goal, args.next, args.blocker or [],
            parent=args.parent, lineage_root=args.lineage_root, hop=args.hop,
            working_set=args.working_set, open_waits=args.wait,
            done_when=args.done_when, route=args.route,
            do_not_redo=args.do_not_redo, decisions=args.decision,
        )
    except ValueError as e:
        return emit_error(args, "relay-pack", str(e))
    text = fit_relay(pack, args.json)
    note_relay(args, len(text.encode()))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n")
        print(f"relay-pack: wrote {out} ({len(text.encode())} bytes)")
    else:
        print(text)
    return EXIT_OK


# ---------------------------------------------------------------- output / cli

def cap_text(text, cap):
    b = text.encode()
    if cap is None or len(b) <= cap:
        return text
    return b[: cap - 16].decode(errors="ignore").rstrip() + "\n…(capped)"


def emit(args, res, human, cap, rc):
    if args.json:
        print(json.dumps(res, sort_keys=True, separators=(",", ":")))
    else:
        print(cap_text(human, cap))
    return rc


def emit_error(args, cmd, msg):
    if getattr(args, "json", False):
        print(json.dumps({"schema": SCHEMA, "cmd": cmd, "verdict": "ERROR", "error": msg}))
    else:
        print(f"{cmd.upper()} ERROR: {msg}", file=sys.stderr)
    return EXIT_INCOMPLETE


def parser(prog="siso-chain"):
    ap = argparse.ArgumentParser(prog=prog, description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="exits: 0 ok, 1 fail-closed verdict, 2 incomplete/invalid input")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p):
        p.add_argument("--repo", default=".", help="checkout or subdirectory (default: cwd)")
        p.add_argument("--json", action="store_true", help="machine output (compact JSON)")
        return p

    o = common(sub.add_parser("orient", help="1-call cold-start orient pack (<2 KB)"))
    o.add_argument("--topic", help="task words for siso-brief, siso-capabilities, recent lessons and the leverage graveyard")
    o.add_argument("--files", help="comma-separated repo-relative files to outline and lease-check")
    o.add_argument("--owner", help="your lease owner (excluded from conflicts); default $SISO_LEASE_OWNER")
    o.set_defaults(fn=cmd_orient)

    c = common(sub.add_parser("check", help="overlap + test plan + impact tests [--run]"))
    c.add_argument("--diff", nargs="?", const="", default=None,
                   help="BASE or A..B; bare or absent = merge-base(origin/HEAD, HEAD)")
    c.add_argument("--run", action="store_true", help="run planned tests via quiet-pass; fail closed")
    c.add_argument("--strict", action="store_true", help="also fail on an incomplete overlap scan")
    c.set_defaults(fn=cmd_check)

    p = common(sub.add_parser("prep-pr", help="pre-PR gate + paste-ready verification summary"))
    p.add_argument("--base", default="main")
    p.add_argument("--run", action="store_true", help="run planned tests too")
    p.add_argument("--strict", action="store_true", help="fail on personal author email and incomplete overlap")
    p.add_argument("--brand", action="store_true", help="also run partner-brand-check on changed files")
    p.set_defaults(fn=cmd_prep_pr)

    r = common(sub.add_parser("relay-pack", help="<4 KB fresh-runner handoff packet"))
    r.add_argument("--goal", required=True)
    r.add_argument("--next", help="the exact next step")
    r.add_argument("--blocker", action="append", help="a blocker (repeatable)")
    r.add_argument("--parent", help="parent session/thread id for lineage tracking")
    r.add_argument("--lineage-root", help="root task/thread id for multi-hop relay lineage")
    r.add_argument("--hop", type=int, help="relay hop counter (>=1)")
    r.add_argument("--working-set", action="append", metavar="PATH[:RANGE]",
                   help="repo-relative path[:start[-end]] pointer, no content (repeatable, <=12)")
    r.add_argument("--wait", action="append", metavar="ID=RESUME_EVENT",
                   help="open wait with a canonical siso-route resume event (repeatable, <=5)")
    r.add_argument("--done-when", help="consumer check command proving completion")
    r.add_argument("--route", help="owner route reference (role/plan/machine/file)")
    r.add_argument("--do-not-redo", action="append", metavar="STEP",
                   help="completed PASS step at HEAD (repeatable; auto-merged with siso-chain PASS steps)")
    r.add_argument("--decision", action="append", metavar="TEXT",
                   help="key decision carried across relay (repeatable, <=5 x 200 chars)")
    r.add_argument("--out", help="write the packet here instead of stdout")
    r.set_defaults(fn=cmd_relay)

    from workflow_chain import recipe
    x = common(sub.add_parser("run", help="run a declarative chain FILE (.toml/.json); see recipe.py"))
    x.add_argument("file")
    x.add_argument("--resume", action="store_true", help="skip unchanged PASS steps (CACHED)")
    x.add_argument("--force", action="append", default=[], metavar="STEP",
                   help="re-run STEP even if CACHED or left STARTED by a crash (repeatable)")
    x.add_argument("--cap", type=int, default=4000, help="byte cap for steps with show = true")
    x.set_defaults(fn=recipe.cmd_run)

    b = common(sub.add_parser("batch", help="N argv commands in one call: batch -- CMD ::: CMD"))
    b.add_argument("--cap", type=int, default=4000, help="per-step byte cap on successful output")
    b.add_argument("--keep-going", action="store_true", help="run every step even after a failure")
    b.add_argument("cmd", nargs=argparse.REMAINDER, help="-- CMD ARGS ::: CMD ARGS ...")
    b.set_defaults(fn=recipe.cmd_batch)
    return ap


def main(argv=None, prog="siso-chain"):
    args = parser(prog).parse_args(argv)
    try:
        return args.fn(args)
    except KeyboardInterrupt:
        return 130


def orient_main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] in (["-h"], ["--help"]):
        return main(["orient", "--help"], prog="siso-orient")
    return main(["orient", *argv], prog="siso-orient")
