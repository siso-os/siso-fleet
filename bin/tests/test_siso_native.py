#!/usr/bin/env python3
"""Comprehensive tests for the reusable siso-native SDK, CLI, Node ESM SDK, POSIX helper, and siso_proc_probe.c."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "tools"))

import siso_native.siso_native as sn  # noqa: E402
from siso_native import (  # noqa: E402
    discover_compiler,
    doctor,
    ensure_native,
    gc_cache,
    prewarm_manifest,
    resolve_bin,
    run_native_bytes,
    run_native_json,
)

CLI = REPO / "bin" / "siso-native"
EXEC_SH = REPO / "tools" / "siso_native" / "siso-native-exec.sh"
MJS_SDK = REPO / "tools" / "siso_native" / "siso_native.mjs"
MANIFEST = REPO / "native" / "native.manifest.json"
PROC_PROBE_SRC = REPO / "native" / "siso_proc_probe.c"

HELLO_C = """
#include <stdio.h>
#include <string.h>
int main(int argc, char **argv) {
    if (argc >= 2 && strcmp(argv[1], "--version") == 0) {
        puts("hello-c 1.0");
        return 0;
    }
    if (argc >= 2 && strcmp(argv[1], "--echo") == 0) {
        int c;
        while ((c = getchar()) != EOF) putchar(c);
        return 0;
    }
    printf("{\\"lang\\":\\"c11\\",\\"argc\\":%d}\\n", argc);
    return 0;
}
"""

HELLO_RUST = """
use std::env;
fn main() {
    let args: Vec<String> = env::args().collect();
    if args.get(1).map(String::as_str) == Some("--version") {
        println!("hello-rs 1.0");
        return;
    }
    println!("{{\\"lang\\":\\"rust\\",\\"argc\\":{}}}", args.len());
}
"""


def _make_counting_compiler(tmp_path: Path, real_cc: str, log_file: Path, delay_s: float = 0.0) -> Path:
    wrapper = tmp_path / f"cc-wrap-{log_file.stem}.sh"
    sleep_line = f"sleep {delay_s}\n" if delay_s > 0 else ""
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "${1:-}" != "--version" ]; then\n'
        f'  printf "compile %s\\n" "$$" >> "{log_file}"\n'
        f"  {sleep_line}"
        "fi\n"
        f'exec "{real_cc}" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


class TestSisoNative(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="siso-native-test-")
        self.tmp_path = Path(self._td.name)
        cache_home = self.tmp_path / "xdg-cache"
        bin_home = self.tmp_path / "native-bin"
        self.isolated_env = {
            "cache_home": cache_home,
            "cache_root": cache_home / "siso" / "native" / "v1",
            "bin_dir": bin_home,
        }
        self._env_keys = (
            "XDG_CACHE_HOME",
            "SISO_NATIVE_BIN_DIR",
            "SISO_NATIVE_CACHE_DIR",
            "SISO_NATIVE_DISABLE",
            "SISO_NATIVE_DISABLE_IDS",
            "SISO_NATIVE_CC",
            "SISO_NATIVE_RUSTC",
            "SISO_NATIVE_FAIL_TTL_S",
        )
        self._saved_env = {k: os.environ.get(k) for k in self._env_keys}
        for k in self._env_keys:
            os.environ.pop(k, None)
        os.environ["XDG_CACHE_HOME"] = str(cache_home)
        os.environ["SISO_NATIVE_BIN_DIR"] = str(bin_home)
        sn._ABI_MEMO.clear()

    def tearDown(self) -> None:
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        sn._ABI_MEMO.clear()
        self._td.cleanup()

    # ---------- 1. Tier 1 C11 build, warm hit (0 recompile & 0 subprocesses), flags, deps, strict ----------

    def test_c11_build_cache_hit_zero_subproc_and_flags(self) -> None:
        real_cc = discover_compiler("c11")
        self.assertTrue(real_cc, "C11 compiler required")
        log_file = self.tmp_path / "c11_compiles.log"
        cc_wrap = _make_counting_compiler(self.tmp_path, real_cc, log_file)
        os.environ["SISO_NATIVE_CC"] = str(cc_wrap)

        src = self.tmp_path / "hello.c"
        src.write_text(HELLO_C, encoding="utf-8")

        # Cold build.
        b1 = ensure_native("hello-c", src, lang="c11", smoke_args=("--version",))
        self.assertIsNotNone(b1)
        assert b1 is not None
        self.assertTrue(Path(b1).is_file())
        self.assertTrue(os.access(b1, os.X_OK))
        self.assertEqual(stat.S_IMODE(Path(b1).stat().st_mode), 0o755)
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)

        # Symlink created atomically and resolve_bin finds it.
        sym = self.isolated_env["bin_dir"] / "hello-c"
        self.assertTrue(sym.is_symlink())
        self.assertEqual(os.readlink(sym), b1)
        self.assertEqual(resolve_bin("hello-c"), str(sym))

        # Warm hit: ZERO recompile AND ZERO subprocess calls (even with in-memory ABI memo cleared!).
        sn._ABI_MEMO.clear()
        with patch.object(sn.subprocess, "run", side_effect=AssertionError("warm hit must not spawn subprocesses")):
            b2 = ensure_native("hello-c", src, lang="c11", smoke_args=("--version",))
        self.assertEqual(b2, b1)
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)

        # run_native_json & run_native_bytes with stdin.
        out = run_native_json("hello-c", src, ["a", "b"], lang="c11", smoke_args=("--version",))
        self.assertEqual(out, {"lang": "c11", "argc": 3})

        res = run_native_bytes("hello-c", src, ["--echo"], stdin_bytes=b"ping-pong", lang="c11")
        self.assertEqual(res, (0, b"ping-pong", b""))

        # Changing a dep invalidates cache key and recompiles.
        hdr = self.tmp_path / "dep.h"
        hdr.write_text("#define V 1\n", encoding="utf-8")
        b_dep1 = ensure_native("hello-c", src, lang="c11", deps=(hdr,))
        hdr.write_text("#define V 2\n", encoding="utf-8")
        b_dep2 = ensure_native("hello-c", src, lang="c11", deps=(hdr,))
        self.assertTrue(b_dep1 and b_dep2 and b_dep1 != b_dep2)
        self.assertEqual(os.readlink(sym), b_dep2)

    def test_c11_linker_flags_and_strict_mode(self) -> None:
        src = self.tmp_path / "math_warn.c"
        src.write_text(
            "#include <math.h>\n"
            "#include <stdio.h>\n"
            "int main(void) {\n"
            "    int unused_var = 42;\n"
            "    volatile double x = 9.0;\n"
            '    printf("{\\"sqrt\\":%.1f}\\n", sqrt(x));\n'
            "    return 0;\n"
            "}\n",
            encoding="utf-8",
        )
        # Strict mode rejects warning.
        self.assertIsNone(ensure_native("math-warn", src, lang="c11", flags=("-lm",), strict=True))
        # Non-strict runtime mode succeeds even with compiler upgrade warnings.
        os.environ["SISO_NATIVE_FAIL_TTL_S"] = "0"
        res = run_native_json("math-warn", src, [], lang="c11", flags=("-lm",), strict=False)
        self.assertEqual(res, {"sqrt": 3.0})

    # ---------- 2. Tier 2 Rust build + warm hit ----------

    def test_rust_build_and_cache_hit(self) -> None:
        real_rustc = discover_compiler("rust")
        if not real_rustc:
            self.skipTest("rustc not installed")
        log_file = self.tmp_path / "rust_compiles.log"
        rustc_wrap = _make_counting_compiler(self.tmp_path, real_rustc, log_file)
        os.environ["SISO_NATIVE_RUSTC"] = str(rustc_wrap)

        src = self.tmp_path / "hello.rs"
        src.write_text(HELLO_RUST, encoding="utf-8")

        b1 = ensure_native("hello-rs", src, lang="rust", smoke_args=("--version",), strict=True)
        self.assertIsNotNone(b1)
        assert b1 is not None
        self.assertTrue(Path(b1).is_file())
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)
        self.assertFalse((self.tmp_path / "target").exists(), "must not create Cargo target/ bloat")

        sn._ABI_MEMO.clear()
        with patch.object(sn.subprocess, "run", side_effect=AssertionError("warm hit must not spawn subprocesses")):
            b2 = ensure_native("hello-rs", src, lang="rust", smoke_args=("--version",))
        self.assertEqual(b2, b1)
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)

        out = run_native_json("hello-rs", src, ["x"], lang="rust")
        self.assertEqual(out, {"lang": "rust", "argc": 2})

    # ---------- 3. flock concurrency ----------

    def test_cargo_project_builds_once_and_again_when_its_source_changes(self) -> None:
        # A stand-in for cargo: a real build here failed on a busy worker (its linker was stopped). `rust.yml` does real ones.
        cargo = self.tmp_path / "cargo"
        cargo.write_text("""#!/bin/sh
[ "$1" = --version ] && { echo "cargo 1.97.1 (stand-in)"; exit; }
while [ $# -gt 0 ]; do
  case $1 in --manifest-path) src=${2%/*}/src/main.rs ;; --target-dir) out=$2/release ;; --bin) bin=$2 ;; esac
  shift
done
word=$(sed -n 's/.*println!("\\(.*\\)").*/\\1/p' "$src")
[ -n "$word" ] || { echo "error: no such thing" >&2; exit 101; }
mkdir -p "$out" && printf '#!/bin/sh\\necho %s\\n' "$word" > "$out/$bin" && chmod +x "$out/$bin"
""")
        cargo.chmod(0o755)
        self.enterContext(patch.dict(os.environ, SISO_NATIVE_CARGO=str(cargo)))
        root = self.tmp_path / "demo"
        (root / "src").mkdir(parents=True)
        (root / "Cargo.toml").write_text('[package]\nname = "demo-cargo"\nversion = "0.1.0"\nedition = "2021"\n')
        (root / "Cargo.lock").write_text('version = 4\n\n[[package]]\nname = "demo-cargo"\nversion = "0.1.0"\n')
        (root / "src/main.rs").write_text('fn main() { println!("one"); }\n')

        def build():
            path, cached, err = sn._ensure_native_detail("demo-cargo", root / "Cargo.toml", lang="cargo", timeout_s=120)
            self.assertIsNone(err)
            return subprocess.run([path], capture_output=True, text=True).stdout, cached

        self.assertEqual(build(), ("one\n", False))
        (root / "README.md").write_text("notes change nothing")
        self.assertEqual(build(), ("one\n", True))
        (root / "src/main.rs").write_text('fn main() { println!("two"); }\n')
        self.assertEqual(build(), ("two\n", False))
        self.assertEqual(list((sn.cache_dir() / ".tmp").iterdir()), [])
        (root / "src/main.rs").write_text("fn main() { nonsense }\n")
        path, _cached, err = sn._ensure_native_detail("demo-cargo", root / "Cargo.toml", lang="cargo", timeout_s=120)
        self.assertIsNone(path)
        self.assertIn("compile failed", err)

    def test_flock_concurrency_compiles_exactly_once(self) -> None:
        real_cc = discover_compiler("c11")
        self.assertTrue(real_cc)
        assert real_cc
        log_file = self.tmp_path / "conc_compiles.log"
        cc_wrap = _make_counting_compiler(self.tmp_path, real_cc, log_file, delay_s=0.25)
        os.environ["SISO_NATIVE_CC"] = str(cc_wrap)

        src = self.tmp_path / "conc.c"
        src.write_text(HELLO_C, encoding="utf-8")

        # Pre-warm ABI cache so workers race on the compile lock itself.
        sn.compiler_abi("c11", str(cc_wrap))

        worker_code = (
            f"import sys; sys.path.insert(0, {str(REPO / 'tools')!r}); "
            f"from siso_native import ensure_native; "
            f"p = ensure_native('conc-tool', {str(src)!r}, lang='c11', smoke_args=('--version',)); "
            f"print(p or 'NONE')"
        )
        env = dict(os.environ)
        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for _ in range(6)
        ]
        outputs = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
            outputs.append(out.strip())

        self.assertEqual(len(set(outputs)), 1)
        self.assertNotEqual(outputs[0], "NONE")
        self.assertTrue(Path(outputs[0]).is_file())
        compile_lines = log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(compile_lines), 1, f"expected 1 compile under flock, saw {len(compile_lines)}: {compile_lines}")

    # ---------- 4. Failure sentinel & smoke test rejection ----------

    def test_failure_sentinel_and_smoke_rejection(self) -> None:
        real_cc = discover_compiler("c11")
        self.assertTrue(real_cc)
        assert real_cc
        log_file = self.tmp_path / "fail_compiles.log"
        cc_wrap = _make_counting_compiler(self.tmp_path, real_cc, log_file)
        os.environ["SISO_NATIVE_CC"] = str(cc_wrap)

        bad_src = self.tmp_path / "broken.c"
        bad_src.write_text("int main(void) { this is invalid syntax }\n", encoding="utf-8")

        self.assertIsNone(ensure_native("broken-tool", bad_src, lang="c11"))
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)

        # Immediate retry hits .failed/<key> sentinel (TTL 300s) and does NOT invoke compiler.
        self.assertIsNone(ensure_native("broken-tool", bad_src, lang="c11"))
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 1)

        failed_files = list((self.isolated_env["cache_root"] / ".failed").iterdir())
        self.assertEqual(len(failed_files), 1)

        # strict=True bypasses failure sentinel to re-check in CI.
        self.assertIsNone(ensure_native("broken-tool", bad_src, lang="c11", strict=True))
        self.assertEqual(len(log_file.read_text(encoding="utf-8").splitlines()), 2)

        # Smoke test failure must NOT promote binary into cache.
        bad_smoke = self.tmp_path / "bad_smoke.c"
        bad_smoke.write_text("int main(void) { return 7; }\n", encoding="utf-8")
        self.assertIsNone(ensure_native("bad-smoke", bad_smoke, lang="c11", smoke_args=("--version",)))
        self.assertIsNone(resolve_bin("bad-smoke"))
        cached_bins = [
            p for p in self.isolated_env["cache_root"].iterdir() if p.is_file() and not p.name.startswith(".")
        ]
        self.assertEqual(cached_bins, [])

    # ---------- 5. Kill switches ----------

    def test_kill_switches(self) -> None:
        src = self.tmp_path / "ks.c"
        src.write_text(HELLO_C, encoding="utf-8")
        built = ensure_native("ks-a", src, lang="c11")
        self.assertIsNotNone(built)

        os.environ["SISO_NATIVE_DISABLE"] = "1"
        self.assertIsNone(ensure_native("ks-a", src, lang="c11"))
        self.assertIsNone(resolve_bin("ks-a"))
        self.assertIsNone(run_native_bytes("ks-a", src, [], lang="c11"))
        self.assertIsNone(run_native_json("ks-a", src, [], lang="c11"))

        os.environ.pop("SISO_NATIVE_DISABLE", None)
        os.environ["SISO_NATIVE_DISABLE_IDS"] = "other-tool, ks-a , third"
        self.assertIsNone(ensure_native("ks-a", src, lang="c11"))
        self.assertIsNone(resolve_bin("ks-a"))
        self.assertIsNotNone(ensure_native("ks-b", src, lang="c11"))

    # ---------- 6. GC ----------

    def test_gc_prunes_old_binaries_and_stale_tmp_while_protecting_symlink(self) -> None:
        paths = []
        for i in range(4):
            src = self.tmp_path / f"v{i}.c"
            src.write_text(f'#include <stdio.h>\nint main(void) {{ puts("v{i}"); return 0; }}\n', encoding="utf-8")
            p = ensure_native("gc-tool", src, lang="c11")
            self.assertIsNotNone(p)
            assert p is not None
            t = time.time() - (400 - i * 100)
            os.utime(p, (t, t))
            paths.append(Path(p))

        # Point active symlink to v0 (oldest!) to prove GC never deletes active symlink target.
        sym = self.isolated_env["bin_dir"] / "gc-tool"
        os.unlink(sym)
        os.symlink(str(paths[0]), sym)

        tmp_dir = self.isolated_env["cache_root"] / ".tmp"
        failed_dir = self.isolated_env["cache_root"] / ".failed"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        failed_dir.mkdir(parents=True, exist_ok=True)
        old_tmp = tmp_dir / "stale.tmp"
        fresh_tmp = tmp_dir / "fresh.tmp"
        old_fail = failed_dir / "expired-key"
        old_tmp.write_text("x", encoding="utf-8")
        fresh_tmp.write_text("y", encoding="utf-8")
        old_fail.write_text("z", encoding="utf-8")
        old_ts = time.time() - 7200
        os.utime(old_tmp, (old_ts, old_ts))
        os.utime(old_fail, (old_ts, old_ts))

        rep = gc_cache(keep=2, tmp_max_age_s=3600)
        self.assertEqual(rep["removed_tmp"], 1)
        self.assertEqual(rep["removed_failed"], 1)
        self.assertFalse(old_tmp.exists())
        self.assertTrue(fresh_tmp.exists())
        self.assertFalse(old_fail.exists())

        # v3 & v2 kept (newest 2), v0 kept (active symlink!), v1 removed!
        self.assertTrue(paths[0].exists())
        self.assertFalse(paths[1].exists())
        self.assertTrue(paths[2].exists())
        self.assertTrue(paths[3].exists())
        self.assertEqual(rep["removed_binaries"], [paths[1].name])

        proc = subprocess.run([str(CLI), "gc", "--keep", "2", "--json"], capture_output=True, text=True, check=True)
        cli_rep = json.loads(proc.stdout)
        self.assertEqual(cli_rep["kept"], 3)

    # ---------- 7. Doctor ----------

    def test_doctor_api_and_cli(self) -> None:
        src = self.tmp_path / "doc.c"
        src.write_text(HELLO_C, encoding="utf-8")
        built = ensure_native("doc-tool", src, lang="c11")
        self.assertTrue(built)

        info = doctor()
        self.assertTrue(info["ok"])
        self.assertIn(info["os"], ("linux", "darwin"))
        self.assertIn(info["arch"], ("arm64", "x86_64"))
        self.assertTrue(info["compilers"]["c11"]["available"])
        self.assertEqual(info["cache_files"], 1)
        self.assertGreater(info["cache_bytes"], 0)
        self.assertTrue(info["symlinks"]["doc-tool"]["valid"])
        self.assertEqual(info["symlinks"]["doc-tool"]["target"], built)

        proc = subprocess.run([str(CLI), "doctor", "--json"], capture_output=True, text=True, check=True)
        parsed = json.loads(proc.stdout)
        self.assertTrue(parsed["symlinks"]["doc-tool"]["valid"])

    # ---------- 8. Scaffold ----------

    def test_scaffold_c11_and_rust_compile_strict(self) -> None:
        out_dir = self.tmp_path / "scaffolded"

        p_c = subprocess.run(
            [str(CLI), "scaffold", "demo-c-tool", "--lang", "c11", "--dir", str(out_dir), "--json"],
            capture_output=True,
            text=True,
            check=True,
        )
        info_c = json.loads(p_c.stdout)
        self.assertTrue(Path(info_c["src"]).is_file())
        self.assertTrue(Path(info_c["test"]).is_file())
        self.assertEqual(info_c["manifest_snippet"]["id"], "demo-c-tool")
        self.assertEqual(
            run_native_json("demo-c-tool", info_c["src"], [], lang="c11", smoke_args=("--version",), strict=True),
            {"tool": "demo-c-tool", "ok": True},
        )

        p_dup = subprocess.run(
            [str(CLI), "scaffold", "demo-c-tool", "--lang", "c11", "--dir", str(out_dir)],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(p_dup.returncode, 0)

        if discover_compiler("rust"):
            p_rs = subprocess.run(
                [str(CLI), "scaffold", "demo-rs-tool", "--lang", "rust", "--dir", str(out_dir), "--json"],
                capture_output=True,
                text=True,
                check=True,
            )
            info_rs = json.loads(p_rs.stdout)
            self.assertTrue(Path(info_rs["src"]).is_file())
            self.assertEqual(
                run_native_json(
                    "demo-rs-tool", info_rs["src"], [], lang="rust", smoke_args=("--version",), strict=True
                ),
                {"tool": "demo-rs-tool", "ok": True},
            )

    # ---------- 9. CLI ensure, run, prewarm (OS filtering + real manifest) ----------

    def test_cli_ensure_keeps_to_the_time_the_manifest_gives(self) -> None:
        (self.tmp_path / "p_c.c").write_text(HELLO_C, encoding="utf-8")
        mpath = self.tmp_path / "manifest.json"
        ask = [str(CLI), "ensure", "--id", "pw-t", "--manifest", str(mpath)]
        for limit, code in ((0.001, False), (60, True)):  # 30 s used to win over whatever stood here
            tool = {"id": "pw-t", "lang": "c11", "src": "p_c.c", "os": [sn.platform_os()], "smoke_args": ["--version"], "timeout_s": limit}
            mpath.write_text(json.dumps({"schema_version": 1, "tools": [tool]}), encoding="utf-8")
            for failed in self.tmp_path.rglob(".failed"):
                shutil.rmtree(failed)
            with self.subTest(limit):
                self.assertEqual(subprocess.run(ask, capture_output=True, text=True).returncode == 0, code)

    def test_cli_ensure_run_and_prewarm(self) -> None:
        c_src = self.tmp_path / "p_c.c"
        c_src.write_text(HELLO_C, encoding="utf-8")
        rs_src = self.tmp_path / "p_rs.rs"
        rs_src.write_text(HELLO_RUST, encoding="utf-8")

        tools = [
            {"id": "pw-c", "lang": "c11", "src": "p_c.c", "os": [sn.platform_os()], "smoke_args": ["--version"]},
            {"id": "pw-skip", "lang": "c11", "src": "missing.c", "os": ["plan9"], "smoke_args": ["--version"]},
        ]
        if discover_compiler("rust"):
            tools.append(
                {"id": "pw-rs", "lang": "rust", "src": "p_rs.rs", "os": [sn.platform_os()], "smoke_args": ["--version"]}
            )

        mpath = self.tmp_path / "manifest.json"
        mpath.write_text(json.dumps({"schema_version": 1, "tools": tools}), encoding="utf-8")

        proc = subprocess.run(
            [str(CLI), "prewarm", "--manifest", str(mpath), "--strict", "--json"],
            capture_output=True,
            text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout[-6000:] + proc.stderr[-2000:])   # says why: this failed on 25 Dec and hid it
        rep = json.loads(proc.stdout)
        self.assertTrue(rep["ok"])
        self.assertIn("pw-c", rep["built"])
        self.assertIn("pw-skip", rep["skipped"])
        self.assertEqual(rep["results"]["pw-skip"]["status"], "skipped_os")

        ens = subprocess.run(
            [str(CLI), "ensure", "--id", "pw-c", "--manifest", str(mpath)],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertTrue(Path(ens.stdout.strip()).is_file())

        run_p = subprocess.run(
            [str(CLI), "run", "--id", "pw-c", "--lang", "c11", str(c_src), "--", "--version"],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(run_p.stdout.strip(), "hello-c 1.0")

        real_pw = prewarm_manifest(MANIFEST, ids=["siso-proc-probe"], strict=True)
        self.assertTrue(real_pw["ok"])
        self.assertEqual(real_pw["built"], ["siso-proc-probe"])

    # ---------- 10. Node ESM (siso_native.mjs) parity & POSIX siso-native-exec.sh ----------

    def test_mjs_sdk_parity_with_python(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node not installed")

        real_cc = discover_compiler("c11")
        self.assertTrue(real_cc)
        c_src = self.tmp_path / "parity.c"
        c_src.write_text(HELLO_C, encoding="utf-8")
        dep = self.tmp_path / "extra.h"
        dep.write_text("/* dep */\n", encoding="utf-8")

        py_path = ensure_native("parity-c", c_src, lang="c11", flags=("-O2",), deps=(dep,), smoke_args=("--version",))
        self.assertIsNotNone(py_path)

        mjs_url = MJS_SDK.as_uri()
        check_js = f"""
import {{ ensureNative, resolveBin, runNativeJson }} from {json.dumps(mjs_url)};
const resolved = resolveBin("parity-c");
const ensured = ensureNative({{
  id: "parity-c",
  src: {json.dumps(str(c_src))},
  lang: "c11",
  flags: ["-O2"],
  deps: [{json.dumps(str(dep))}],
  smokeArgs: ["--version"],
}});
const out = runNativeJson({{
  id: "parity-c",
  src: {json.dumps(str(c_src))},
  lang: "c11",
  flags: ["-O2"],
  deps: [{json.dumps(str(dep))}],
  args: ["a", "b"],
}});
console.log(JSON.stringify({{ resolved, ensured, out }}));
"""
        env_same = dict(os.environ)
        proc = subprocess.run(
            [node, "--input-type=module", "-e", check_js],
            capture_output=True,
            text=True,
            env=env_same,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["ensured"], py_path, f"Python/Node cache path mismatch: py={py_path} vs node={data['ensured']}")
        self.assertEqual(data["resolved"], str(self.isolated_env["bin_dir"] / "parity-c"))
        self.assertEqual(data["out"], {"lang": "c11", "argc": 3})

        c_src2 = self.tmp_path / "node_first.c"
        c_src2.write_text(HELLO_C, encoding="utf-8")
        build_js = f"""
import {{ ensureNative }} from {json.dumps(mjs_url)};
const p = ensureNative({{ id: "node-first", src: {json.dumps(str(c_src2))}, lang: "c11", smokeArgs: ["--version"] }});
console.log(p || "");
"""
        proc2 = subprocess.run(
            [node, "--input-type=module", "-e", build_js],
            capture_output=True,
            text=True,
            env=env_same,
            check=True,
        )
        node_path = proc2.stdout.strip()
        self.assertTrue(node_path and Path(node_path).is_file())

        sn._ABI_MEMO.clear()
        with patch.object(sn.subprocess, "run", side_effect=AssertionError("Python must hit warm cache built by Node")):
            py_hit = ensure_native("node-first", c_src2, lang="c11", smoke_args=("--version",))
        self.assertEqual(py_hit, node_path)

        ks_js = f"""
import {{ ensureNative, resolveBin }} from {json.dumps(mjs_url)};
console.log(JSON.stringify({{
  ens: ensureNative({{ id: "node-first", src: {json.dumps(str(c_src2))}, lang: "c11" }}),
  res: resolveBin("node-first"),
}}));
"""
        proc3 = subprocess.run(
            [node, "--input-type=module", "-e", ks_js],
            capture_output=True,
            text=True,
            env=dict(env_same, SISO_NATIVE_DISABLE="1"),
            check=True,
        )
        self.assertEqual(json.loads(proc3.stdout), {"ens": None, "res": None})

    def test_posix_exec_helper(self) -> None:
        proc_cold = subprocess.run([str(EXEC_SH), "siso-proc-probe", "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(proc_cold.stdout.strip(), "siso-proc-probe 1.0")
        self.assertTrue((self.isolated_env["bin_dir"] / "siso-proc-probe").is_symlink())

        proc_warm = subprocess.run(
            ["/bin/sh", str(EXEC_SH), "siso-proc-probe", "--version"],
            capture_output=True,
            text=True,
            env={
                "PATH": "/usr/bin:/bin",
                "HOME": os.environ["HOME"],
                "XDG_CACHE_HOME": str(self.isolated_env["cache_home"]),
                "SISO_NATIVE_BIN_DIR": str(self.isolated_env["bin_dir"]),
            },
            check=True,
        )
        self.assertEqual(proc_warm.stdout.strip(), "siso-proc-probe 1.0")

        proc_dis = subprocess.run(
            [str(EXEC_SH), "siso-proc-probe", "--version"],
            capture_output=True,
            text=True,
            env=dict(os.environ, SISO_NATIVE_DISABLE="1"),
        )
        self.assertEqual(proc_dis.returncode, 126)

        proc_dis_id = subprocess.run(
            [str(EXEC_SH), "siso-proc-probe", "--version"],
            capture_output=True,
            text=True,
            env=dict(os.environ, SISO_NATIVE_DISABLE_IDS="foo, siso-proc-probe"),
        )
        self.assertEqual(proc_dis_id.returncode, 126)

    # ---------- 11. siso_proc_probe.c live subcommands ----------

    def test_siso_proc_probe_live_subcommands(self) -> None:
        probe_bin = ensure_native(
            "siso-proc-probe",
            PROC_PROBE_SRC,
            lang="c11",
            smoke_args=("--version",),
            strict=True,
        )
        self.assertIsNotNone(probe_bin)
        assert probe_bin is not None

        ver = subprocess.run([probe_bin, "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(ver.stdout.strip(), "siso-proc-probe 1.0")

        tm_proc = subprocess.run([probe_bin, "top-mem", "--limit", "5"], capture_output=True, text=True, check=True)
        tm = json.loads(tm_proc.stdout)
        self.assertGreaterEqual(tm["count"], 1)
        self.assertLessEqual(tm["count"], 5)
        self.assertGreaterEqual(tm["total_procs"], tm["count"])
        rss_vals = [p["rss_bytes"] for p in tm["processes"]]
        self.assertEqual(rss_vals, sorted(rss_vals, reverse=True))
        for entry in tm["processes"]:
            self.assertGreater(entry["pid"], 0)
            self.assertGreaterEqual(entry["rss_bytes"], 0)
            self.assertTrue(isinstance(entry["comm"], str) and len(entry["comm"]) > 0)

        missing = self.tmp_path / "does-not-exist.lock"
        ob_miss = json.loads(subprocess.run([probe_bin, "open-by", str(missing)], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(ob_miss, {"open": False, "pids": []})
        lh_miss = json.loads(subprocess.run([probe_bin, "lock-holder", str(missing)], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(lh_miss, {"held": False, "pids": []})

        lockfile = self.tmp_path / "held.lock"
        lockfile.write_text("lock\n", encoding="utf-8")
        with subprocess.Popen(
            [
                sys.executable,
                "-c",
                (
                    "import fcntl, sys; "
                    f"f = open({str(lockfile)!r}, 'r+'); "
                    "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                    "print('READY', flush=True); "
                    "sys.stdin.read()"
                ),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as holder:
            try:
                assert holder.stdout is not None
                self.assertEqual(holder.stdout.readline().strip(), "READY")
                ob = json.loads(subprocess.run([probe_bin, "open-by", str(lockfile)], capture_output=True, text=True, check=True).stdout)
                self.assertTrue(ob["open"])
                self.assertIn(holder.pid, ob["pids"])

                lh = json.loads(subprocess.run([probe_bin, "lock-holder", str(lockfile)], capture_output=True, text=True, check=True).stdout)
                self.assertTrue(lh["held"])
                self.assertIn(holder.pid, lh["pids"])
            finally:
                if holder.stdin is not None:
                    holder.stdin.close()
                holder.wait(timeout=5)

        ob_after = json.loads(subprocess.run([probe_bin, "open-by", str(lockfile)], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(ob_after, {"open": False, "pids": []})

        repo_dir = self.tmp_path / "tiny-repo"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)

        gb_idle = json.loads(subprocess.run([probe_bin, "git-busy", str(repo_dir)], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(gb_idle, {"busy": False, "pids": []})

        with subprocess.Popen(
            ["git", "hash-object", "--stdin"],
            cwd=str(repo_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as g1:
            try:
                deadline = time.monotonic() + 2.0
                gb1 = {"busy": False, "pids": []}
                while time.monotonic() < deadline:
                    gb1 = json.loads(subprocess.run([probe_bin, "git-busy", str(repo_dir)], capture_output=True, text=True, check=True).stdout)
                    if gb1["busy"] and g1.pid in gb1["pids"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(gb1["busy"] and g1.pid in gb1["pids"])
            finally:
                if g1.stdin is not None:
                    g1.stdin.close()
                g1.wait(timeout=5)

        with subprocess.Popen(
            ["git", "-C", str(repo_dir), "hash-object", "--stdin"],
            cwd=tempfile.gettempdir(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as g2:
            try:
                deadline = time.monotonic() + 2.0
                gb2 = {"busy": False, "pids": []}
                while time.monotonic() < deadline:
                    gb2 = json.loads(subprocess.run([probe_bin, "git-busy", str(repo_dir)], capture_output=True, text=True, check=True).stdout)
                    if gb2["busy"] and g2.pid in gb2["pids"]:
                        break
                    time.sleep(0.02)
                self.assertTrue(gb2["busy"] and g2.pid in gb2["pids"])
            finally:
                if g2.stdin is not None:
                    g2.stdin.close()
                g2.wait(timeout=5)

        gb_done = json.loads(subprocess.run([probe_bin, "git-busy", str(repo_dir)], capture_output=True, text=True, check=True).stdout)
        self.assertEqual(gb_done, {"busy": False, "pids": []})


if __name__ == "__main__":
    unittest.main()
