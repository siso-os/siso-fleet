"""siso_native: Permanent, zero-dependency C11 & Rust native tool cache, locking, and build engine.

Cache layout (shared byte-for-byte with tools/siso_native/siso_native.mjs):
  ${XDG_CACHE_HOME:-$HOME/.cache}/siso/native/v1/
    <tool_id>-<os>-<arch>-<compiler_abi>-<sha256[:16]>   compiled executable (0755)
    .locks/<key>.lock                                     fcntl.flock build mutex
    .tmp/<key>.<pid>.<tid>                                atomic compile scratch
    .failed/<key>                                         compile/smoke failure sentinel (300s TTL)
    .abi/<hash>.json                                      compiler --version probe cache (0-subproc warm hits)

Direct-exec symlinks:
  ${SISO_NATIVE_BIN_DIR:-$HOME/.siso/native/bin}/<tool_id> -> <cache_root>/<key>
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Sequence

DEFAULT_TIMEOUT_S = 30.0
DEFAULT_FAIL_TTL_S = 300.0
_CACHE_VERSION = "v1"
_KEY_PREFIX = b"siso-native/v1\0"

_TOOL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_CACHE_BIN_RE = re.compile(
    r"^(.+)-(linux|darwin|freebsd|openbsd|netbsd)-(arm64|x86_64|[a-z0-9_]+)-([a-z0-9._-]+)-([0-9a-f]{16})$"
)

_ABI_MEMO: dict[tuple[str, str, int, int, str], str] = {}
_ABI_MEMO_LOCK = threading.Lock()
_INPROC_BUILD_LOCKS: dict[str, threading.Lock] = {}
_INPROC_BUILD_LOCKS_GUARD = threading.Lock()


def _truthy(val: str | None) -> bool:
    if not val:
        return False
    return val.strip().lower() in ("1", "true", "yes", "on")


def _fail_ttl_s() -> float:
    raw = os.environ.get("SISO_NATIVE_FAIL_TTL_S")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_FAIL_TTL_S


def _normalize_lang(lang: str) -> str:
    norm = (lang or "").strip().lower()
    if norm in ("c11", "c"):
        return "c11"
    if norm in ("rust", "rs"):
        return "rust"
    if norm == "cargo":
        return "cargo"
    raise ValueError(f"unsupported native lang: {lang!r} (expected 'c11', 'rust' or 'cargo')")


def _validate_tool_id(tool_id: str) -> str:
    if not isinstance(tool_id, str) or not _TOOL_ID_RE.match(tool_id):
        raise ValueError(f"invalid tool_id: {tool_id!r}")
    return tool_id


def platform_os() -> str:
    p = sys.platform.lower()
    if p.startswith("linux"):
        return "linux"
    if p == "darwin":
        return "darwin"
    return p


def platform_arch() -> str:
    m = platform.machine().lower()
    if m in ("aarch64", "arm64"):
        return "arm64"
    if m in ("x86_64", "amd64", "x64"):
        return "x86_64"
    return re.sub(r"[^a-z0-9_]", "", m) or "unknown"


def cache_dir() -> Path:
    override = os.environ.get("SISO_NATIVE_CACHE_DIR")
    if override:
        return Path(os.path.expanduser(override))
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".cache"
    return base / "siso" / "native" / _CACHE_VERSION


def bin_dir() -> Path:
    override = os.environ.get("SISO_NATIVE_BIN_DIR")
    if override:
        return Path(os.path.expanduser(override))
    return Path.home() / ".siso" / "native" / "bin"


def is_disabled(tool_id: str | None = None) -> bool:
    if _truthy(os.environ.get("SISO_NATIVE_DISABLE")):
        return True
    if tool_id is not None:
        raw = os.environ.get("SISO_NATIVE_DISABLE_IDS", "")
        if raw:
            disabled_ids = {item.strip() for item in raw.split(",") if item.strip()}
            if tool_id in disabled_ids:
                return True
        # For everyone on this machine, until the file is removed: touch ~/.siso/native/off/<tool_id>
        return (bin_dir().parent / "off" / tool_id).exists()
    return False


def resolve_bin(tool_id: str) -> str | None:
    """Fast-path check for direct-exec symlink in ~/.siso/native/bin/<tool_id>."""
    if is_disabled(tool_id):
        return None
    try:
        _validate_tool_id(tool_id)
    except ValueError:
        return None
    candidate = bin_dir() / tool_id
    if os.access(candidate, os.X_OK) and os.path.isfile(candidate):
        return str(candidate)
    return None


def _resolve_executable(candidate: str | None) -> str | None:
    if not candidate:
        return None
    expanded = os.path.expanduser(candidate.strip())
    if not expanded:
        return None
    if os.path.sep in expanded:
        if os.access(expanded, os.X_OK) and os.path.isfile(expanded):
            return expanded
        return None
    return shutil.which(expanded)


def discover_compiler(lang: str) -> str | None:
    """Discover Tier-1 C11 or Tier-2 Rust compiler in deterministic precedence order."""
    norm = _normalize_lang(lang)
    if norm == "c11":
        env_cc = os.environ.get("SISO_NATIVE_CC")
        if env_cc is not None and env_cc.strip() != "":
            return _resolve_executable(env_cc)
        for cand in ("/usr/bin/cc", "cc", "gcc", "clang"):
            found = _resolve_executable(cand)
            if found:
                return found
        return None
    if norm == "cargo":
        env_cargo = os.environ.get("SISO_NATIVE_CARGO")
        if env_cargo is not None and env_cargo.strip() != "":
            return _resolve_executable(env_cargo)
        for cand in (str(Path.home() / ".cargo" / "bin" / "cargo"), "cargo", "/opt/homebrew/bin/cargo", "/usr/local/bin/cargo"):
            found = _resolve_executable(cand)
            if found:
                return found
        return None
    env_rustc = os.environ.get("SISO_NATIVE_RUSTC")
    if env_rustc is not None and env_rustc.strip() != "":
        return _resolve_executable(env_rustc)
    home_cargo = str(Path.home() / ".cargo" / "bin" / "rustc")
    for cand in ("rustc", home_cargo, "/usr/bin/rustc", "/opt/homebrew/bin/rustc", "/usr/local/bin/rustc"):
        found = _resolve_executable(cand)
        if found:
            return found
    return None


def _parse_abi_from_version_line(lang: str, first_line: str) -> str:
    line = first_line.strip()
    lower = line.lower()
    if lang == "rust":
        m = re.search(r"rustc\s+([0-9]+(?:\.[0-9]+)*)", line)
        if m:
            return f"rustc{m.group(1)}"
        digest = hashlib.sha256(line.encode("utf-8", "replace")).hexdigest()[:8]
        return f"rustc-{digest}"
    if lang == "cargo":
        m = re.search(r"cargo\s+([0-9]+(?:\.[0-9]+)*)", line)
        return f"cargo{m.group(1)}" if m else "cargo-" + hashlib.sha256(line.encode("utf-8", "replace")).hexdigest()[:8]
    if "apple clang" in lower:
        m = re.search(r"version\s+([0-9]+(?:\.[0-9]+)*)", lower)
        if m:
            return f"appleclang{m.group(1)}"
    if "clang" in lower:
        m = re.search(r"version\s+([0-9]+(?:\.[0-9]+)*)", lower)
        if m:
            return f"clang{m.group(1)}"
    m = re.search(r"\(gcc\)\s+([0-9]+(?:\.[0-9]+)*)", lower)
    if m:
        return f"gcc{m.group(1)}"
    if "gcc" in lower:
        m = re.search(r"([0-9]+\.[0-9]+(?:\.[0-9]+)*)", lower)
        if m:
            return f"gcc{m.group(1)}"
    digest = hashlib.sha256(line.encode("utf-8", "replace")).hexdigest()[:8]
    return f"cc-{digest}"


def _compiler_env_hint(lang: str) -> str:
    if lang in ("rust", "cargo"):
        return os.environ.get("RUSTUP_TOOLCHAIN", "")
    return ""


def _probe_compiler_version(compiler_path: str, timeout_s: float = 5.0) -> str | None:
    try:
        proc = subprocess.run(
            [compiler_path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    out = (proc.stdout or proc.stderr or "").strip()
    if not out:
        return None
    return out.splitlines()[0].strip()


def compiler_abi(lang: str, compiler_path: str) -> tuple[str | None, str | None]:
    """Return (abi_slug, version_line) with disk+memory caching so warm hits spawn 0 subprocesses."""
    norm = _normalize_lang(lang)
    try:
        real = os.path.realpath(compiler_path)
        st = os.stat(real)
    except OSError:
        return None, None
    env_hint = _compiler_env_hint(norm)
    memo_key = (norm, real, st.st_mtime_ns, st.st_size, env_hint)
    with _ABI_MEMO_LOCK:
        cached_abi = _ABI_MEMO.get(memo_key)
    if cached_abi is not None:
        return cached_abi, None

    abi_dir = cache_dir() / ".abi"
    abi_hash = hashlib.sha256(f"{norm}\0{compiler_path}\0{real}\0{env_hint}".encode("utf-8")).hexdigest()[:16]
    abi_file = abi_dir / f"{abi_hash}.json"
    try:
        data = json.loads(abi_file.read_text(encoding="utf-8"))
        if (
            data.get("lang") == norm
            and data.get("realpath") == real
            and str(data.get("mtime_ns")) == str(st.st_mtime_ns)
            and data.get("size") == st.st_size
            and data.get("env") == env_hint
            and isinstance(data.get("abi"), str)
            and data["abi"]
        ):
            abi = data["abi"]
            with _ABI_MEMO_LOCK:
                _ABI_MEMO[memo_key] = abi
            return abi, data.get("version")
    except (OSError, ValueError, TypeError):
        pass

    version_line = _probe_compiler_version(compiler_path)
    if not version_line:
        return None, None
    abi = _parse_abi_from_version_line(norm, version_line)
    with _ABI_MEMO_LOCK:
        _ABI_MEMO[memo_key] = abi
    try:
        abi_dir.mkdir(parents=True, exist_ok=True)
        tmp = abi_dir / f".{abi_hash}.{os.getpid()}.{threading.get_ident()}.tmp"
        payload = {
            "lang": norm,
            "path": compiler_path,
            "realpath": real,
            "mtime_ns": str(st.st_mtime_ns),
            "size": st.st_size,
            "env": env_hint,
            "abi": abi,
            "version": version_line,
        }
        tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
        os.replace(tmp, abi_file)
    except OSError:
        pass
    return abi, version_line


def cargo_sources(manifest: Path) -> list[Path]:
    """What a cargo project is built from: Cargo.toml, Cargo.lock, build.rs and src/. Tests and notes change nothing."""
    root = manifest.parent
    files = [p for p in (manifest, root / "Cargo.lock", root / "build.rs") if p.is_file()]
    return files + sorted(p for p in (root / "src").rglob("*") if p.is_file())


def compute_cache_key(
    tool_id: str,
    src: str | os.PathLike[str],
    *,
    lang: str = "c11",
    flags: Sequence[str] = (),
    deps: Sequence[str | os.PathLike[str]] = (),
    abi: str,
    os_name: str | None = None,
    arch_name: str | None = None,
) -> str:
    """Compute deterministic cache key matching tools/siso_native/siso_native.mjs byte-for-byte."""
    safe_id = _validate_tool_id(tool_id)
    norm_lang = _normalize_lang(lang)
    os_slug = os_name or platform_os()
    arch_slug = arch_name or platform_arch()

    if norm_lang == "cargo":
        parts = [(p.relative_to(Path(src).parent).as_posix().encode("utf-8"), p.read_bytes()) for p in cargo_sources(Path(src))]
        src_bytes = b"".join(b"%d %s %d " % (len(name), name, len(body)) + body for name, body in parts)
    else:
        src_bytes = Path(src).read_bytes()
    h = hashlib.sha256()
    h.update(_KEY_PREFIX)
    h.update(norm_lang.encode("utf-8") + b"\0")
    h.update(abi.encode("utf-8") + b"\0")
    for flag in sorted(str(f) for f in flags):
        h.update(flag.encode("utf-8") + b"\0")
    h.update(b"\0")
    h.update(src_bytes)
    h.update(b"\0")

    resolved_deps = sorted(os.path.realpath(os.fspath(d)) for d in deps)
    for dep_real in resolved_deps:
        dep_path = Path(dep_real)
        h.update(dep_path.name.encode("utf-8") + b"\0")
        h.update(dep_path.read_bytes())
        h.update(b"\0")

    digest16 = h.hexdigest()[:16]
    return f"{safe_id}-{os_slug}-{arch_slug}-{abi}-{digest16}"


def _atomic_symlink(target: Path, link_path: Path) -> None:
    target_str = str(target)
    try:
        if os.readlink(link_path) == target_str:
            return
    except OSError:
        pass
    link_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_link = link_path.parent / f".{link_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        if os.path.lexists(tmp_link):
            os.unlink(tmp_link)
        os.symlink(target_str, tmp_link)
        os.replace(tmp_link, link_path)
    finally:
        if os.path.lexists(tmp_link):
            try:
                os.unlink(tmp_link)
            except OSError:
                pass


def _split_c11_flags(flags: Sequence[str]) -> tuple[list[str], list[str]]:
    """Place library/framework linker flags after <src> (required by GNU ld --as-needed)."""
    pre: list[str] = []
    post: list[str] = []
    it = iter(flags)
    for raw in it:
        f = str(raw)
        if f == "-framework":
            post.append(f)
            nxt = next(it, None)
            if nxt is not None:
                post.append(str(nxt))
        elif f.startswith("-l") or f.startswith("-Wl,"):
            post.append(f)
        else:
            pre.append(f)
    return pre, post


def _build_command(
    lang: str,
    compiler: str,
    src: Path,
    out_tmp: Path,
    flags: Sequence[str],
    strict: bool,
    os_name: str,
    tool_id: str = "",
) -> list[str]:
    if lang == "cargo":
        # Low priority and two jobs: these machines are busy with agents. The binary has the tool's id for its name.
        return ["nice", "-n", "15", compiler, "build", "--release", "--locked", "--jobs", "2", "--manifest-path", str(src),
                "--bin", tool_id, "--target-dir", f"{out_tmp}.target", *(str(f) for f in flags)]
    if lang == "c11":
        cmd = [compiler, "-std=c11", "-O2", "-Wall", "-Wextra"]
        if os_name == "linux":
            cmd.append("-s")
        if strict:
            cmd.append("-Werror")
        pre_flags, post_flags = _split_c11_flags(flags)
        cmd.extend(pre_flags)
        cmd.extend(["-o", str(out_tmp), str(src)])
        cmd.extend(post_flags)
        return cmd
    cmd = [
        compiler,
        "--edition=2021",
        "-O",
        "-C",
        "strip=symbols",
        "-C",
        "panic=abort",
        "-C",
        "codegen-units=1",
        "-C",
        "debuginfo=0",
    ]
    if strict:
        cmd.extend(["-D", "warnings"])
    cmd.extend(str(f) for f in flags)
    cmd.extend(["-o", str(out_tmp), str(src)])
    return cmd


def _is_failed_fresh(sentinel: Path, ttl_s: float) -> bool:
    if ttl_s <= 0:
        return False
    try:
        st = sentinel.stat()
    except OSError:
        return False
    return (time.time() - st.st_mtime) < ttl_s


def _write_failure_sentinel(sentinel: Path, reason: str) -> None:
    try:
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        tmp = sentinel.parent / f".{sentinel.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(
            json.dumps({"ts": time.time(), "reason": reason[:2000]}, sort_keys=True),
            encoding="utf-8",
        )
        os.replace(tmp, sentinel)
    except OSError:
        pass


def _get_inproc_lock(key: str) -> threading.Lock:
    with _INPROC_BUILD_LOCKS_GUARD:
        lock = _INPROC_BUILD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _INPROC_BUILD_LOCKS[key] = lock
        return lock


def _ensure_native_detail(
    tool_id: str,
    src: str | os.PathLike[str],
    *,
    lang: str = "c11",
    flags: Sequence[str] = (),
    deps: Sequence[str | os.PathLike[str]] = (),
    smoke_args: Sequence[str] = (),
    link_bin: bool = True,
    strict: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> tuple[str | None, bool, str | None]:
    """Internal worker returning (binary_path, was_cached_hit, error_message)."""
    if is_disabled(tool_id):
        return None, False, "disabled by SISO_NATIVE_DISABLE"

    try:
        safe_id = _validate_tool_id(tool_id)
        norm_lang = _normalize_lang(lang)
    except ValueError as exc:
        return None, False, str(exc)

    src_path = Path(src)
    if not src_path.is_file():
        return None, False, f"source file not found: {src_path}"

    compiler = discover_compiler(norm_lang)
    if not compiler:
        return None, False, f"no {norm_lang} compiler found"

    abi, _ = compiler_abi(norm_lang, compiler)
    if not abi:
        return None, False, f"compiler probe failed: {compiler}"

    os_name = platform_os()
    arch_name = platform_arch()
    try:
        key = compute_cache_key(
            safe_id,
            src_path,
            lang=norm_lang,
            flags=flags,
            deps=deps,
            abi=abi,
            os_name=os_name,
            arch_name=arch_name,
        )
    except OSError as exc:
        return None, False, f"failed reading source/deps: {exc}"

    root = cache_dir()
    target = root / key
    link_path = bin_dir() / safe_id

    # Fast warm-hit path: single access check, ZERO subprocesses.
    if os.access(target, os.X_OK) and target.is_file():
        if link_bin:
            try:
                _atomic_symlink(target, link_path)
            except OSError:
                pass
        return str(target), True, None

    sentinel = root / ".failed" / key
    ttl_s = _fail_ttl_s()
    if not strict and _is_failed_fresh(sentinel, ttl_s):
        return None, False, f"recent build failure cached in {sentinel}"

    locks_dir = root / ".locks"
    tmp_dir = root / ".tmp"
    try:
        locks_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, False, f"cannot create cache directories: {exc}"

    lock_file = locks_dir / f"{key}.lock"
    inproc_lock = _get_inproc_lock(key)
    with inproc_lock:
        try:
            lf = open(lock_file, "a+", encoding="utf-8")
        except OSError as exc:
            return None, False, f"cannot open lock file: {exc}"

        try:
            fcntl.flock(lf.fileno(), fcntl.LOCK_EX)

            # Re-check after acquiring lock (another process/thread may have finished building).
            if os.access(target, os.X_OK) and target.is_file():
                if link_bin:
                    try:
                        _atomic_symlink(target, link_path)
                    except OSError:
                        pass
                return str(target), True, None

            if not strict and _is_failed_fresh(sentinel, ttl_s):
                return None, False, f"recent build failure cached in {sentinel}"

            tmp_out = tmp_dir / f"{key}.{os.getpid()}.{threading.get_ident()}"
            cmd = _build_command(norm_lang, compiler, src_path, tmp_out, flags, strict, os_name, safe_id)
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                )
                if norm_lang == "cargo" and proc.returncode == 0:
                    os.replace(Path(f"{tmp_out}.target") / "release" / safe_id, tmp_out)
            except subprocess.TimeoutExpired:
                _unlink_quiet(tmp_out)
                err = f"compile timed out after {timeout_s}s: {' '.join(cmd)}"
                _write_failure_sentinel(sentinel, err)
                return None, False, err
            except OSError as exc:
                _unlink_quiet(tmp_out)
                err = f"compile exec error: {exc}"
                _write_failure_sentinel(sentinel, err)
                return None, False, err
            finally:
                if norm_lang == "cargo":
                    shutil.rmtree(f"{tmp_out}.target", ignore_errors=True)

            if proc.returncode != 0 or not tmp_out.is_file():
                _unlink_quiet(tmp_out)
                detail = (proc.stderr or proc.stdout or "").strip()
                err = f"compile failed (rc={proc.returncode}): {detail}"
                _write_failure_sentinel(sentinel, err)
                return None, False, err

            try:
                os.chmod(tmp_out, 0o755)
            except OSError as exc:
                _unlink_quiet(tmp_out)
                err = f"chmod failed: {exc}"
                _write_failure_sentinel(sentinel, err)
                return None, False, err

            if smoke_args:
                smoke_cmd = [str(tmp_out), *(str(a) for a in smoke_args)]
                try:
                    smoke = subprocess.run(
                        smoke_cmd,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        timeout=min(timeout_s, 10.0),
                        check=False,
                    )
                except (OSError, subprocess.SubprocessError) as exc:
                    _unlink_quiet(tmp_out)
                    err = f"smoke test failed to run: {exc}"
                    _write_failure_sentinel(sentinel, err)
                    return None, False, err
                if smoke.returncode != 0:
                    _unlink_quiet(tmp_out)
                    detail = (smoke.stderr or smoke.stdout or "").strip()
                    err = f"smoke test failed (rc={smoke.returncode}): {detail}"
                    _write_failure_sentinel(sentinel, err)
                    return None, False, err

            try:
                os.replace(tmp_out, target)
            except OSError as exc:
                _unlink_quiet(tmp_out)
                err = f"atomic promote failed: {exc}"
                _write_failure_sentinel(sentinel, err)
                return None, False, err

            _unlink_quiet(sentinel)
            if link_bin:
                try:
                    _atomic_symlink(target, link_path)
                except OSError:
                    pass
            return str(target), False, None
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            lf.close()


def _unlink_quiet(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def ensure_native(
    tool_id: str,
    src: str | os.PathLike[str],
    *,
    lang: str = "c11",
    flags: Sequence[str] = (),
    deps: Sequence[str | os.PathLike[str]] = (),
    smoke_args: Sequence[str] = (),
    link_bin: bool = True,
    strict: bool = False,
    timeout_s: float = DEFAULT_TIMEOUT_S,
) -> str | None:
    """Ensure a native binary is built, cached, smoke-tested, and symlinked; return path or None."""
    path, _cached, _err = _ensure_native_detail(
        tool_id,
        src,
        lang=lang,
        flags=flags,
        deps=deps,
        smoke_args=smoke_args,
        link_bin=link_bin,
        strict=strict,
        timeout_s=timeout_s,
    )
    return path


def run_native_bytes(
    tool_id: str,
    src: str | os.PathLike[str],
    args: Sequence[str],
    *,
    stdin_bytes: bytes | None = None,
    timeout_s: float = 5.0,
    **ensure_kw: Any,
) -> tuple[int, bytes, bytes] | None:
    """Ensure native binary and run it, returning (returncode, stdout, stderr) or None on fallback."""
    bin_path = ensure_native(tool_id, src, **ensure_kw)
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path, *(str(a) for a in args)],
            input=stdin_bytes,
            stdin=None if stdin_bytes is not None else subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.returncode, proc.stdout, proc.stderr


def run_native_json(
    tool_id: str,
    src: str | os.PathLike[str],
    args: Sequence[str],
    *,
    stdin_bytes: bytes | None = None,
    timeout_s: float = 5.0,
    **ensure_kw: Any,
) -> Any | None:
    """Ensure native binary, run it, and decode stdout JSON; return None on any failure/fallback."""
    res = run_native_bytes(
        tool_id,
        src,
        args,
        stdin_bytes=stdin_bytes,
        timeout_s=timeout_s,
        **ensure_kw,
    )
    if res is None:
        return None
    rc, stdout, _stderr = res
    if rc != 0:
        return None
    try:
        return json.loads(stdout.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def resolve_manifest_path(manifest_path: Path, rel_or_abs: str, manifest_root: str | None = None) -> Path:
    p = Path(rel_or_abs)
    if p.is_absolute():
        return p
    m_dir = manifest_path.resolve().parent
    if manifest_root:
        return (m_dir / manifest_root / p).resolve()
    cand_direct = m_dir / p
    if cand_direct.exists():
        return cand_direct
    cand_parent = m_dir.parent / p
    if cand_parent.exists():
        return cand_parent
    if m_dir.name == "native":
        return cand_parent
    return cand_direct


def load_manifest(manifest_path: str | os.PathLike[str]) -> dict[str, Any]:
    path = Path(manifest_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tools"), list):
        raise ValueError(f"invalid native manifest: {path}")
    return data


def prewarm_manifest(
    manifest_path: str | os.PathLike[str],
    *,
    ids: Iterable[str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Build and cache every tool in manifest_path compatible with the current OS."""
    mpath = Path(manifest_path).resolve()
    data = load_manifest(mpath)
    manifest_root = data.get("root") if isinstance(data.get("root"), str) else None
    wanted = set(ids) if ids is not None else None
    cur_os = platform_os()
    cur_arch = platform_arch()

    built: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    results: dict[str, dict[str, Any]] = {}

    for entry in data["tools"]:
        tid = entry["id"]
        if wanted is not None and tid not in wanted:
            continue
        os_list = entry.get("os")
        if os_list and cur_os not in os_list:
            skipped.append(tid)
            results[tid] = {
                "status": "skipped_os",
                "path": None,
                "ms": 0.0,
                "cached": False,
                "error": None,
            }
            continue
        if is_disabled(tid):
            skipped.append(tid)
            results[tid] = {
                "status": "disabled",
                "path": None,
                "ms": 0.0,
                "cached": False,
                "error": "disabled by env",
            }
            continue

        src_path = resolve_manifest_path(mpath, entry["src"], manifest_root)
        deps_paths = [resolve_manifest_path(mpath, d, manifest_root) for d in entry.get("deps", ())]
        t0 = time.perf_counter()
        bin_path, cached, err = _ensure_native_detail(
            tid,
            src_path,
            lang=entry.get("lang", "c11"),
            flags=tuple(entry.get("flags", ())),
            deps=tuple(deps_paths),
            smoke_args=tuple(entry.get("smoke_args", ())),
            link_bin=bool(entry.get("link_bin", True)),
            strict=strict,
            timeout_s=float(entry.get("timeout_s", DEFAULT_TIMEOUT_S)),
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if bin_path:
            built.append(tid)
            results[tid] = {
                "status": "ok",
                "path": bin_path,
                "ms": elapsed_ms,
                "cached": cached,
                "error": None,
            }
        else:
            failed.append(tid)
            results[tid] = {
                "status": "failed",
                "path": None,
                "ms": elapsed_ms,
                "cached": False,
                "error": err,
            }

    if wanted is not None:
        known = {e["id"] for e in data["tools"]}
        for missing_id in sorted(wanted - known):
            failed.append(missing_id)
            results[missing_id] = {
                "status": "failed",
                "path": None,
                "ms": 0.0,
                "cached": False,
                "error": f"tool_id {missing_id!r} not in manifest",
            }

    return {
        "ok": len(failed) == 0,
        "os": cur_os,
        "arch": cur_arch,
        "manifest": str(mpath),
        "built": built,
        "skipped": skipped,
        "failed": failed,
        "results": results,
    }


def _active_symlink_targets() -> set[str]:
    targets: set[str] = set()
    bdir = bin_dir()
    if not bdir.is_dir():
        return targets
    for entry in bdir.iterdir():
        if entry.is_symlink():
            try:
                targets.add(os.path.realpath(entry))
            except OSError:
                pass
    return targets


def gc_cache(keep: int = 2, tmp_max_age_s: float = 3600.0) -> dict[str, Any]:
    """Prune old cached binaries (keeping newest `keep` per tool + active symlinks), stale tmp & sentinels."""
    keep = max(0, int(keep))
    root = cache_dir()
    now = time.time()
    removed_binaries: list[str] = []
    removed_tmp = 0
    removed_failed = 0
    removed_locks = 0
    freed_bytes = 0
    kept = 0

    if not root.exists():
        return {
            "cache_dir": str(root),
            "kept": 0,
            "removed_binaries": [],
            "removed_tmp": 0,
            "removed_failed": 0,
            "removed_locks": 0,
            "freed_bytes": 0,
        }

    # 1. Clean stale .tmp artifacts.
    tmp_dir = root / ".tmp"
    if tmp_dir.is_dir():
        for entry in tmp_dir.iterdir():
            try:
                st = entry.stat()
                if tmp_max_age_s <= 0 or (now - st.st_mtime) >= tmp_max_age_s:
                    size = st.st_size
                    entry.unlink()
                    removed_tmp += 1
                    freed_bytes += size
            except OSError:
                pass

    # 2. Clean expired .failed sentinels.
    failed_dir = root / ".failed"
    ttl_s = _fail_ttl_s()
    if failed_dir.is_dir():
        for entry in failed_dir.iterdir():
            try:
                st = entry.stat()
                if (now - st.st_mtime) >= ttl_s:
                    size = st.st_size
                    entry.unlink()
                    removed_failed += 1
                    freed_bytes += size
            except OSError:
                pass

    # 3. Group cached binaries by tool_id, preserve active symlinks + newest `keep`.
    active_targets = _active_symlink_targets()
    groups: dict[str, list[tuple[float, Path, int]]] = {}
    for entry in root.iterdir():
        if entry.name.startswith(".") or not entry.is_file():
            continue
        m = _CACHE_BIN_RE.match(entry.name)
        tid = m.group(1) if m else entry.name
        try:
            st = entry.stat()
        except OSError:
            continue
        groups.setdefault(tid, []).append((st.st_mtime, entry, st.st_size))

    remaining_keys: set[str] = set()
    for _tid, items in groups.items():
        items.sort(key=lambda t: (t[0], t[1].name), reverse=True)
        for idx, (_mtime, path, size) in enumerate(items):
            real = os.path.realpath(path)
            if idx < keep or real in active_targets:
                kept += 1
                remaining_keys.add(path.name)
            else:
                try:
                    path.unlink()
                    removed_binaries.append(path.name)
                    freed_bytes += size
                except OSError:
                    kept += 1
                    remaining_keys.add(path.name)

    # 4. Clean stale orphan .locks files.
    locks_dir = root / ".locks"
    if locks_dir.is_dir():
        for entry in locks_dir.iterdir():
            if not entry.name.endswith(".lock"):
                continue
            key_name = entry.name[:-5]
            if key_name in remaining_keys:
                continue
            try:
                st = entry.stat()
                if tmp_max_age_s <= 0 or (now - st.st_mtime) >= tmp_max_age_s:
                    entry.unlink()
                    removed_locks += 1
            except OSError:
                pass

    return {
        "cache_dir": str(root),
        "kept": kept,
        "removed_binaries": removed_binaries,
        "removed_tmp": removed_tmp,
        "removed_failed": removed_failed,
        "removed_locks": removed_locks,
        "freed_bytes": freed_bytes,
    }


def doctor() -> dict[str, Any]:
    """Inspect host OS/arch, C11 & Rust compilers, cache footprint, and installed symlinks."""
    compilers: dict[str, dict[str, Any]] = {}
    for lang in ("c11", "rust"):
        path = discover_compiler(lang)
        abi = None
        version = None
        if path:
            abi, version = compiler_abi(lang, path)
            if abi and not version:
                version = _probe_compiler_version(path)
        compilers[lang] = {
            "path": path,
            "abi": abi,
            "version": version,
            "available": bool(path and abi),
        }

    root = cache_dir()
    cache_files = 0
    cache_bytes = 0
    failed_sentinels: list[str] = []
    if root.is_dir():
        for entry in root.iterdir():
            if entry.is_file() and not entry.name.startswith("."):
                cache_files += 1
                try:
                    cache_bytes += entry.stat().st_size
                except OSError:
                    pass
        failed_dir = root / ".failed"
        if failed_dir.is_dir():
            failed_sentinels = sorted(e.name for e in failed_dir.iterdir() if e.is_file())

    bdir = bin_dir()
    symlinks: dict[str, dict[str, Any]] = {}
    if bdir.is_dir():
        for entry in sorted(bdir.iterdir(), key=lambda p: p.name):
            if entry.name.startswith("."):
                continue
            if entry.is_symlink():
                try:
                    target = os.readlink(entry)
                except OSError:
                    target = ""
                symlinks[entry.name] = {
                    "target": target,
                    "valid": os.access(entry, os.X_OK) and entry.is_file(),
                }

    raw_disabled = os.environ.get("SISO_NATIVE_DISABLE_IDS", "")
    disabled_ids = [s.strip() for s in raw_disabled.split(",") if s.strip()]

    return {
        "ok": compilers["c11"]["available"] or compilers["rust"]["available"],
        "os": platform_os(),
        "arch": platform_arch(),
        "disabled": _truthy(os.environ.get("SISO_NATIVE_DISABLE")),
        "disabled_ids": disabled_ids,
        "compilers": compilers,
        "cache_dir": str(root),
        "cache_exists": root.is_dir(),
        "cache_files": cache_files,
        "cache_bytes": cache_bytes,
        "failed_sentinels": failed_sentinels,
        "bin_dir": str(bdir),
        "symlinks": symlinks,
    }


def scaffold_tool(
    name: str,
    *,
    lang: str = "c11",
    out_dir: str | os.PathLike[str] = ".",
    force: bool = False,
) -> dict[str, Any]:
    """Generate starter C11/Rust native source + smoke test + native.manifest.json snippet."""
    tool_id = _validate_tool_id(name)
    norm_lang = _normalize_lang(lang)
    snake = re.sub(r"[^a-zA-Z0-9]+", "_", tool_id).strip("_").lower()
    if not snake or snake[0].isdigit():
        snake = f"tool_{snake}"

    dest_dir = Path(out_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = "c" if norm_lang == "c11" else "rs"
    src_path = dest_dir / f"{snake}.{ext}"
    test_path = dest_dir / f"test_{snake}.py"

    if not force:
        for p in (src_path, test_path):
            if p.exists():
                raise FileExistsError(f"refusing to overwrite existing file: {p} (pass --force)")

    if norm_lang == "c11":
        src_code = (
            f"/* {tool_id}: native C11 tool built via siso-native. */\n"
            "#if defined(__linux__)\n"
            "#  define _XOPEN_SOURCE 700\n"
            "#  define _DEFAULT_SOURCE\n"
            "#elif defined(__APPLE__)\n"
            "#  define _DARWIN_C_SOURCE\n"
            "#endif\n\n"
            "#include <stdio.h>\n"
            "#include <string.h>\n\n"
            "int main(int argc, char **argv) {\n"
            '    if (argc >= 2 && (strcmp(argv[1], "--version") == 0 || strcmp(argv[1], "-V") == 0)) {\n'
            f'        puts("{tool_id} 1.0");\n'
            "        return 0;\n"
            "    }\n"
            f'    printf("{{\\"tool\\":\\"{tool_id}\\",\\"ok\\":true}}\\n");\n'
            "    return 0;\n"
            "}\n"
        )
    else:
        src_code = (
            f"// {tool_id}: native Rust tool built via siso-native (edition 2021, stdlib only).\n"
            "use std::env;\n\n"
            "fn main() {\n"
            "    let args: Vec<String> = env::args().collect();\n"
            '    if args.get(1).map(String::as_str) == Some("--version") {\n'
            f'        println!("{tool_id} 1.0");\n'
            "        return;\n"
            "    }\n"
            f'    println!("{{{{\\"tool\\":\\"{tool_id}\\",\\"ok\\":true}}}}");\n'
            "}\n"
        )

    test_code = (
        f'"""Smoke test for {tool_id} built via siso-native."""\n'
        "from pathlib import Path\n"
        "import sys\n\n"
        "ROOT = Path(__file__).resolve().parent\n"
        "for parent in (ROOT, *ROOT.parents):\n"
        '    if (parent / "tools" / "siso_native").is_dir():\n'
        '        sys.path.insert(0, str(parent / "tools"))\n'
        "        break\n\n"
        "from siso_native import run_native_json\n\n\n"
        f"def test_{snake}_smoke():\n"
        f'    src = ROOT / "{snake}.{ext}"\n'
        f'    out = run_native_json("{tool_id}", src, [], lang="{norm_lang}", smoke_args=("--version",), strict=True)\n'
        f'    assert out == {{"tool": "{tool_id}", "ok": True}}\n'
    )

    src_path.write_text(src_code, encoding="utf-8")
    test_path.write_text(test_code, encoding="utf-8")

    manifest_entry = {
        "id": tool_id,
        "lang": norm_lang,
        "src": f"native/{snake}.{ext}",
        "os": ["linux", "darwin"],
        "flags": [],
        "deps": [],
        "smoke_args": ["--version"],
    }
    return {
        "id": tool_id,
        "lang": norm_lang,
        "src": str(src_path),
        "test": str(test_path),
        "manifest_snippet": manifest_entry,
    }
