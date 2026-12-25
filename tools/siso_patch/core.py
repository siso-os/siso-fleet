"""siso-patch core: one stateless edit.

  spec + targets + check  ->  check once (the failing tail is the bug report)
                          ->  exact slices of the targets (codegraph's parser) + the failing tests' bodies (read-only)
                          ->  ONE headless `claude -p` request (no tools, --max-turns 1, this seat, no API key)
                          ->  one unified diff, re-anchored on the real file text, `git apply --check`, apply
                          ->  the check through quiet-pass; at most one retry that adds only the short failing tail
                          ->  a numbers-only receipt.

A diff that touches a test file (the task's own, or anything that looks like a test) is rejected: a patch that passes
by editing its test is a failure. Receipts never hold prompts, code, paths or model text: counts and enums only.
"""
from __future__ import annotations

import difflib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOME_REPO = Path(__file__).resolve().parents[2]          # the checkout siso-patch itself runs from
QUIET_PASS = HOME_REPO / "bin" / "quiet-pass"
sys.path.insert(0, str(HOME_REPO / "tools"))
from codegraph import indexer  # noqa: E402  (reuse: the same parser the code index uses, at any commit)

SCHEMA = "siso-patch/1"
FULL_FILE_LINES = 400            # a target at or under this is sent whole
FALLBACK_FULL_LINES = 1200       # a big target with no slice hits is sent whole up to this, else header + outline
CONTEXT_CAP = 90_000             # bytes of code context per request, all files together
SYMBOL_CAP = 260                 # lines per selected symbol
TAIL_LINES = 30
TEST_SLICES = 6
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|fixtures)/|(^|/)test_[^/]*$|\.test\.[A-Za-z]+$|_test\.[A-Za-z]+$")
GENERIC = {"main", "run", "self", "None", "True", "False", "setUp", "tearDown", "test", "args", "path", "name",
           "data", "json", "open", "read", "write", "join", "assertEqual", "assertIn", "assertTrue", "assertFalse"}
SYSTEM = ("You are a patch generator. Reply with exactly one unified diff inside one ```diff fenced block and nothing "
          "else. Use git paths (--- a/<path>, +++ b/<path>; /dev/null for a new file). Copy context and removed lines "
          "exactly from the slices, without the 'N| ' line-number prefix. Never edit test files. Make the smallest "
          "change that makes the check pass and fits the task.")
OUTCOMES = ("accepted", "check_failed", "apply_failed", "no_diff", "test_edit_rejected", "already_passing",
            "model_error", "seat_blocked")


class SeatBlocked(RuntimeError):
    """The claude CLI on this seat is not signed in (or refuses): stop, never fall back to another seat or a key."""


def is_test_path(rel: str) -> bool:
    return bool(TEST_PATH.search(rel.replace("\\", "/")))


# ---------- check (through quiet-pass) ----------

def run_check(root: Path, check: str, timeout: int = 600) -> tuple[int, str]:
    """-> (exit code, short tail). quiet-pass keeps the full log on failure; we read nothing from it and delete it."""
    argv = [sys.executable, str(QUIET_PASS), "--tail", "15", "--max", "20", "--label", "check", "--", "bash", "-c", check]
    # a same-size edit inside the same second would let Python reuse stale bytecode: no pyc is read or written here
    with tempfile.TemporaryDirectory(prefix="siso-patch-pyc-") as pyc:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPYCACHEPREFIX=pyc)
        try:
            p = subprocess.run(argv, cwd=root, capture_output=True, text=True, timeout=timeout,
                               stdin=subprocess.DEVNULL, env=env)
            rc, out = p.returncode, p.stdout + p.stderr
        except subprocess.TimeoutExpired:
            return 124, "check timed out after %ds" % timeout
    lines = []
    for ln in out.splitlines():
        if ln.startswith("log: "):
            try:
                os.unlink(ln[5:].strip())
            except OSError:
                pass
            continue
        lines.append(ln[:240])
    return rc, "\n".join(lines[-TAIL_LINES:])


# ---------- context ----------

def _analyse(root: Path, rel: str):
    try:
        data = (root / rel).read_bytes()
    except OSError:
        return None, []
    rec = indexer.analyse(rel, data)
    text = data.decode("utf-8", "replace")
    return text.splitlines(), rec.get("symbols") or []


def _numbered(lines: list[str], lo: int, hi: int) -> str:
    w = len(str(hi))
    return "\n".join("%*d| %s" % (w, i, lines[i - 1]) for i in range(lo, hi + 1))


def _merge(ranges):
    out = []
    for lo, hi in sorted(ranges):
        if out and lo <= out[-1][1] + 3:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return out


def _terms(text: str) -> tuple[set[str], set[str]]:
    """identifiers and distinctive string literals named by the failing tests and the failure tail."""
    idents = {t for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", text) if t not in GENERIC}
    lits = {m for m in re.findall(r"""["']([^"'\n]{5,60})["']""", text) if not m.isspace()}
    lits |= set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]{2,}", text))
    return idents, lits


def failing_tests(tail: str) -> list[str]:
    names = re.findall(r"^(?:FAIL|ERROR): (\w+)", tail, re.M)
    names += re.findall(r"^not ok \d+ - (.+)$", tail, re.M)
    seen, out = set(), []
    for n in names:
        if n not in seen:
            seen.add(n)
            out.append(n.strip())
    return out


def test_context(root: Path, test_files, tail: str) -> list[tuple[str, str]]:
    """Read-only bodies of the tests the tail names as failing (small test files whole)."""
    names = failing_tests(tail)
    out = []
    for rel in test_files:
        lines, syms = _analyse(root, rel)
        if lines is None:
            continue
        picked = [s for s in syms if s["name"] in names][:TEST_SLICES]
        if not picked and len(lines) <= 150:
            out.append((rel, _numbered(lines, 1, len(lines))))
            continue
        blocks = []
        for s in picked:
            lo, hi = s["start"], min(s["end"], s["start"] + 120)
            blocks.append(_numbered(lines, lo, hi))
        if blocks:
            out.append((rel, "\n...\n".join(blocks)))
    return out


def target_context(root: Path, rel: str, hint_text: str, tail: str) -> tuple[str, dict]:
    """Exact slices of one target. Small file: whole. Big file: header + symbols the failing tests/tail name + lines that
    hold the tests' distinctive literals + the tail's line hits, each widened to its enclosing symbol; outline always."""
    lines, syms = _analyse(root, rel)
    if lines is None:
        return "=== %s (new file) ===" % rel, {"mode": "new", "lines": 0, "sent": 0}
    n = len(lines)
    if n <= FULL_FILE_LINES:
        return "=== %s (%d lines, whole file) ===\n%s" % (rel, n, _numbered(lines, 1, n) if n else ""), \
            {"mode": "whole", "lines": n, "sent": n}
    idents, lits = _terms(hint_text + "\n" + tail)
    base = rel.rsplit("/", 1)[-1]
    hits: set[int] = set()
    for m in re.finditer(r'File "([^"]+)", line (\d+)', tail):
        if m.group(1).endswith(base):
            hits.add(int(m.group(2)))
    for m in re.finditer(re.escape(base) + r":(\d+)", tail):
        hits.add(int(m.group(1)))
    for i, ln in enumerate(lines, 1):
        if any(l in ln for l in lits):
            hits.add(i)
    ranges = []

    def enclosing(i):
        best = None
        for s in syms:
            if s["start"] <= i <= s["end"] and (best is None or s["end"] - s["start"] < best["end"] - best["start"]):
                best = s
        return best

    for s in syms:
        if s["name"] in idents and s["kind"] != "class":
            ranges.append((s["start"], min(s["end"], s["start"] + SYMBOL_CAP)))
    for i in hits:
        s = enclosing(i)
        if s and s["end"] - s["start"] <= SYMBOL_CAP:
            ranges.append((s["start"], s["end"]))
        else:
            ranges.append((max(1, i - 12), min(n, i + 12)))
    first_sym = min((s["start"] for s in syms), default=41)
    head = (1, max(1, min(40, first_sym - 1)))
    if not ranges:
        if n <= FALLBACK_FULL_LINES:
            return "=== %s (%d lines, whole file: no slice hits) ===\n%s" % (rel, n, _numbered(lines, 1, n)), \
                {"mode": "fallback_whole", "lines": n, "sent": n}
    ranges.append(head)
    merged = _merge(ranges)
    outline = ["  %d-%d %s %s" % (s["start"], s["end"], s["kind"], s["qname"]) for s in syms if "." not in s["qname"]][:80]
    parts = ["=== %s (%d lines; slices below, rest omitted) ===" % (rel, n), "outline:", *outline]
    sent = 0
    for lo, hi in merged:
        parts.append("...")
        parts.append(_numbered(lines, lo, hi))
        sent += hi - lo + 1
    return "\n".join(parts), {"mode": "slices", "lines": n, "sent": sent}


def build_context(root: Path, targets, test_files, tail: str) -> tuple[str, dict]:
    tests = test_context(root, test_files, tail)
    hint = "\n".join(t for _, t in tests)
    blocks, stats = [], {"targets": 0, "lines_total": 0, "lines_sent": 0, "whole": 0, "sliced": 0}
    for rel in targets:
        b, st = target_context(root, rel, hint, tail)
        blocks.append(b)
        stats["targets"] += 1
        stats["lines_total"] += st["lines"]
        stats["lines_sent"] += st["sent"]
        stats["sliced" if st["mode"] == "slices" else "whole"] += 1
    code = "\n\n".join(blocks)
    if len(code.encode()) > CONTEXT_CAP:
        code = code.encode()[:CONTEXT_CAP].decode("utf-8", "ignore") + "\n... (context cap reached)"
    tests_txt = "\n\n".join("=== %s (READ-ONLY) ===\n%s" % (rel, body) for rel, body in tests)
    return code + ("\n\nREAD-ONLY TEST SLICES (never edit these):\n" + tests_txt if tests_txt else ""), stats


def build_prompt(spec: str, check: str, tail: str, context: str, prev_diff: str | None = None) -> str:
    parts = ["TASK: " + spec.strip(), "CHECK (must pass after your diff): " + check]
    if prev_diff is not None:
        parts += ["YOUR PREVIOUS DIFF (already reverted; the tree is back to the slices below):",
                  "```diff\n" + prev_diff.strip() + "\n```", "IT FAILED WITH (tail):", tail]
    else:
        parts += ["CHECK OUTPUT NOW (failing, tail):", tail]
    parts += ["FILES (slices; 'N| ' is the line number, not file text):", context,
              "Reply with one ```diff block only."]
    return "\n\n".join(parts)


# ---------- the one model request ----------

def _model_argv(model: str | None) -> list[str]:
    override = os.environ.get("SISO_PATCH_MODEL_CMD")       # tests inject a fake; never another seat
    if override:
        return shlex.split(override)
    argv = ["claude", "-p", "--output-format", "json", "--max-turns", "1", "--tools", "", "--system-prompt", SYSTEM,
            "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
            "--disable-slash-commands", "--no-session-persistence"]
    return argv + (["--model", model] if model else [])


def call_model(prompt: str, model: str | None = None, timeout: int = 900) -> tuple[str, dict]:
    """Exactly one request on the inherited seat (CLAUDE_CONFIG_DIR passes through untouched). API keys are removed
    from the child env so it can never bill an API account. -> (reply text, usage numbers)."""
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["DISABLE_NON_ESSENTIAL_MODEL_CALLS"] = "1"           # no side Haiku title/summary request
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    with tempfile.TemporaryDirectory(prefix="siso-patch-") as cwd:   # neutral cwd: no CLAUDE.md, no project settings
        try:
            p = subprocess.run(_model_argv(model), input=prompt, cwd=cwd, env=env, capture_output=True, text=True,
                               timeout=timeout)
        except subprocess.TimeoutExpired:
            raise RuntimeError("model_timeout")
    try:
        d = json.loads(p.stdout)
    except ValueError:
        low = (p.stdout + p.stderr).lower()
        if any(w in low for w in ("not logged in", "/login", "please log in", "invalid api key", "authentication")):
            raise SeatBlocked("claude CLI is not signed in on this seat")
        raise RuntimeError("model_bad_output")
    u = {"requests": 0, "input": 0, "cache_write": 0, "cache_read": 0, "output": 0}
    mu = d.get("modelUsage") or {}
    for v in mu.values():
        u["input"] += int(v.get("inputTokens") or 0)
        u["cache_write"] += int(v.get("cacheCreationInputTokens") or 0)
        u["cache_read"] += int(v.get("cacheReadInputTokens") or 0)
        u["output"] += int(v.get("outputTokens") or 0)
    its = (d.get("usage") or {}).get("iterations") or []
    u["requests"] = max(1, len(its)) + max(0, len(mu) - 1)
    if not mu:
        us = d.get("usage") or {}
        u.update(input=int(us.get("input_tokens") or 0), cache_write=int(us.get("cache_creation_input_tokens") or 0),
                 cache_read=int(us.get("cache_read_input_tokens") or 0), output=int(us.get("output_tokens") or 0))
    text = d.get("result") or ""
    if d.get("is_error"):
        low = str(text).lower()
        if any(w in low for w in ("not logged in", "/login", "please log in", "invalid api key", "oauth")):
            raise SeatBlocked("claude CLI is not signed in on this seat")
        raise RuntimeError("model_error")
    return str(text), u


# ---------- diff: extract, re-anchor, guard ----------

def extract_diff(text: str) -> str | None:
    m = re.findall(r"```(?:diff|patch)?\s*\n(.*?)```", text, re.S)
    for body in m:
        if re.search(r"^(---|\+\+\+|@@)", body, re.M):
            return body
    i = re.search(r"^(diff --git|--- )", text, re.M)
    return text[i.start():] if i else None


def _clean_path(p: str) -> str | None:
    p = p.strip().split("\t")[0].strip()
    if p == "/dev/null":
        return None
    if p[:2] in ("a/", "b/"):
        p = p[2:]
    return p


def parse_diff(diff: str) -> list[dict]:
    files, cur, hunk = [], None, None
    rows = diff.splitlines()
    for i, raw in enumerate(rows):
        nxt = rows[i + 1] if i + 1 < len(rows) else ""
        if raw.startswith("diff --git") or (raw.startswith("index ") and hunk is None) or raw.startswith("new file mode") \
                or raw.startswith("deleted file mode") or raw.startswith("similarity") or raw.startswith("rename "):
            continue
        if raw.startswith("--- ") and (hunk is None or nxt.startswith("+++ ")):
            cur = {"old": _clean_path(raw[4:]), "new": None, "hunks": []}
            files.append(cur)
            hunk = None
            continue
        if raw.startswith("+++ ") and cur is not None and not cur["hunks"]:
            cur["new"] = _clean_path(raw[4:])
            continue
        if raw.startswith("@@") and cur is not None:
            m = re.match(r"@@ -(\d+)", raw)
            hunk = {"start": int(m.group(1)) if m else 0, "lines": []}
            cur["hunks"].append(hunk)
            continue
        if hunk is None:
            continue
        if raw.startswith("\\"):
            continue
        tag, body = (raw[:1], raw[1:]) if raw else (" ", "")
        if tag not in " +-":
            tag, body = " ", raw
        hunk["lines"].append((tag, body))
    for f in files:
        for h in f["hunks"]:
            while h["lines"] and h["lines"][-1] == (" ", ""):    # trailing blank lines models add after the hunk
                h["lines"].pop()
    return files


_NUM = re.compile(r"^\s*\d+\| ?")


def _find(hay: list[str], needle: list[str], near: int, start: int):
    if not needle:
        return min(max(near - 1, start), len(hay))
    for norm in (lambda s: s, lambda s: s.rstrip(), lambda s: " ".join(s.split())):
        nh = [norm(x) for x in hay]
        nn = [norm(x) for x in needle]
        cands = [i for i in range(start, len(hay) - len(nn) + 1) if nh[i:i + len(nn)] == nn]
        if cands:
            return min(cands, key=lambda i: abs(i - (near - 1)))
    return None


def rebuild(root: Path, diff: str, protected=()) -> tuple[str | None, str, dict]:
    """Re-anchor every hunk on the real file text (exact, then trailing-space, then whitespace-insensitive match), apply
    in memory, and emit a clean git diff. -> (clean diff | None, reason enum, stats)."""
    files = parse_diff(diff)
    stats = {"files": 0, "added": 0, "removed": 0}
    if not files:
        return None, "no_diff", stats
    prot = {p.strip("/") for p in protected}
    out = []
    for f in files:
        rel = f["new"] or f["old"]
        if not rel or rel.startswith("/") or ".." in rel.split("/"):
            return None, "bad_path", stats
        if rel in prot or is_test_path(rel) or (f["old"] and (f["old"] in prot or is_test_path(f["old"]))):
            return None, "test_edit_rejected", stats
        path = root / rel
        if f["old"] is None:
            old_lines = []
            if path.exists():
                return None, "apply_failed", stats
        else:
            try:
                old_text = (root / f["old"]).read_text()
            except OSError:
                return None, "apply_failed", stats
            old_lines = old_text.splitlines()
        new_lines = list(old_lines)
        if f["new"] is None:
            new_lines = []
        else:
            cursor, offset = 0, 0
            for h in f["hunks"]:
                old_seq = [b for t, b in h["lines"] if t in " -"]
                body = h["lines"]
                at = _find(new_lines, old_seq, h["start"] + offset, cursor)
                if at is None and any(_NUM.match(x) for x in old_seq):     # model copied the 'N| ' prefixes
                    body = [(t, _NUM.sub("", b)) for t, b in body]
                    old_seq = [b for t, b in body if t in " -"]
                    at = _find(new_lines, old_seq, h["start"] + offset, cursor)
                if at is None:
                    return None, "apply_failed", stats
                # keep the file's own text for context lines that matched only after normalising whitespace
                real = new_lines[at:at + len(old_seq)]
                merged, k = [], 0
                for t, b in body:
                    if t == " ":
                        merged.append(real[k] if k < len(real) else b)
                        k += 1
                    elif t == "-":
                        k += 1
                    else:
                        merged.append(b)
                new_lines[at:at + len(old_seq)] = merged
                cursor = at + len(merged)
                offset += len(merged) - len(old_seq)
        if new_lines == old_lines and f["new"] is not None and f["old"] is not None:
            continue
        a = [x + "\n" for x in old_lines]
        b = [x + "\n" for x in new_lines]
        body = list(difflib.unified_diff(a, b, "a/" + rel if f["old"] else "/dev/null",
                                         "b/" + rel if f["new"] else "/dev/null", n=3))
        if not body:
            continue
        head = ["diff --git a/%s b/%s\n" % (rel, rel)]
        if f["old"] is None:
            head.append("new file mode 100644\n")
        elif f["new"] is None:
            head.append("deleted file mode 100644\n")
        out += head + body
        stats["files"] += 1
        stats["added"] += sum(1 for x in body if x.startswith("+") and not x.startswith("+++"))
        stats["removed"] += sum(1 for x in body if x.startswith("-") and not x.startswith("---"))
    if not out:
        return None, "no_diff", stats
    return "".join(out), "ok", stats


def git_apply(root: Path, patch: str, reverse: bool = False, check_only: bool = False) -> bool:
    args = ["git", "apply", "--whitespace=nowarn"] + (["-R"] if reverse else []) + (["--check"] if check_only else [])
    p = subprocess.run(args + ["-"], cwd=root, input=patch, capture_output=True, text=True)
    return p.returncode == 0


def snapshot(root: Path, rels) -> dict:
    """content fingerprint of the protected test files (missing -> None)."""
    import hashlib
    out = {}
    for rel in rels:
        try:
            out[rel] = hashlib.sha256((root / rel).read_bytes()).hexdigest()
        except OSError:
            out[rel] = None
    return out


# ---------- one task ----------

def run_task(root, spec: str, targets, check: str, test_files=(), model: str | None = None, retries: int = 1,
             check_timeout: int = 600, log=None) -> dict:
    """-> numbers-only receipt. On `accepted` the patch stays applied; on anything else the tree is left as found."""
    root = Path(root).resolve()
    t0 = time.monotonic()
    r = {"schema": SCHEMA, "ts": int(time.time()), "model": model or "seat-default", "outcome": None,
         "attempts": 0, "attempt_outcomes": [], "requests": 0, "input_tokens": 0, "cache_write_tokens": 0,
         "cache_read_tokens": 0, "output_tokens": 0, "total_input_tokens": 0, "prompt_bytes": 0, "context_bytes": 0,
         "context_lines_sent": 0, "context_lines_total": 0, "targets": len(targets), "diff_files": 0,
         "diff_added": 0, "diff_removed": 0, "check_runs": 0, "seconds": 0.0}
    protected = [t for t in test_files]
    before = snapshot(root, protected)       # the check's tests must be byte-identical after the patch and its check
    rc, tail = run_check(root, check, check_timeout)
    r["check_runs"] += 1
    if rc == 0:
        r["outcome"] = "already_passing"
        return _finish(r, t0)
    context, cst = build_context(root, targets, protected, tail)
    r["context_bytes"] = len(context.encode())
    r["context_lines_sent"], r["context_lines_total"] = cst["lines_sent"], cst["lines_total"]
    prev_diff, feedback = None, tail
    outcome = "check_failed"
    for attempt in range(1 + max(0, retries)):
        prompt = build_prompt(spec, check, feedback, context, prev_diff)
        r["prompt_bytes"] += len(prompt.encode())
        try:
            text, u = call_model(prompt, model)
        except SeatBlocked:
            r["outcome"] = "seat_blocked"
            return _finish(r, t0)
        except RuntimeError:
            r["attempts"] += 1
            r["attempt_outcomes"].append("model_error")
            outcome = "model_error"
            continue
        r["attempts"] += 1
        r["requests"] += u["requests"]
        r["input_tokens"] += u["input"]
        r["cache_write_tokens"] += u["cache_write"]
        r["cache_read_tokens"] += u["cache_read"]
        r["output_tokens"] += u["output"]
        raw = extract_diff(text)
        if not raw:
            outcome, feedback, prev_diff = "no_diff", "(your reply held no diff)", ""
            r["attempt_outcomes"].append(outcome)
            continue
        patch, why, st = rebuild(root, raw, protected)
        if why == "test_edit_rejected":
            outcome, feedback, prev_diff = why, "REJECTED: the diff edits a test file. Tests are read-only; fix the code.", raw
            r["attempt_outcomes"].append(outcome)
            continue
        if patch is None or not git_apply(root, patch, check_only=True):
            outcome = "no_diff" if why == "no_diff" else "apply_failed"
            feedback = "the diff did not apply: its context/removed lines do not match the file text"
            prev_diff = raw
            r["attempt_outcomes"].append(outcome)
            continue
        git_apply(root, patch)
        rc, tail2 = run_check(root, check, check_timeout)
        r["check_runs"] += 1
        if rc == 0 and snapshot(root, protected) == before:
            r.update(diff_files=st["files"], diff_added=st["added"], diff_removed=st["removed"])
            r["attempt_outcomes"].append("accepted")
            r["outcome"] = "accepted"
            return _finish(r, t0)
        git_apply(root, patch, reverse=True)
        outcome, feedback, prev_diff = "check_failed", tail2, patch
        r["attempt_outcomes"].append(outcome)
        r.update(diff_files=st["files"], diff_added=st["added"], diff_removed=st["removed"])
    r["outcome"] = outcome
    return _finish(r, t0)


def _finish(r: dict, t0: float) -> dict:
    r["total_input_tokens"] = r["input_tokens"] + r["cache_write_tokens"] + r["cache_read_tokens"]
    r["seconds"] = round(time.monotonic() - t0, 1)
    assert r["outcome"] in OUTCOMES
    return r


def default_receipts() -> Path:
    return Path(os.environ.get("SISO_PATCH_RECEIPTS",
                               os.path.expanduser("~/.local/share/siso/siso-patch/receipts.jsonl")))


def write_receipt(r: dict, path: Path | None = None) -> None:
    path = path or default_receipts()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(r, sort_keys=True) + "\n")
