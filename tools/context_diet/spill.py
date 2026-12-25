"""siso-spill: cap a READ-ONLY command's output and keep the rest behind a content-addressed handle.

  siso-spill run  [--cap N] [--label L] (--sh 'CMD' | -- ARGV...)  run; print <= cap bytes; spill the rest
  siso-spill show HANDLE [--lines A:B | --grep PAT [-C N]] [--cap N] bounded, line-numbered view of a spilled blob
  siso-spill cat  HANDLE [--bytes A:B]                              the EXACT bytes (sha256-verified), uncapped
  siso-spill path HANDLE                                            the blob's path
  siso-spill gc   [--max-age-h 72]                                  delete blobs older than the TTL
  siso-spill stats [--json]                                         spills, fetches, re-fetch rate (numbers only)
  siso-spill measure [--claude DIR..] [--codex DIR..] [--json]      before/after bytes on recorded command shapes

Contract (each is a test in bin/tests/test_siso_spill.py):
  - Exit 0 and stdout <= cap: printed verbatim, nothing stored.
  - Exit 0 and stdout > cap: the blob goes to $SISO_SPILL_DIR/<sha256[:16]> (0600, written atomically). The caller sees
    a head (~60% of cap), ONE handle line, then a tail (~30%), cut on line boundaries.
  - Exit != 0: stdout is printed IN FULL, never capped, never stored. A failure's output is never hidden.
  - stderr is always passed through verbatim on stderr, success or failure.
  - The exit code is always the command's own (a signal N becomes 128+N, like a shell).
  - Fail open: if the store cannot be written, or the blob is over the store budget, the full output is printed.
  - `cat` re-hashes the blob and refuses (exit 2) if the bytes no longer match the handle, so a handle returns the
    exact bytes or nothing.
Privacy: the store holds output the agent asked for, locally (0700 dir, 0600 files, 72 h TTL). The meter
($SISO_SPILL_DIR/.meter.jsonl) holds numbers, a program-name enum and the content hash: never command or output text.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time

DEFAULT_CAP = 4000
MIN_CAP = 500
HEAD_FRAC, TAIL_FRAC = 0.6, 0.3
TTL_H = 72.0
STORE_BUDGET = int(os.environ.get("SISO_SPILL_MAX_MB", "200")) * 1024 * 1024
METER_MAX = 1024 * 1024
LABEL_OK = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
HANDLE_RE = re.compile(r"^[0-9a-f]{6,16}$")
CHUNK = 1 << 16
EXIT_USAGE = 2


# ---------------------------------------------------------------- store

def store_dir() -> str:
    return os.environ.get("SISO_SPILL_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "siso-spill")


def _label(raw: str) -> str:
    return raw if LABEL_OK.match(raw or "") else ("other" if raw else "")


def meter(event: dict) -> None:
    """Append one numbers-only event. Never raises: the meter must not change a command's outcome."""
    try:
        d = store_dir()
        if not os.path.isdir(d):
            return
        p = os.path.join(d, ".meter.jsonl")
        if os.path.exists(p) and os.path.getsize(p) > METER_MAX:
            with open(p, "rb") as f:
                f.seek(-METER_MAX // 2, os.SEEK_END)
                keep = f.read().split(b"\n", 1)[-1]
            with open(p, "wb") as f:
                f.write(keep)
        fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps({"t": int(time.time()), **event}, separators=(",", ":")) + "\n")
    except Exception:
        pass


def store_bytes(d: str) -> int:
    n = 0
    for name in os.listdir(d):
        if not name.startswith("."):
            try:
                n += os.path.getsize(os.path.join(d, name))
            except OSError:
                pass
    return n


def gc(max_age_h: float = TTL_H) -> int:
    d, now, n = store_dir(), time.time(), 0
    if not os.path.isdir(d):
        return 0
    for name in os.listdir(d):
        p = os.path.join(d, name)
        stale_tmp = name.startswith(".tmp-")
        if (not name.startswith(".") or stale_tmp) and os.path.isfile(p):
            age = now - os.path.getmtime(p)
            if age > max_age_h * 3600 or (stale_tmp and age > 3600):
                try:
                    os.unlink(p)
                    n += 1
                except OSError:
                    pass
    return n


def put_file(tmp: str, digest: str) -> str:
    """Move a finished temp blob to its content address. Returns the 16-hex handle."""
    h = digest[:16]
    path = os.path.join(store_dir(), h)
    if os.path.exists(path):
        os.unlink(tmp)
        os.utime(path)  # same bytes already stored: refresh the TTL
    else:
        os.replace(tmp, path)
    return h


def put(data: bytes) -> str:
    """Store bytes (used by siso-chain batch). Raises OSError when the store is unavailable."""
    d = store_dir()
    os.makedirs(d, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return put_file(tmp, hashlib.sha256(data).hexdigest())


def resolve(handle: str) -> str:
    if not HANDLE_RE.match(handle or ""):
        raise LookupError("bad handle (expect 6-16 hex chars)")
    d = store_dir()
    hits = [n for n in os.listdir(d) if n.startswith(handle) and not n.startswith(".")] if os.path.isdir(d) else []
    if len(hits) != 1:
        raise LookupError(f"handle {handle} " + ("not found (expired? re-run the command)" if not hits
                                                  else "is ambiguous; give more hex digits"))
    return os.path.join(d, hits[0])


# ---------------------------------------------------------------- render

def _lines(data: bytes) -> list[bytes]:
    """Split on \n only (keeping it), so counts agree with `show` and with wc -l."""
    parts = data.split(b"\n")
    out = [p + b"\n" for p in parts[:-1]]
    if parts[-1]:
        out.append(parts[-1])
    return out


def _take_lines(lines: list[bytes], budget: int) -> int:
    n = used = 0
    for ln in lines:
        if used + len(ln) > budget:
            break
        used += len(ln)
        n += 1
    return n


def render_blob(path: str, size: int, cap: int, handle: str, label: str = "") -> bytes:
    """Head + handle line + tail of a stored blob, read without loading more than ~cap bytes of it."""
    with open(path, "rb") as f:
        return render_fh(f, size, cap, handle, label)


def render_fh(f, size: int, cap: int, handle: str, label: str = "") -> bytes:
    hb, tb = int(cap * HEAD_FRAC), int(cap * TAIL_FRAC)
    total_lines, last = 0, b""
    while True:
        chunk = f.read(CHUNK)
        if not chunk:
            break
        total_lines += chunk.count(b"\n")
        last = chunk
    if last and not last.endswith(b"\n"):
        total_lines += 1
    f.seek(0)
    head_raw = f.read(hb + 1)
    f.seek(max(0, size - tb - 1))
    tail_raw = f.read()
    head_lines = _lines(head_raw)
    nh = _take_lines(head_lines, hb)
    head = b"".join(head_lines[:nh])
    partial_head = False
    if nh == 0:  # one giant first line: show its first bytes and say so
        head, partial_head = head_raw[:hb], True
    tail_lines = _lines(tail_raw)
    if size > tb + 1 and tail_lines:
        tail_lines = tail_lines[1:]  # the first piece is a partial line
    nt = _take_lines(list(reversed(tail_lines)), tb)
    tail = b"".join(tail_lines[len(tail_lines) - nt:]) if nt else b""
    a = nh + 1
    b = max(a, total_lines - nt)
    lab = f"{label} " if label else ""
    if partial_head:
        where = f"showing bytes 0-{len(head)}; More: siso-spill cat {handle} --bytes {len(head)}:{len(head) + 4000}"
    else:
        where = f"elided lines {a}-{b}; More: siso-spill show {handle} --lines {a}:{min(b, a + 80)} | --grep PAT"
    mark = (f"[siso-spill {handle} {lab}{size:,} B {total_lines:,} lines; {where}; "
            f"exact bytes: siso-spill cat {handle}]\n").encode()
    if head and not head.endswith(b"\n"):
        head += b"\n"
    return head + mark + tail


def render(data: bytes, cap: int, label: str = "") -> tuple[bytes, str | None]:
    """In-memory form for callers that already hold the bytes. Returns (view, handle or None)."""
    if len(data) <= cap:
        return data, None
    h = put(data)
    return render_blob(os.path.join(store_dir(), h), len(data), cap, h, label), h


# ---------------------------------------------------------------- run

def user_shell() -> str:
    """The caller's shell (Claude's Bash and Codex exec run zsh here), so globs and quoting behave the same as the
    unwrapped command. $SISO_SPILL_SHELL overrides; anything that is not an absolute executable falls back to /bin/sh."""
    for sh in (os.environ.get("SISO_SPILL_SHELL"), os.environ.get("SHELL")):
        if sh and os.path.isabs(sh) and os.access(sh, os.X_OK):
            return sh
    return "/bin/sh"


def _rc(code: int) -> int:
    return 128 - code if code < 0 else code


def _write(stream, data: bytes) -> None:
    stream.buffer.write(data)
    stream.flush()


def run(cmd, shell: bool, cap: int, label: str, out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    argv = [user_shell(), "-c", cmd] if shell else list(cmd)
    d = store_dir()
    try:
        os.makedirs(d, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
        os.fchmod(fd, 0o600)
    except OSError as e:
        # Fail open: no store, so run with plain pass-through and change nothing.
        _write(err, f"siso-spill: store unavailable ({e.__class__.__name__}); output not capped\n".encode())
        try:
            return _rc(subprocess.call(argv))
        except OSError:
            return 127
    try:
        with os.fdopen(fd, "w+b") as f:
            try:
                p = subprocess.run(argv, stdout=f, stderr=subprocess.PIPE, check=False)
                rc, errb = _rc(p.returncode), p.stderr
            except OSError as e:
                rc, errb = 127, f"siso-spill: {e.__class__.__name__}: {argv[0]}\n".encode()
            size = f.tell()
            f.seek(0)
            spilled = rc == 0 and size > cap
            if not spilled:
                # Small output, or a failure: the full bytes, exactly as produced.
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    out.buffer.write(chunk)
                out.flush()
            else:
                h = hashlib.sha256()
                while True:
                    chunk = f.read(CHUNK)
                    if not chunk:
                        break
                    h.update(chunk)
        if not spilled:
            os.unlink(tmp)
            meter({"ev": "fail" if rc else "pass", "label": label, "bytes": size})
        else:
            try:
                if size + store_bytes(d) > STORE_BUDGET:
                    gc(0.5)
                if size + store_bytes(d) > STORE_BUDGET:
                    raise OSError("store budget")
                handle = put_file(tmp, h.hexdigest())
                view = render_blob(os.path.join(d, handle), size, cap, handle, label)
            except OSError as e:  # fail open: never lose data
                _write(err, f"siso-spill: store unavailable ({e}); printing full output\n".encode())
                with open(tmp, "rb") as f:
                    while True:
                        chunk = f.read(CHUNK)
                        if not chunk:
                            break
                        out.buffer.write(chunk)
                out.flush()
                os.unlink(tmp)
                meter({"ev": "pass", "label": label, "bytes": size})
            else:
                _write(out, view)
                meter({"ev": "spill", "label": label, "bytes": size, "shown": len(view), "h": handle})
        if errb:
            _write(err, errb)
        return rc
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------- show / cat

def verified_bytes(path: str) -> bytes:
    with open(path, "rb") as f:
        data = f.read()
    if not hashlib.sha256(data).hexdigest().startswith(os.path.basename(path)):
        raise ValueError("blob no longer matches its handle (modified on disk); re-run the command")
    return data


def show(handle: str, rng=None, pat=None, ctx: int = 0, cap: int = DEFAULT_CAP, out=None) -> int:
    out = out or sys.stdout
    path = resolve(handle)
    # Split on \n only, so line numbers match the byte-level count in the handle line.
    lines = verified_bytes(path).decode("utf-8", "replace").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if rng:
        sel = list(range(max(1, rng[0]), min(len(lines), rng[1]) + 1))
    elif pat is not None:
        hit = [n for n, ln in enumerate(lines, 1) if pat.search(ln)]
        sel = sorted({m for n in hit for m in range(max(1, n - ctx), min(len(lines), n + ctx) + 1)})
    else:
        sel = list(range(1, len(lines) + 1))
    buf, used = [], 0
    for n in sel:
        s = f"{n}:{lines[n - 1]}\n"
        if used + len(s) > cap:  # show never re-floods context: it stops and says where
            buf.append(f"[siso-spill show: cap {cap} reached at line {n}; narrow with --lines {n}:{n + 80} "
                       f"or get exact bytes with siso-spill cat {os.path.basename(path)}]\n")
            break
        buf.append(s)
        used += len(s)
    out.write("".join(buf))
    out.flush()
    meter({"ev": "fetch", "how": "show", "h": os.path.basename(path), "bytes": used})
    return 0


def cat(handle: str, brange=None, out=None) -> int:
    out = out or sys.stdout
    path = resolve(handle)
    data = verified_bytes(path)
    if brange:
        data = data[max(0, brange[0]):max(0, brange[1])]
    _write(out, data)
    meter({"ev": "fetch", "how": "cat", "h": os.path.basename(path), "bytes": len(data)})
    return 0


# ---------------------------------------------------------------- stats

def stats() -> dict:
    p = os.path.join(store_dir(), ".meter.jsonl")
    ev = {"pass": 0, "fail": 0, "spill": 0, "fetch": 0}
    before = after = 0
    spilled, fetched, by_label = set(), set(), {}
    if os.path.exists(p):
        with open(p) as f:
            for line in f:
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                k = e.get("ev")
                if k not in ev:
                    continue
                ev[k] += 1
                b = int(e.get("bytes") or 0)
                if k in ("pass", "fail"):
                    before += b
                    after += b
                elif k == "spill":
                    before += b
                    after += int(e.get("shown") or 0)
                    spilled.add(e.get("h"))
                    lab = by_label.setdefault(e.get("label") or "-", {"spills": 0, "bytes": 0, "shown": 0})
                    lab["spills"] += 1
                    lab["bytes"] += b
                    lab["shown"] += int(e.get("shown") or 0)
                else:
                    fetched.add(e.get("h"))
    rate = round(len(fetched & spilled) / len(spilled), 3) if spilled else None
    return {"schema": "siso-spill-stats/1", "runs": ev["pass"] + ev["fail"] + ev["spill"], "spills": ev["spill"],
            "failures_passed_through": ev["fail"], "fetch_calls": ev["fetch"],
            "handles_spilled": len(spilled), "handles_refetched": len(fetched & spilled),
            "refetch_rate": rate, "bytes_before": before, "bytes_after": after,
            "est_tokens_before": before // 4, "est_tokens_after": after // 4,
            "token_note": "ESTIMATE at 4 bytes/token", "by_label": by_label}


# ---------------------------------------------------------------- CLI

USAGE = __doc__.split("\n\n")[0]


def _int(v: str, what: str) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        raise SystemExit(f"siso-spill: {what} needs an integer")


def _pair(v: str, what: str) -> tuple[int, int]:
    try:
        a, b = v.split(":")
        return int(a), int(b)
    except (AttributeError, ValueError):
        raise SystemExit(f"siso-spill: {what} needs A:B")


def cmd_run(argv: list[str]) -> int:
    cap = _int(os.environ.get("SISO_SPILL_CAP", str(DEFAULT_CAP)), "SISO_SPILL_CAP")
    label, sh, args, i = "", None, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("--cap", "--label", "--sh") and i + 1 >= len(argv):
            print(f"siso-spill run: {a} needs a value", file=sys.stderr)
            return EXIT_USAGE
        if a == "--cap":
            cap = _int(argv[i + 1], "--cap"); i += 2
        elif a == "--label":
            label = _label(argv[i + 1]); i += 2
        elif a == "--sh":
            sh = argv[i + 1]; i += 2
        elif a == "--":
            args = argv[i + 1:]; break
        else:
            print(f"siso-spill run: unknown option {a}", file=sys.stderr)
            return EXIT_USAGE
    if (sh is None) == (not args) or (sh is not None and args):
        print("siso-spill run: give exactly one of --sh 'CMD' or -- ARGV", file=sys.stderr)
        return EXIT_USAGE
    return run(sh if sh is not None else args, sh is not None, max(MIN_CAP, cap), label)


def cmd_show(argv: list[str]) -> int:
    if not argv:
        print("siso-spill show HANDLE [--lines A:B | --grep PAT [-C N]] [--cap N]", file=sys.stderr)
        return EXIT_USAGE
    handle, rest = argv[0], argv[1:]
    cap, rng, pat, ctx, i = DEFAULT_CAP, None, None, 0, 0
    while i < len(rest):
        a = rest[i]
        v = rest[i + 1] if i + 1 < len(rest) else None
        if a == "--lines":
            rng = _pair(v, "--lines")
        elif a == "--grep":
            try:
                pat = re.compile(v or "")
            except re.error as e:
                raise SystemExit(f"siso-spill: bad --grep pattern ({e})")
        elif a == "-C":
            ctx = _int(v, "-C")
        elif a == "--cap":
            cap = max(MIN_CAP, _int(v, "--cap"))
        else:
            print(f"siso-spill show: unknown option {a}", file=sys.stderr)
            return EXIT_USAGE
        i += 2
    return show(handle, rng, pat, ctx, cap)


def cmd_cat(argv: list[str]) -> int:
    if not argv:
        print("siso-spill cat HANDLE [--bytes A:B]", file=sys.stderr)
        return EXIT_USAGE
    brange = None
    if argv[1:2] == ["--bytes"]:
        brange = _pair(argv[2] if len(argv) > 2 else None, "--bytes")
    elif argv[1:]:
        print(f"siso-spill cat: unknown option {argv[1]}", file=sys.stderr)
        return EXIT_USAGE
    return cat(argv[0], brange)


def cmd_path(argv: list[str]) -> int:
    print(resolve(argv[0] if argv else ""))
    return 0


def cmd_gc(argv: list[str]) -> int:
    age = TTL_H
    if "--max-age-h" in argv:
        i = argv.index("--max-age-h")
        try:
            age = float(argv[i + 1])
        except (IndexError, ValueError):
            raise SystemExit("siso-spill: --max-age-h needs a number")
    print(f"siso-spill gc: removed {gc(age)}")
    return 0


def cmd_stats(argv: list[str]) -> int:
    s = stats()
    if "--json" in argv:
        print(json.dumps(s, separators=(",", ":")))
        return 0
    rate = "unknown (no spills yet)" if s["refetch_rate"] is None else s["refetch_rate"]
    print(f"siso-spill: {s['runs']} runs, {s['spills']} spilled, {s['failures_passed_through']} failures passed "
          f"through; re-fetch {s['handles_refetched']}/{s['handles_spilled']} handles = {rate}")
    print(f"bytes {s['bytes_before']:,} -> {s['bytes_after']:,}; est. tokens {s['est_tokens_before']:,} -> "
          f"{s['est_tokens_after']:,} (ESTIMATE, 4 B/token)")
    return 0


def cmd_measure(argv: list[str]) -> int:
    from context_diet import spill_measure
    return spill_measure.main(argv)


COMMANDS = {"run": cmd_run, "show": cmd_show, "cat": cmd_cat, "path": cmd_path, "gc": cmd_gc,
            "stats": cmd_stats, "measure": cmd_measure}


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0
    fn = COMMANDS.get(argv[0])
    if not fn:
        print(f"siso-spill: unknown command {argv[0]!r}\n{USAGE}", file=sys.stderr)
        return EXIT_USAGE
    try:
        return fn(argv[1:])
    except (LookupError, ValueError) as e:
        print(f"siso-spill: {e}", file=sys.stderr)
        return EXIT_USAGE
    except BrokenPipeError:
        return 0
