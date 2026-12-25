// siso_native.mjs: Zero-dependency Node 20+ / Bun ESM SDK sharing exact cache & symlink layout with siso_native.py.

import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";

const CACHE_VERSION = "v1";
const KEY_PREFIX = Buffer.from("siso-native/v1\0", "utf8");
const TOOL_ID_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const DEFAULT_FAIL_TTL_S = 300;
const DEFAULT_TIMEOUT_MS = 30000;

const abiMemo = new Map();

function isTruthy(val) {
  if (!val) return false;
  return ["1", "true", "yes", "on"].includes(String(val).trim().toLowerCase());
}

function failTtlMs() {
  const raw = process.env.SISO_NATIVE_FAIL_TTL_S;
  if (raw) {
    const parsed = Number(raw);
    if (Number.isFinite(parsed) && parsed >= 0) return parsed * 1000;
  }
  return DEFAULT_FAIL_TTL_S * 1000;
}

function expandHome(p) {
  if (!p) return p;
  if (p === "~") return os.homedir();
  if (p.startsWith("~/")) return path.join(os.homedir(), p.slice(2));
  return p;
}

function normalizeLang(lang) {
  const norm = String(lang || "c11").trim().toLowerCase();
  if (norm === "c11" || norm === "c") return "c11";
  if (norm === "rust" || norm === "rs") return "rust";
  throw new Error(`unsupported native lang: ${lang}`);
}

function validateToolId(id) {
  if (typeof id !== "string" || !TOOL_ID_RE.test(id)) {
    throw new Error(`invalid tool_id: ${String(id)}`);
  }
  return id;
}

export function platformOs() {
  const p = process.platform.toLowerCase();
  if (p.startsWith("linux")) return "linux";
  if (p === "darwin") return "darwin";
  return p;
}

export function platformArch() {
  const a = process.arch.toLowerCase();
  if (a === "arm64" || a === "aarch64") return "arm64";
  if (a === "x64" || a === "x86_64" || a === "amd64") return "x86_64";
  return a.replace(/[^a-z0-9_]/g, "") || "unknown";
}

export function cacheDir() {
  if (process.env.SISO_NATIVE_CACHE_DIR) {
    return expandHome(process.env.SISO_NATIVE_CACHE_DIR);
  }
  const base = process.env.XDG_CACHE_HOME
    ? expandHome(process.env.XDG_CACHE_HOME)
    : path.join(os.homedir(), ".cache");
  return path.join(base, "siso", "native", CACHE_VERSION);
}

export function binDir() {
  if (process.env.SISO_NATIVE_BIN_DIR) {
    return expandHome(process.env.SISO_NATIVE_BIN_DIR);
  }
  return path.join(os.homedir(), ".siso", "native", "bin");
}

export function isDisabled(id = null) {
  if (isTruthy(process.env.SISO_NATIVE_DISABLE)) return true;
  if (id !== null && id !== undefined) {
    const raw = process.env.SISO_NATIVE_DISABLE_IDS || "";
    if (raw) {
      const set = new Set(
        raw
          .split(",")
          .map((s) => s.trim())
          .filter(Boolean)
      );
      if (set.has(id)) return true;
    }
  }
  return false;
}

function isExecutableFile(p) {
  try {
    fs.accessSync(p, fs.constants.X_OK);
    return fs.statSync(p).isFile();
  } catch {
    return false;
  }
}

export function resolveBin(id) {
  if (isDisabled(id)) return null;
  try {
    validateToolId(id);
  } catch {
    return null;
  }
  const candidate = path.join(binDir(), id);
  try {
    fs.accessSync(candidate, fs.constants.X_OK);
    if (fs.statSync(candidate).isFile()) return candidate;
  } catch {
    return null;
  }
  return null;
}

function whichExecutable(name) {
  if (!name) return null;
  const expanded = expandHome(String(name).trim());
  if (!expanded) return null;
  if (expanded.includes(path.sep)) {
    return isExecutableFile(expanded) ? expanded : null;
  }
  const pathEnv = process.env.PATH || "";
  for (const dir of pathEnv.split(path.delimiter)) {
    if (!dir) continue;
    const cand = path.join(dir, expanded);
    if (isExecutableFile(cand)) return cand;
  }
  return null;
}

export function discoverCompiler(lang = "c11") {
  const norm = normalizeLang(lang);
  if (norm === "c11") {
    if (process.env.SISO_NATIVE_CC && process.env.SISO_NATIVE_CC.trim() !== "") {
      return whichExecutable(process.env.SISO_NATIVE_CC);
    }
    for (const cand of ["/usr/bin/cc", "cc", "gcc", "clang"]) {
      const found = whichExecutable(cand);
      if (found) return found;
    }
    return null;
  }
  if (process.env.SISO_NATIVE_RUSTC && process.env.SISO_NATIVE_RUSTC.trim() !== "") {
    return whichExecutable(process.env.SISO_NATIVE_RUSTC);
  }
  const homeCargo = path.join(os.homedir(), ".cargo", "bin", "rustc");
  for (const cand of ["rustc", homeCargo, "/usr/bin/rustc", "/opt/homebrew/bin/rustc", "/usr/local/bin/rustc"]) {
    const found = whichExecutable(cand);
    if (found) return found;
  }
  return null;
}

function parseAbiFromVersionLine(lang, firstLine) {
  const line = String(firstLine || "").trim();
  const lower = line.toLowerCase();
  if (lang === "rust") {
    const m = line.match(/rustc\s+([0-9]+(?:\.[0-9]+)*)/);
    if (m) return `rustc${m[1]}`;
    const digest = crypto.createHash("sha256").update(line, "utf8").digest("hex").slice(0, 8);
    return `rustc-${digest}`;
  }
  if (lower.includes("apple clang")) {
    const m = lower.match(/version\s+([0-9]+(?:\.[0-9]+)*)/);
    if (m) return `appleclang${m[1]}`;
  }
  if (lower.includes("clang")) {
    const m = lower.match(/version\s+([0-9]+(?:\.[0-9]+)*)/);
    if (m) return `clang${m[1]}`;
  }
  let m = lower.match(/\(gcc\)\s+([0-9]+(?:\.[0-9]+)*)/);
  if (m) return `gcc${m[1]}`;
  if (lower.includes("gcc")) {
    m = lower.match(/([0-9]+\.[0-9]+(?:\.[0-9]+)*)/);
    if (m) return `gcc${m[1]}`;
  }
  const digest = crypto.createHash("sha256").update(line, "utf8").digest("hex").slice(0, 8);
  return `cc-${digest}`;
}

function compilerAbi(lang, compilerPath) {
  const norm = normalizeLang(lang);
  let real;
  let st;
  try {
    real = fs.realpathSync(compilerPath);
    st = fs.statSync(real, { bigint: true });
  } catch {
    return null;
  }
  const mtimeNs = st.mtimeNs.toString();
  const sizeNum = Number(st.size);
  const envHint = norm === "rust" ? process.env.RUSTUP_TOOLCHAIN || "" : "";
  const memoKey = `${norm}\0${real}\0${mtimeNs}\0${sizeNum}\0${envHint}`;
  if (abiMemo.has(memoKey)) return abiMemo.get(memoKey);

  const abiDir = path.join(cacheDir(), ".abi");
  const abiHash = crypto
    .createHash("sha256")
    .update(`${norm}\0${compilerPath}\0${real}\0${envHint}`, "utf8")
    .digest("hex")
    .slice(0, 16);
  const abiFile = path.join(abiDir, `${abiHash}.json`);

  try {
    const data = JSON.parse(fs.readFileSync(abiFile, "utf8"));
    if (
      data &&
      data.lang === norm &&
      data.realpath === real &&
      String(data.mtime_ns) === mtimeNs &&
      Number(data.size) === sizeNum &&
      (data.env || "") === envHint &&
      typeof data.abi === "string" &&
      data.abi.length > 0
    ) {
      abiMemo.set(memoKey, data.abi);
      return data.abi;
    }
  } catch {
    // Cache miss or unreadable; probe once below.
  }

  const probe = spawnSync(compilerPath, ["--version"], {
    stdio: ["ignore", "pipe", "pipe"],
    encoding: "utf8",
    timeout: 5000,
  });
  if (probe.error || probe.status !== 0) return null;
  const rawOut = (probe.stdout || probe.stderr || "").trim();
  if (!rawOut) return null;
  const firstLine = rawOut.split(/\r?\n/)[0].trim();
  const abi = parseAbiFromVersionLine(norm, firstLine);
  abiMemo.set(memoKey, abi);

  try {
    fs.mkdirSync(abiDir, { recursive: true });
    const tmp = path.join(abiDir, `.${abiHash}.${process.pid}.${Math.random().toString(16).slice(2, 8)}.tmp`);
    const payload = {
      abi,
      env: envHint,
      lang: norm,
      mtime_ns: mtimeNs,
      path: compilerPath,
      realpath: real,
      size: sizeNum,
      version: firstLine,
    };
    fs.writeFileSync(tmp, JSON.stringify(payload), "utf8");
    fs.renameSync(tmp, abiFile);
  } catch {
    // Non-fatal.
  }
  return abi;
}

function cmpCodepoint(a, b) {
  if (a === b) return 0;
  return a < b ? -1 : 1;
}

export function computeCacheKey({ id, src, lang = "c11", flags = [], deps = [], abi, osName, archName }) {
  const safeId = validateToolId(id);
  const normLang = normalizeLang(lang);
  const osSlug = osName || platformOs();
  const archSlug = archName || platformArch();

  const srcBytes = fs.readFileSync(src);
  const h = crypto.createHash("sha256");
  h.update(KEY_PREFIX);
  h.update(`${normLang}\0`, "utf8");
  h.update(`${abi}\0`, "utf8");
  const sortedFlags = [...flags].map(String).sort(cmpCodepoint);
  for (const flag of sortedFlags) {
    h.update(`${flag}\0`, "utf8");
  }
  h.update("\0", "utf8");
  h.update(srcBytes);
  h.update("\0", "utf8");

  const resolvedDeps = [...deps].map((d) => fs.realpathSync(d)).sort(cmpCodepoint);
  for (const depReal of resolvedDeps) {
    h.update(`${path.basename(depReal)}\0`, "utf8");
    h.update(fs.readFileSync(depReal));
    h.update("\0", "utf8");
  }

  const digest16 = h.digest("hex").slice(0, 16);
  return `${safeId}-${osSlug}-${archSlug}-${abi}-${digest16}`;
}

function atomicSymlink(target, linkPath) {
  try {
    if (fs.readlinkSync(linkPath) === target) return;
  } catch {
    // Not present or mismatched.
  }
  fs.mkdirSync(path.dirname(linkPath), { recursive: true });
  const tmpLink = path.join(
    path.dirname(linkPath),
    `.${path.basename(linkPath)}.tmp.${process.pid}.${Math.random().toString(16).slice(2, 8)}`
  );
  try {
    fs.symlinkSync(target, tmpLink);
    fs.renameSync(tmpLink, linkPath);
  } finally {
    try {
      fs.unlinkSync(tmpLink);
    } catch {
      // Already renamed.
    }
  }
}

function splitC11Flags(flags) {
  const pre = [];
  const post = [];
  for (let i = 0; i < flags.length; i += 1) {
    const f = String(flags[i]);
    if (f === "-framework") {
      post.push(f);
      if (i + 1 < flags.length) {
        post.push(String(flags[i + 1]));
        i += 1;
      }
    } else if (f.startsWith("-l") || f.startsWith("-Wl,")) {
      post.push(f);
    } else {
      pre.push(f);
    }
  }
  return [pre, post];
}

function buildCommand(lang, compiler, src, outTmp, flags, strict, osName) {
  if (lang === "c11") {
    const args = ["-std=c11", "-O2", "-Wall", "-Wextra"];
    if (osName === "linux") args.push("-s");
    if (strict) args.push("-Werror");
    const [pre, post] = splitC11Flags(flags);
    args.push(...pre, "-o", outTmp, src, ...post);
    return args;
  }
  const args = [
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
  ];
  if (strict) args.push("-D", "warnings");
  args.push(...flags.map(String), "-o", outTmp, src);
  return args;
}

function isFailedFresh(sentinelPath, ttlMs) {
  if (ttlMs <= 0) return false;
  try {
    const st = fs.statSync(sentinelPath);
    return Date.now() - st.mtimeMs < ttlMs;
  } catch {
    return false;
  }
}

function writeFailureSentinel(sentinelPath, reason) {
  try {
    fs.mkdirSync(path.dirname(sentinelPath), { recursive: true });
    const tmp = `${sentinelPath}.${process.pid}.${Math.random().toString(16).slice(2, 8)}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify({ reason: String(reason).slice(0, 2000), ts: Date.now() / 1000 }), "utf8");
    fs.renameSync(tmp, sentinelPath);
  } catch {
    // Non-fatal.
  }
}

function sleepMsSync(ms) {
  const sab = new SharedArrayBuffer(4);
  const ia = new Int32Array(sab);
  Atomics.wait(ia, 0, 0, ms);
}

function acquireDirLock(lockDir, targetPath, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      fs.mkdirSync(lockDir);
      return true;
    } catch (err) {
      if (err && err.code !== "EEXIST") return false;
      if (isExecutableFile(targetPath)) return false;
      try {
        const st = fs.statSync(lockDir);
        if (Date.now() - st.mtimeMs > Math.max(timeoutMs, 60000)) {
          fs.rmdirSync(lockDir);
          continue;
        }
      } catch {
        continue;
      }
      sleepMsSync(25);
    }
  }
  return false;
}

function releaseDirLock(lockDir) {
  try {
    fs.rmdirSync(lockDir);
  } catch {
    // Ignore.
  }
}

export function ensureNative({
  id,
  src,
  lang = "c11",
  flags = [],
  deps = [],
  smokeArgs = [],
  linkBin = true,
  strict = false,
  timeoutMs = DEFAULT_TIMEOUT_MS,
}) {
  if (isDisabled(id)) return null;
  let safeId;
  let normLang;
  try {
    safeId = validateToolId(id);
    normLang = normalizeLang(lang);
  } catch {
    return null;
  }
  if (!src || !fs.existsSync(src)) return null;

  const compiler = discoverCompiler(normLang);
  if (!compiler) return null;

  const abi = compilerAbi(normLang, compiler);
  if (!abi) return null;

  const osName = platformOs();
  const archName = platformArch();
  let key;
  try {
    key = computeCacheKey({ id: safeId, src, lang: normLang, flags, deps, abi, osName, archName });
  } catch {
    return null;
  }

  const root = cacheDir();
  const target = path.join(root, key);
  const linkPath = path.join(binDir(), safeId);

  // Warm hit fast path: single accessSync check, zero subprocesses.
  if (isExecutableFile(target)) {
    if (linkBin) {
      try {
        atomicSymlink(target, linkPath);
      } catch {
        // Non-fatal.
      }
    }
    return target;
  }

  const sentinel = path.join(root, ".failed", key);
  const ttlMs = failTtlMs();
  if (!strict && isFailedFresh(sentinel, ttlMs)) return null;

  const locksDir = path.join(root, ".locks");
  const tmpDir = path.join(root, ".tmp");
  try {
    fs.mkdirSync(locksDir, { recursive: true });
    fs.mkdirSync(tmpDir, { recursive: true });
  } catch {
    return null;
  }

  const lockDir = path.join(locksDir, `${key}.dlock`);
  const acquired = acquireDirLock(lockDir, target, timeoutMs);
  if (!acquired) {
    if (isExecutableFile(target)) {
      if (linkBin) {
        try {
          atomicSymlink(target, linkPath);
        } catch {
          // Non-fatal.
        }
      }
      return target;
    }
    return null;
  }

  try {
    if (isExecutableFile(target)) {
      if (linkBin) {
        try {
          atomicSymlink(target, linkPath);
        } catch {
          // Non-fatal.
        }
      }
      return target;
    }

    if (!strict && isFailedFresh(sentinel, ttlMs)) return null;

    const tmpOut = path.join(tmpDir, `${key}.${process.pid}.${Math.random().toString(16).slice(2, 10)}`);
    const compileArgs = buildCommand(normLang, compiler, src, tmpOut, flags, strict, osName);
    const proc = spawnSync(compiler, compileArgs, {
      stdio: ["ignore", "pipe", "pipe"],
      encoding: "utf8",
      timeout: timeoutMs,
    });
    if (proc.error || proc.status !== 0 || !fs.existsSync(tmpOut)) {
      try {
        fs.unlinkSync(tmpOut);
      } catch {
        // Ignore.
      }
      writeFailureSentinel(sentinel, proc.stderr || proc.stdout || String(proc.error || "compile failed"));
      return null;
    }

    fs.chmodSync(tmpOut, 0o755);

    if (smokeArgs && smokeArgs.length > 0) {
      const smoke = spawnSync(tmpOut, smokeArgs.map(String), {
        stdio: ["ignore", "pipe", "pipe"],
        encoding: "utf8",
        timeout: Math.min(timeoutMs, 10000),
      });
      if (smoke.error || smoke.status !== 0) {
        try {
          fs.unlinkSync(tmpOut);
        } catch {
          // Ignore.
        }
        writeFailureSentinel(sentinel, smoke.stderr || smoke.stdout || "smoke failed");
        return null;
      }
    }

    fs.renameSync(tmpOut, target);
    try {
      fs.unlinkSync(sentinel);
    } catch {
      // Ignore.
    }
    if (linkBin) {
      try {
        atomicSymlink(target, linkPath);
      } catch {
        // Non-fatal.
      }
    }
    return target;
  } catch (err) {
    writeFailureSentinel(sentinel, String(err));
    return null;
  } finally {
    releaseDirLock(lockDir);
  }
}

function normalizeRunArgs(first, src, args, opts) {
  if (first && typeof first === "object" && !Array.isArray(first)) {
    return first;
  }
  return { ...(opts || {}), id: first, src, args: args || [] };
}

export function runNativeBytes(first, src, args, opts) {
  const cfg = normalizeRunArgs(first, src, args, opts);
  const binPath = ensureNative(cfg);
  if (!binPath) return null;
  const proc = spawnSync(binPath, (cfg.args || []).map(String), {
    input: cfg.stdin ?? cfg.stdinBytes ?? undefined,
    stdio: [cfg.stdin !== undefined || cfg.stdinBytes !== undefined ? "pipe" : "ignore", "pipe", "pipe"],
    timeout: cfg.timeoutMs ?? 5000,
  });
  if (proc.error) return null;
  return {
    status: proc.status ?? 1,
    stdout: proc.stdout || Buffer.alloc(0),
    stderr: proc.stderr || Buffer.alloc(0),
  };
}

export function runNativeJson(first, src, args, opts) {
  const res = runNativeBytes(first, src, args, opts);
  if (!res || res.status !== 0) return null;
  try {
    return JSON.parse(res.stdout.toString("utf8"));
  } catch {
    return null;
  }
}
