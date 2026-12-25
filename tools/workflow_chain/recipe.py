"""siso-chain run FILE / siso-chain batch: several steps in ONE agent call, one compact line per step.

  siso-chain run FILE.toml|FILE.json [--repo PATH] [--resume] [--force STEP]... [--json]
  siso-chain batch [--cap N] [--keep-going] [--repo PATH] [--json] -- CMD ARGS ::: CMD ARGS ::: ...

Chain file (TOML or JSON; recipes live in agents/chains/*.toml):
  [chain]
  name = "ship-check"
  [[step]]
  id = "lint"   kind = "verify"   run = ["npm", "run", "lint"]   inputs = ["src/**/*.ts"]
  [[step]]
  id = "push"   kind = "remote"   needs = ["lint"]   run = ["git", "push"]
  [[step]]
  id = "ci"     kind = "wait"     run = ["gh", "pr", "checks"]   until = { every_s = 30, max_s = 900 }

Step keys: id, kind (read|verify|mutate|remote|wait), run (argv LIST: a string is rejected, there is no implicit
shell), needs (earlier step ids), inputs (globs for the resume key), env, timeout_s (default 1800), until (wait only:
every_s, max_s, exit), keep (keep the log on PASS), show (print the step's output, capped by siso-spill with a handle).

Contract (tests: bin/tests/test_siso_chain_recipe.py):
  - Steps run in file order. The FIRST failure stops the chain; every later step prints BLOCKED and does not run.
  - Each step prints one line: `i/n id VERDICT [rc=N] secs bytes [log: path]`. Last line:
    `CHAIN name OK (k/n)` or `CHAIN name FAIL at STEP (rc=N) (k/n) (resume: ...)`.
  - A failed step's own output is printed after its line (the last 32 KB; the full bytes stay in the log), so the
    error is always visible.
  - kind=verify runs through quiet-pass, so EMPTY / SKIPPED-ALL (0 tests) fail closed.
  - Exits match siso-chain: 0 ok, 1 a step failed, 2 invalid file or an UNKNOWN crashed side effect.
  - --resume marks an unchanged PASS as CACHED (key: argv, env, HEAD, sha256 of each input file). A mutate or remote
    step left STARTED by a crash is UNKNOWN (exit 2) and is never retried blindly; --force STEP overrides.
  - batch runs independent argv commands in order, one `== i prog rc=N bytes` header each; a successful output over
    --cap shows head + siso-spill handle + tail (exact bytes: `siso-spill cat HANDLE`); a failing step's output is
    printed in full. It stops at the first non-zero step (BLOCKED after it) unless --keep-going. Exit 1 on any failure.
State: `<git dir>/siso-chain/<name>.json`, written atomically (never inside the work tree).
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EXIT_OK, EXIT_FAIL, EXIT_INCOMPLETE = 0, 1, 2
KINDS = {"read", "verify", "mutate", "remote", "wait"}
SIDE_EFFECT = {"mutate", "remote"}
STEP_KEYS = {"id", "kind", "run", "needs", "inputs", "env", "timeout_s", "until", "keep", "show"}
FAIL_SHOW = 32 * 1024
BATCH_TIMEOUT = float(os.environ.get("SISO_CHAIN_BATCH_TIMEOUT", "120"))
CHECKOUT_BIN = Path(__file__).resolve().parents[2] / "bin"


# ---------------------------------------------------------------- load

def load_chain(path: str) -> dict:
    with open(path, "rb") as f:
        raw = f.read()
    if path.endswith(".json"):
        doc = json.loads(raw)
    else:
        import tomllib
        doc = tomllib.loads(raw.decode())
    if not isinstance(doc, dict):
        raise ValueError("chain file must be a table/object")
    name = (doc.get("chain") or {}).get("name") or os.path.splitext(os.path.basename(path))[0]
    if not isinstance(name, str) or not name.replace("-", "").replace("_", "").replace(".", "").isalnum():
        raise ValueError(f"bad chain name {name!r} (letters, digits, - _ . only)")
    steps = doc.get("step") or doc.get("steps") or []
    if not isinstance(steps, list) or not steps:
        raise ValueError("chain has no steps")
    seen: set[str] = set()
    for s in steps:
        if not isinstance(s, dict):
            raise ValueError("each step must be a table/object")
        sid = s.get("id")
        if not isinstance(sid, str) or not sid or sid in seen:
            raise ValueError(f"step id missing or duplicate: {sid!r}")
        extra = set(s) - STEP_KEYS
        if extra:
            raise ValueError(f"{sid}: unknown key(s) {sorted(extra)}")
        if s.setdefault("kind", "read") not in KINDS:
            raise ValueError(f"{sid}: unknown kind {s['kind']!r}")
        run = s.get("run")
        if not isinstance(run, list) or not run or not all(isinstance(a, str) for a in run):
            raise ValueError(f"{sid}: run must be a non-empty argv list of strings (no implicit shell)")
        for n in s.get("needs", []):
            if n not in seen:
                raise ValueError(f"{sid}: needs {n!r}, which is not an earlier step")
        if s.get("until") is not None and s["kind"] != "wait":
            raise ValueError(f"{sid}: until is only for kind=wait")
        seen.add(sid)
    return {"name": name, "steps": steps}


# ---------------------------------------------------------------- state

def _git(root: str, *args: str) -> str:
    try:
        r = subprocess.run(["git", "-C", root, *args], capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def head(root: str) -> str:
    return _git(root, "rev-parse", "HEAD")


def step_key(step: dict, root: str, head_sha: str) -> str:
    h = hashlib.sha256(json.dumps([step["run"], step.get("env", {}), head_sha], sort_keys=True).encode())
    for pat in sorted(step.get("inputs", [])):
        for p in sorted(glob.glob(os.path.join(root, pat), recursive=True)):
            if os.path.isfile(p):
                h.update(os.path.relpath(p, root).encode())
                with open(p, "rb") as f:
                    h.update(hashlib.sha256(f.read()).digest())
    return h.hexdigest()[:16]


def state_file(root: str, name: str) -> str:
    """<git dir>/siso-chain/<name>.json. Worktrees have a .git FILE, so ask git; outside git use ~/.cache."""
    gd = _git(root, "rev-parse", "--absolute-git-dir")
    if gd:
        base = os.path.join(gd, "siso-chain")
    else:
        tag = hashlib.sha256(os.path.realpath(root).encode()).hexdigest()[:12]
        base = os.path.join(os.path.expanduser("~"), ".cache", "siso-chain", tag)
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, f"{name}.json")


def save(path: str, st: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(st, f)
    os.replace(tmp, path)


# ---------------------------------------------------------------- run

def quiet_pass() -> str | None:
    env = os.environ.get("SISO_QUIET_PASS")
    if env:
        return env
    sib = CHECKOUT_BIN / "quiet-pass"
    if sib.is_file() and os.access(sib, os.X_OK):
        return str(sib)
    return shutil.which("quiet-pass")


def _rc(code: int) -> int:
    return 128 - code if code < 0 else code


def run_once(step: dict, root: str) -> tuple[int, int, str]:
    env = {**os.environ, **{k: str(v) for k, v in step.get("env", {}).items()}}
    env.pop("PYTHONPATH", None)
    timeout = float(step.get("timeout_s", 1800))
    fd, log = tempfile.mkstemp(prefix=f"siso-chain-{step['id']}-", suffix=".log")
    if step["kind"] == "verify":
        qp = quiet_pass()
        if not qp:
            with os.fdopen(fd, "wb") as f:
                f.write(b"siso-chain: quiet-pass not found; a verify step cannot pass without it\n")
            return 127, os.path.getsize(log), log
        cmd = [qp, "--keep", "--label", step["id"], "--", *step["run"]]
    else:
        cmd = step["run"]
    with os.fdopen(fd, "wb") as f:
        try:
            rc = subprocess.call(cmd, cwd=root, env=env, stdout=f, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, timeout=timeout)
        except FileNotFoundError:
            f.write(f"siso-chain: command not found: {cmd[0]}\n".encode())
            rc = 127
        except PermissionError:
            f.write(f"siso-chain: not executable: {cmd[0]}\n".encode())
            rc = 126
        except subprocess.TimeoutExpired:
            f.write(f"siso-chain: timed out after {timeout:g}s\n".encode())
            rc = 124
    return _rc(rc), os.path.getsize(log), log


def run_step(step: dict, root: str) -> tuple[int, int, str]:
    until = step.get("until")
    if step["kind"] != "wait" or not until:
        return run_once(step, root)
    deadline = time.monotonic() + float(until.get("max_s", 600))
    want = int(until.get("exit", 0))
    while True:
        rc, size, log = run_once(step, root)
        if rc == want:
            return 0, size, log
        if time.monotonic() >= deadline:
            return (rc or 1), size, log
        os.unlink(log)
        time.sleep(float(until.get("every_s", 15)))


def _tail_bytes(path: str, n: int) -> tuple[bytes, int]:
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        f.seek(max(0, size - n))
        return f.read(), max(0, size - n)


def _print_failure(log: str, out) -> None:
    data, skipped = _tail_bytes(log, FAIL_SHOW)
    if skipped:
        print(f"[... {skipped:,} earlier bytes in log: {log}]", file=out)
    text = data.decode("utf-8", "replace")
    if text:
        out.write(text if text.endswith("\n") else text + "\n")


def _capped(data: bytes, cap: int, label: str) -> str:
    """siso-spill view of a successful output: head + handle + tail when over the cap; verbatim otherwise."""
    if len(data) <= cap:
        return data.decode("utf-8", "replace")
    try:
        from context_diet import spill
        view, _h = spill.render(data, cap, label)
        return view.decode("utf-8", "replace")
    except Exception:  # no store: fail open with the full bytes rather than silently dropping them
        return data.decode("utf-8", "replace")


def run_chain(path: str, root: str, resume: bool = False, force: tuple[str, ...] = (),
              as_json: bool = False, out=None, cap: int = 4000) -> int:
    out = out or sys.stdout
    try:
        chain = load_chain(path)
    except Exception as e:  # noqa: BLE001 - any parse error is an invalid file
        if as_json:
            print(json.dumps({"chain": None, "verdict": "INVALID", "error": str(e)[:300]}), file=out)
        else:
            print(f"CHAIN ? INVALID ({str(e)[:300]})", file=out)
        return EXIT_INCOMPLETE
    unknown = [f for f in force if f not in {s["id"] for s in chain["steps"]}]
    if unknown:
        print(f"CHAIN {chain['name']} INVALID (--force names no step: {', '.join(unknown)})", file=out)
        return EXIT_INCOMPLETE
    sp = state_file(root, chain["name"])
    prior = {}
    if resume and os.path.exists(sp):
        try:
            with open(sp) as f:
                prior = json.load(f).get("steps", {})
        except (OSError, ValueError):
            prior = {}
    st = {"chain": chain["name"], "steps": dict(prior)}
    sha = head(root)
    n = len(chain["steps"])
    results, verdicts, failed_at, failed_rc, rc_all = [], {}, None, None, EXIT_OK
    for i, step in enumerate(chain["steps"], 1):
        sid, kind = step["id"], step["kind"]
        key = step_key(step, root, sha)
        p = prior.get(sid, {})
        row = {"i": i, "id": sid, "kind": kind}
        fail_log = None
        if failed_at or any(verdicts.get(x) not in ("PASS", "CACHED") for x in step.get("needs", [])):
            row["verdict"] = "BLOCKED"
        elif resume and p.get("verdict") == "STARTED" and kind in SIDE_EFFECT and sid not in force:
            row["verdict"] = "UNKNOWN"  # crashed mid side effect: refuse to guess (IDEA-040)
            failed_at, rc_all = sid, EXIT_INCOMPLETE
        elif resume and p.get("verdict") == "PASS" and p.get("key") == key and sid not in force:
            row.update(verdict="CACHED", secs=0.0, bytes=0)
        else:
            st["steps"][sid] = {"key": key, "verdict": "STARTED", "head": sha}
            save(sp, st)
            t0 = time.monotonic()
            rc, size, log = run_step(step, root)
            v = "PASS" if rc == 0 else ("EMPTY" if rc == 5 and kind == "verify" else "FAIL")
            row.update(verdict=v, rc=rc, secs=round(time.monotonic() - t0, 1), bytes=size)
            if v == "PASS" and step.get("show"):
                with open(log, "rb") as f:
                    row["output"] = _capped(f.read(), cap, sid.lower()[:24])
            if v == "PASS" and not step.get("keep"):
                os.unlink(log)
            else:
                row["log"] = log
            if v != "PASS":
                fail_log = log
            st["steps"][sid] = {"key": key, "verdict": v, "head": sha}
            save(sp, st)
            if v != "PASS":
                failed_at, failed_rc, rc_all = sid, rc, EXIT_FAIL
        verdicts[sid] = row["verdict"]
        results.append(row)
        if not as_json:
            rcs = f" rc={row['rc']}" if row.get("rc") else ""
            extra = f" log: {row['log']}" if "log" in row else ""
            print(f"{i}/{n} {sid} {row['verdict']}{rcs} {row.get('secs', 0)}s {row.get('bytes', 0)}B{extra}", file=out)
            if row.get("output"):
                out.write(row["output"] if row["output"].endswith("\n") else row["output"] + "\n")
            if fail_log:
                _print_failure(fail_log, out)
        elif fail_log:
            row["error_tail"] = _tail_bytes(fail_log, FAIL_SHOW)[0].decode("utf-8", "replace")
    ok = rc_all == EXIT_OK
    done = sum(v in ("PASS", "CACHED") for v in verdicts.values())
    if ok:
        tail = "OK"
    elif rc_all == EXIT_FAIL:
        tail = f"FAIL at {failed_at} (rc={failed_rc})"
    else:
        tail = f"INCOMPLETE at {failed_at} (crashed side effect; verify by hand, then --force {failed_at})"
    if as_json:
        print(json.dumps({"chain": chain["name"], "verdict": "OK" if ok else tail.split()[0], "failed_at": failed_at,
                          "failed_rc": failed_rc, "exit": rc_all, "steps": results}), file=out)
    else:
        hint = "" if ok else f" (resume: siso-chain run {path} --resume)"
        print(f"CHAIN {chain['name']} {tail} ({done}/{n}){hint}", file=out)
    return rc_all


# ---------------------------------------------------------------- batch

def split_groups(argv: list[str]) -> list[list[str]]:
    groups, cur = [], []
    for a in argv:
        if a == ":::":
            groups.append(cur)
            cur = []
        else:
            cur.append(a)
    groups.append(cur)
    return groups


def run_batch(argv: list[str], root: str, cap: int = 4000, keep_going: bool = False, as_json: bool = False,
              out=None) -> int:
    """N commands in ONE agent call. Never shells out implicitly: each group is an argv."""
    out = out or sys.stdout
    groups = split_groups(argv)
    if not argv or not all(groups):
        print("BATCH INVALID (empty step; usage: siso-chain batch -- CMD ARGS ::: CMD ARGS)", file=out)
        return EXIT_INCOMPLETE
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    rows, worst, failed_at, failed_rc = [], EXIT_OK, None, None
    for i, g in enumerate(groups, 1):
        prog = os.path.basename(g[0])
        if failed_at and not keep_going:
            rows.append({"i": i, "prog": prog, "verdict": "BLOCKED"})
            if not as_json:
                print(f"== {i} {prog} BLOCKED", file=out)
            continue
        try:
            cp = subprocess.run(g, cwd=root, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, timeout=BATCH_TIMEOUT)
            rc, so, se = _rc(cp.returncode), cp.stdout, cp.stderr
        except FileNotFoundError:
            rc, so, se = 127, b"", f"siso-chain batch: command not found: {g[0]}\n".encode()
        except PermissionError:
            rc, so, se = 126, b"", f"siso-chain batch: not executable: {g[0]}\n".encode()
        except subprocess.TimeoutExpired:
            rc, so, se = 124, b"", f"siso-chain batch: timed out after {BATCH_TIMEOUT:g}s\n".encode()
        if rc == 0:
            body = _capped(so, cap, prog.lower()[:24]) + se.decode("utf-8", "replace")
        else:  # a failure is never capped: stdout and stderr in full
            body = (so + se).decode("utf-8", "replace")
            worst = EXIT_FAIL
            if failed_at is None:
                failed_at, failed_rc = i, rc
        nbytes = len(so) + len(se)
        capped = rc == 0 and len(so) > cap
        rows.append({"i": i, "prog": prog, "verdict": "PASS" if rc == 0 else "FAIL", "rc": rc, "bytes": nbytes,
                     "capped": capped, "output": body})
        if not as_json:
            print(f"== {i} {prog} rc={rc} {nbytes}B" + (" (capped)" if capped else ""), file=out)
            if body:
                out.write(body if body.endswith("\n") else body + "\n")
    n = len(groups)
    if as_json:
        print(json.dumps({"verdict": "OK" if worst == EXIT_OK else "FAIL", "failed_at": failed_at,
                          "failed_rc": failed_rc, "steps": rows}), file=out)
    elif worst == EXIT_OK:
        print(f"BATCH OK ({n} steps)", file=out)
    else:
        print(f"BATCH FAIL at {failed_at} (rc={failed_rc}) ({sum(r['verdict'] == 'PASS' for r in rows)}/{n} passed)",
              file=out)
    return worst


# ---------------------------------------------------------------- CLI glue (called from chain.py)

def cmd_run(args) -> int:
    root = os.path.abspath(args.repo)
    return run_chain(args.file, root, args.resume, tuple(args.force or ()), args.json, cap=args.cap)


def cmd_batch(args) -> int:
    rest = list(args.cmd or [])
    if rest[:1] == ["--"]:
        rest = rest[1:]
    return run_batch(rest, os.path.abspath(args.repo), args.cap, args.keep_going, args.json)
