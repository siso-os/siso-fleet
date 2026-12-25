"""inproc.run(cmd, ...): what subprocess.run gives back for one of our own Python commands, without starting Python.

22 Dec 2026: nine of the slowest suites here held 207 tests and started 2,920 programs. 344 of their 394 seconds went on
waiting for those programs, and 16 on the tests' own work.

Each call runs the command from the top with its own argv, environment, folder, import path and input, and loads our own
modules again, as a fresh start does (test_inproc.py compares the two). With deep=True, a Python command that it starts
through subprocess.run, another tool of ours or a test's fake, runs here as well.

Keep subprocess for git, bash and node, for a command that has to be stopped by a timeout or sends a child's output straight
to its own, and for one real start of each command: that is what proves its first line and its mode. A command that forks or
replaces itself is refused here, because it would take the test with it.
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
import traceback
import types
from pathlib import Path
from unittest import mock

ROOT = str(Path(__file__).resolve().parents[2]) + os.sep
PYTHON = os.path.dirname(os.__file__) + os.sep
_compiled = {}
_start = subprocess.run
_plain = {"cwd", "env", "input", "text", "universal_newlines", "encoding", "check", "capture_output", "timeout", "stdout", "stderr", "stdin"}


def _refuse(*_):
    raise AssertionError("inproc: this command forks or replaces itself; start it with subprocess")


def _ours():
    """Every loaded module that is neither Python's own nor an installed package: a fresh start would load it again."""
    return {n: m for n, m in sys.modules.items() if n != __name__ and (f := getattr(m, "__file__", None))
            and not f.startswith(PYTHON) and "site-packages" not in f}


def _pipe(data=b""):
    return io.TextIOWrapper(io.BytesIO(data), encoding="utf-8", errors="surrogateescape", write_through=True)


def _script(cmd, env):
    """The Python script this command would start, with its arguments; None for anything else."""
    if not isinstance(cmd, (list, tuple)) or not cmd:
        return None
    argv = [os.fspath(a) for a in cmd]
    if argv[0] == sys.executable or os.path.basename(argv[0]).startswith("python3"):
        return argv[1:] if len(argv) > 1 and os.path.isfile(argv[1]) else None
    path = argv[0] if os.sep in argv[0] else shutil.which(argv[0], path=(os.environ if env is None else env).get("PATH"))
    if not path or not os.path.isfile(path):
        return None
    with open(path, "rb") as f:
        return [path, *argv[1:]] if b"python3" in f.readline() else None


def _child(cmd, *more, **kw):
    argv = None if more or set(kw) - _plain or kw.get("stdin") not in (None, subprocess.DEVNULL) else _script(cmd, kw.get("env"))
    if argv is None:
        return _start(cmd, *more, **kw)
    text = bool(kw.get("text") or kw.get("universal_newlines") or kw.get("encoding"))
    done = run(argv, cwd=kw.get("cwd"), env=kw.get("env"), input=kw.get("input"), text=text, deep=True)
    done.args = cmd
    if kw.get("stderr") is subprocess.STDOUT:
        done.stdout, done.stderr = done.stdout + done.stderr, None
    for name in () if kw.get("capture_output") else ("stdout", "stderr"):
        said, to = getattr(done, name), kw.get(name)
        if said is not None and to is not subprocess.PIPE:
            setattr(done, name, None)
            if to is None:
                getattr(sys, name).buffer.write(said.encode() if text else said)
            elif to is not subprocess.DEVNULL:
                os.write(to if isinstance(to, int) else to.fileno(), said.encode() if text else said)
    if kw.get("check"):
        done.check_returncode()
    return done


def run(cmd, *, cwd=None, env=None, input=None, text=False, check=False, deep=False):
    env = {k: os.fspath(v) for k, v in (os.environ if env is None else env).items()}
    argv = _script(cmd, env)
    real = os.path.realpath(argv[0])
    stamp = (real, argv[0], os.stat(real).st_mtime_ns)
    if stamp not in _compiled:
        _compiled[stamp] = compile(Path(real).read_bytes(), argv[0], "exec", dont_inherit=True)
    main = types.ModuleType("__main__")
    main.__file__ = argv[0]
    path = [os.path.dirname(real), *filter(None, env.get("PYTHONPATH", "").split(os.pathsep)),
            *(p for p in sys.path if p and not (p + os.sep).startswith(ROOT))]
    out, err, code = _pipe(), _pipe(), 0
    here, kept = os.getcwd(), {**_ours(), "__main__": sys.modules["__main__"]}
    for name in kept:
        del sys.modules[name]
    sys.modules["__main__"] = main
    try:
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(tempfile, "tempdir", None), \
                mock.patch.object(subprocess, "run", _child if deep else _start), \
                mock.patch.multiple(os, execv=_refuse, execve=_refuse, fork=_refuse, _exit=_refuse), \
                mock.patch.multiple(sys, argv=argv, path=path, stdout=out, stderr=err,
                                    stdin=_pipe(input.encode() if isinstance(input, str) else input or b"")):
            os.chdir(cwd or here)
            try:
                exec(_compiled[stamp], main.__dict__)
            except SystemExit as e:
                code = 0 if e.code is None else e.code if isinstance(e.code, int) else 1
                if code == 1 and not isinstance(e.code, int):
                    print(e.code, file=err)
            except AssertionError as e:
                if str(e).startswith("inproc:"):
                    raise
                traceback.print_exc(file=err)
                code = 1
            except Exception:
                traceback.print_exc(file=err)
                code = 1
    finally:
        os.chdir(here)
        for name in _ours():
            del sys.modules[name]
        sys.modules.update(kept)
    said = [s.buffer.getvalue() for s in (out, err)]
    done = subprocess.CompletedProcess(cmd, code & 0xFF, *(s.decode("utf-8", "replace") if text else s for s in said))
    if check:
        done.check_returncode()
    return done
