#!/usr/bin/env node
// siso-compute-install: declarative, license-fenced, SHA-256-verified installer & verifier
// reading tools/agent-compute-stack.json. Zero external dependencies (Node 22+).
// Fail-closed: refuses unpinned or mismatched SHA-256 checksums and enforces PROCESS-only license fences.
import { execFileSync } from 'node:child_process';
import { createHash, timingSafeEqual } from 'node:crypto';
import {
  accessSync,
  chmodSync,
  constants,
  copyFileSync,
  createReadStream,
  createWriteStream,
  existsSync,
  mkdirSync,
  mkdtempSync,
  readFileSync,
  renameSync,
  rmSync,
  statSync,
  writeFileSync,
} from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { basename, dirname, isAbsolute, join, relative, resolve, sep } from 'node:path';
import { Readable } from 'node:stream';
import { pipeline } from 'node:stream/promises';
import { fileURLToPath } from 'node:url';

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
export const DEFAULT_MANIFEST_PATH = resolve(SCRIPT_DIR, '..', 'tools', 'agent-compute-stack.json');

const SHA256_RE = /^[0-9a-f]{64}$/;
const PROCESS_FENCE_LICENSE_RE = /\b(AGPL|GPL|BUSL|ELv2)\b/i;

export function isValidSha256(value) {
  return typeof value === 'string' && SHA256_RE.test(value);
}

export function requiresProcessFence(license) {
  return typeof license === 'string' && PROCESS_FENCE_LICENSE_RE.test(license);
}

export function formatLicenseFenceNote(entry) {
  const fence = entry.fence || 'UNKNOWN';
  const lic = entry.license || 'UNSPECIFIED';
  if (fence === 'PROCESS' || requiresProcessFence(lic)) {
    return `PROCESS-ONLY license fence (${lic}): invoke strictly as an external subprocess/service; NEVER link, bundle, or embed into MIT or proprietary packages.`;
  }
  return `DIRECT license (${lic}): eligible for direct dependency or standalone CLI usage.`;
}

export function resolveHome(opts = {}) {
  return opts.home || process.env.HOME || homedir();
}

export function resolveDirs(opts = {}) {
  const home = resolveHome(opts);
  const binDir = opts.binDir || join(home, '.local', 'bin');
  const libRoot = opts.libRoot || join(home, '.local', 'lib', 'siso-compute-stack');
  const stateDir = opts.stateDir || join(home, '.local', 'state', 'siso-compute-stack');
  return { home, binDir, libRoot, stateDir };
}

export function hostPlatformKey(platform = process.platform, arch = process.arch) {
  return `${platform}-${arch}`;
}

export function resolvePlatformEntry(item, platformKey = hostPlatformKey()) {
  const plat = item?.platforms?.[platformKey];
  if (plat && typeof plat === 'object') {
    return { ...item, ...plat };
  }
  return item;
}

export function loadManifest(manifestPath = DEFAULT_MANIFEST_PATH, platformKey = hostPlatformKey()) {
  const raw = readFileSync(manifestPath, 'utf8');
  const doc = JSON.parse(raw);
  if (!doc || typeof doc !== 'object') {
    throw new Error(`Invalid manifest JSON: ${manifestPath}`);
  }
  const entries = [];
  for (const wave of ['wave1', 'wave2']) {
    if (!Array.isArray(doc[wave])) continue;
    for (const item of doc[wave]) {
      entries.push({ ...resolvePlatformEntry(item, platformKey), wave });
    }
  }
  return { doc, entries, manifestPath };
}

export function isInstallable(entry) {
  return Boolean(entry && typeof entry.url === 'string' && entry.url.length > 0 && typeof entry.binaryName === 'string' && entry.binaryName.length > 0);
}

export function validateEntryPolicy(entry) {
  const errors = [];
  if (!entry || typeof entry.id !== 'string' || !entry.id.trim()) {
    errors.push('entry missing non-empty id');
    return errors;
  }
  if (requiresProcessFence(entry.license) && entry.fence !== 'PROCESS') {
    errors.push(`${entry.id}: license "${entry.license}" requires fence="PROCESS" (found "${entry.fence || 'unset'}")`);
  }
  if (isInstallable(entry)) {
    if (!isValidSha256(entry.sha256)) {
      errors.push(`${entry.id}: installable entry lacks valid 64-hex pinned sha256`);
    }
    if (!entry.pinnedRelease || typeof entry.pinnedRelease !== 'string') {
      errors.push(`${entry.id}: installable entry missing pinnedRelease`);
    }
    const fmt = entry.archiveFormat || 'raw';
    if (!['raw', 'tar.gz'].includes(fmt)) {
      errors.push(`${entry.id}: unsupported archiveFormat "${fmt}"`);
    }
    if (entry.binaryName.includes('/') || entry.binaryName.includes('..')) {
      errors.push(`${entry.id}: unsafe binaryName "${entry.binaryName}"`);
    }
  }
  return errors;
}

export function validateManifestPolicy(entries) {
  const errors = [];
  const seen = new Set();
  for (const entry of entries) {
    if (seen.has(entry.id)) {
      errors.push(`duplicate stack entry id: ${entry.id}`);
    }
    seen.add(entry.id);
    errors.push(...validateEntryPolicy(entry));
  }
  return errors;
}

export async function computeSha256(filePath) {
  const hash = createHash('sha256');
  await pipeline(createReadStream(filePath), hash);
  return hash.digest('hex');
}

export function sha256Equal(expectedHex, actualHex) {
  if (!isValidSha256(expectedHex) || !isValidSha256(actualHex)) return false;
  return timingSafeEqual(Buffer.from(expectedHex, 'hex'), Buffer.from(actualHex, 'hex'));
}

function receiptPathFor(stateDir, id) {
  return join(stateDir, `${id}.json`);
}

function readReceipt(stateDir, id) {
  const p = receiptPathFor(stateDir, id);
  if (!existsSync(p)) return null;
  try {
    return JSON.parse(readFileSync(p, 'utf8'));
  } catch {
    return { corrupt: true, path: p };
  }
}

function isExecutableFile(p) {
  try {
    if (!statSync(p).isFile()) return false;
    accessSync(p, constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export function listEntries(manifestPath = DEFAULT_MANIFEST_PATH) {
  const { entries } = loadManifest(manifestPath);
  return entries.map((e) => ({
    id: e.id,
    wave: e.wave,
    pinnedRelease: e.pinnedRelease || null,
    asset: e.asset || null,
    binaryName: e.binaryName || null,
    sha256: e.sha256 || null,
    installable: isInstallable(e),
    pinned: isValidSha256(e.sha256),
    license: e.license || null,
    fence: e.fence || null,
    fenceNote: formatLicenseFenceNote(e),
    prerequisite: e.prerequisite || null,
    installRail: e.installRail || null,
  }));
}

export function getStatus(opts = {}) {
  const manifestPath = opts.manifestPath || DEFAULT_MANIFEST_PATH;
  const { binDir, stateDir } = resolveDirs(opts);
  const { entries } = loadManifest(manifestPath);
  return entries.map((e) => {
    const installable = isInstallable(e);
    const binaryPath = e.binaryName ? join(binDir, e.binaryName) : null;
    const binaryExists = Boolean(binaryPath && existsSync(binaryPath));
    const binaryExecutable = Boolean(binaryPath && isExecutableFile(binaryPath));
    const receipt = readReceipt(stateDir, e.id);
    const pinnedMatch = Boolean(
      receipt && !receipt.corrupt && isValidSha256(e.sha256) && sha256Equal(e.sha256, receipt.assetSha256)
    );
    let state = 'declarative-only';
    if (installable) {
      if (binaryExecutable && pinnedMatch) state = 'installed-pinned';
      else if (binaryExists && receipt?.corrupt) state = 'receipt-corrupt';
      else if (binaryExists && receipt && !pinnedMatch) state = 'drifted-release';
      else if (binaryExists) state = 'installed-untracked';
      else state = 'not-installed';
    }
    return {
      id: e.id,
      wave: e.wave,
      state,
      installable,
      pinnedRelease: e.pinnedRelease || null,
      binaryPath,
      binaryExists,
      binaryExecutable,
      receiptPresent: Boolean(receipt),
      pinnedMatch,
      license: e.license || null,
      fence: e.fence || null,
      fenceNote: formatLicenseFenceNote(e),
    };
  });
}

export async function verifyStack(opts = {}) {
  const manifestPath = opts.manifestPath || DEFAULT_MANIFEST_PATH;
  const { binDir, stateDir } = resolveDirs(opts);
  const { entries } = loadManifest(manifestPath);
  const policyErrors = validateManifestPolicy(entries);
  const checks = [];
  const errors = [...policyErrors];

  const targetEntries = opts.id ? entries.filter((e) => e.id === opts.id) : entries;
  if (opts.id && targetEntries.length === 0) {
    errors.push(`unknown stack entry id: ${opts.id}`);
  }

  for (const e of targetEntries) {
    if (!isInstallable(e)) continue;
    const binaryPath = join(binDir, e.binaryName);
    const receipt = readReceipt(stateDir, e.id);
    if (!existsSync(binaryPath) && !receipt) {
      checks.push({ id: e.id, status: 'not-installed', ok: true });
      continue;
    }
    if (!existsSync(binaryPath) && receipt) {
      const msg = `${e.id}: receipt exists but binary missing at ${binaryPath}`;
      errors.push(msg);
      checks.push({ id: e.id, status: 'missing-binary', ok: false, error: msg });
      continue;
    }
    if (!receipt || receipt.corrupt) {
      const msg = `${e.id}: binary exists at ${binaryPath} without valid SHA-256 install receipt`;
      errors.push(msg);
      checks.push({ id: e.id, status: 'unverified-binary', ok: false, error: msg });
      continue;
    }
    if (!isValidSha256(e.sha256) || !sha256Equal(e.sha256, receipt.assetSha256)) {
      const msg = `${e.id}: manifest pin ${e.sha256} does not match receipt assetSha256 ${receipt.assetSha256}`;
      errors.push(msg);
      checks.push({ id: e.id, status: 'pin-mismatch', ok: false, error: msg });
      continue;
    }
    const liveSha = await computeSha256(binaryPath);
    if (!sha256Equal(receipt.binarySha256, liveSha)) {
      const msg = `${e.id}: live binary SHA-256 mismatch at ${binaryPath} (expected ${receipt.binarySha256}, actual ${liveSha})`;
      errors.push(msg);
      checks.push({ id: e.id, status: 'binary-tampered', ok: false, error: msg });
      continue;
    }
    if (!isExecutableFile(binaryPath)) {
      const msg = `${e.id}: binary at ${binaryPath} is not executable`;
      errors.push(msg);
      checks.push({ id: e.id, status: 'not-executable', ok: false, error: msg });
      continue;
    }
    checks.push({
      id: e.id,
      status: 'verified',
      ok: true,
      binaryPath,
      assetSha256: receipt.assetSha256,
      binarySha256: liveSha,
      fence: e.fence,
    });
  }

  return { ok: errors.length === 0, errors, checks };
}

async function downloadToFile(urlString, destPath) {
  let parsed;
  try {
    parsed = new URL(urlString);
  } catch {
    throw new Error(`Invalid download URL: ${urlString}`);
  }
  if (parsed.protocol === 'file:') {
    const srcPath = fileURLToPath(parsed);
    copyFileSync(srcPath, destPath);
    return;
  }
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') {
    throw new Error(`Unsupported URL protocol "${parsed.protocol}" for ${urlString}`);
  }
  const resp = await fetch(urlString, { redirect: 'follow' });
  if (!resp.ok || !resp.body) {
    throw new Error(`Download failed (${resp.status} ${resp.statusText}) for ${urlString}`);
  }
  await pipeline(Readable.fromWeb(resp.body), createWriteStream(destPath));
}

function safeResolveInside(baseDir, entryPath) {
  if (!entryPath || typeof entryPath !== 'string' || entryPath.startsWith('/') || entryPath.includes('\0')) {
    throw new Error(`Unsafe archive entry path: ${entryPath}`);
  }
  const full = resolve(baseDir, entryPath);
  const rel = relative(baseDir, full);
  if (!rel || isAbsolute(rel) || rel === '..' || rel.startsWith(`..${sep}`)) {
    throw new Error(`Archive entry escapes staging dir: ${entryPath}`);
  }
  return full;
}

function atomicPlaceFile(srcPath, destPath, mode) {
  mkdirSync(dirname(destPath), { recursive: true });
  const tmpDest = `${destPath}.tmp.${process.pid}.${Date.now()}`;
  try {
    copyFileSync(srcPath, tmpDest);
    chmodSync(tmpDest, mode);
    renameSync(tmpDest, destPath);
  } catch (err) {
    rmSync(tmpDest, { force: true });
    throw err;
  }
}

export async function installTool(id, opts = {}) {
  const manifestPath = opts.manifestPath || DEFAULT_MANIFEST_PATH;
  const dryRun = Boolean(opts.dryRun);
  const { binDir, libRoot, stateDir } = resolveDirs(opts);
  const { entries } = loadManifest(manifestPath);

  const entry = entries.find((e) => e.id === id);
  if (!entry) {
    throw new Error(`Unknown stack entry "${id}". Run with --list to see available IDs.`);
  }

  // Fail-closed license fence validation
  if (requiresProcessFence(entry.license) && entry.fence !== 'PROCESS') {
    throw new Error(`Refusing install of "${id}": license "${entry.license}" must be fence="PROCESS".`);
  }

  // Fail-closed binary + pin validation
  if (!isInstallable(entry)) {
    throw new Error(`Entry "${id}" is not a direct binary installable entry (installRail: ${entry.installRail || 'none'}).`);
  }
  if (!isValidSha256(entry.sha256)) {
    throw new Error(`Refusing unpinned install of "${id}": missing valid 64-hex SHA-256 checksum in manifest.`);
  }
  const policyErrors = validateEntryPolicy(entry);
  if (policyErrors.length > 0) {
    throw new Error(`Policy validation failed for "${id}": ${policyErrors.join('; ')}`);
  }

  const destBinary = join(binDir, entry.binaryName);
  const archiveFormat = entry.archiveFormat || 'raw';
  const archiveEntry = entry.archiveEntry || entry.binaryName;
  const companionEntries = Array.isArray(entry.companionEntries) ? entry.companionEntries : [];
  const fenceNote = formatLicenseFenceNote(entry);

  const plan = {
    id: entry.id,
    pinnedRelease: entry.pinnedRelease,
    asset: entry.asset || basename(entry.url),
    url: entry.url,
    expectedSha256: entry.sha256,
    archiveFormat,
    archiveEntry: archiveFormat === 'tar.gz' ? archiveEntry : null,
    companionEntries,
    destBinary,
    libDir: companionEntries.length > 0 ? join(libRoot, entry.id) : null,
    license: entry.license,
    fence: entry.fence,
    fenceNote,
    dryRun,
  };

  if (dryRun) {
    return { ok: true, dryRun: true, plan };
  }

  const stageDir = mkdtempSync(join(tmpdir(), `siso-compute-install-${id}-`));
  try {
    const downloadedPath = join(stageDir, basename(entry.asset || entry.binaryName));
    await downloadToFile(entry.url, downloadedPath);

    const actualSha256 = await computeSha256(downloadedPath);
    if (!sha256Equal(entry.sha256, actualSha256)) {
      throw new Error(
        `SHA-256 verification FAILED for "${id}" (${plan.asset}): expected ${entry.sha256}, actual ${actualSha256}. Refusing to install.`
      );
    }

    let stagedBinaryPath = downloadedPath;
    const placedCompanions = [];

    if (archiveFormat === 'tar.gz') {
      const extractDir = join(stageDir, 'extracted');
      mkdirSync(extractDir, { recursive: true });
      // Verify tar archive entries have no path traversal before extracting
      const listing = execFileSync('tar', ['-tzf', downloadedPath], { encoding: 'utf8' })
        .split('\n')
        .map((s) => s.trim())
        .filter(Boolean);
      for (const item of listing) {
        if (item.startsWith('/') || item.split('/').includes('..')) {
          throw new Error(`Refusing tar archive with unsafe path entry: ${item}`);
        }
      }
      execFileSync('tar', ['-xzf', downloadedPath, '-C', extractDir], { stdio: 'pipe' });
      stagedBinaryPath = safeResolveInside(extractDir, archiveEntry);
      if (!existsSync(stagedBinaryPath) || !statSync(stagedBinaryPath).isFile()) {
        throw new Error(`Expected archive binary "${archiveEntry}" not found in ${plan.asset}`);
      }
      if (companionEntries.length > 0) {
        const libDir = join(libRoot, entry.id);
        for (const comp of companionEntries) {
          const srcComp = safeResolveInside(extractDir, comp);
          if (!existsSync(srcComp) || !statSync(srcComp).isFile()) {
            throw new Error(`Expected companion entry "${comp}" not found in ${plan.asset}`);
          }
          const destComp = join(libDir, basename(comp));
          atomicPlaceFile(srcComp, destComp, 0o644);
          placedCompanions.push(destComp);
        }
      }
    }

    const binarySha256 = await computeSha256(stagedBinaryPath);
    atomicPlaceFile(stagedBinaryPath, destBinary, 0o755);

    mkdirSync(stateDir, { recursive: true });
    const receipt = {
      schema: 'siso.compute-install.receipt/1',
      id: entry.id,
      pinnedRelease: entry.pinnedRelease,
      asset: plan.asset,
      url: entry.url,
      assetSha256: actualSha256,
      binarySha256,
      binaryPath: destBinary,
      companionPaths: placedCompanions,
      license: entry.license,
      fence: entry.fence,
      fenceNote,
      installedAt: new Date().toISOString(),
    };
    writeFileSync(receiptPathFor(stateDir, entry.id), JSON.stringify(receipt, null, 2) + '\n', 'utf8');

    return { ok: true, dryRun: false, plan, receipt };
  } finally {
    rmSync(stageDir, { recursive: true, force: true });
  }
}

function parseCliArgs(argv) {
  const opts = {
    action: null,
    id: null,
    dryRun: false,
    json: false,
    manifestPath: process.env.SISO_COMPUTE_MANIFEST || DEFAULT_MANIFEST_PATH,
    binDir: null,
  };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a === '--list') opts.action = 'list';
    else if (a === '--status') opts.action = 'status';
    else if (a === '--verify') {
      opts.action = 'verify';
      if (argv[i + 1] && !argv[i + 1].startsWith('-')) {
        opts.id = argv[++i];
      }
    } else if (a === '--install') {
      opts.action = 'install';
      opts.id = argv[++i] || null;
    } else if (a === '--dry-run') opts.dryRun = true;
    else if (a === '--json') opts.json = true;
    else if (a === '--manifest') opts.manifestPath = argv[++i] || opts.manifestPath;
    else if (a === '--bin-dir') opts.binDir = argv[++i] || null;
    else if (a === '-h' || a === '--help') opts.action = 'help';
    else throw new Error(`Unknown argument: ${a}`);
  }
  if (!opts.action && opts.dryRun) opts.action = 'dry-run-all';
  if (!opts.action) opts.action = 'help';
  return opts;
}

function usageText() {
  return [
    'siso-compute-install — declarative, license-fenced, SHA-256-verified compute stack installer',
    '',
    'Usage:',
    '  siso-compute-install --list [--json] [--manifest PATH]',
    '  siso-compute-install --status [--json] [--manifest PATH]',
    '  siso-compute-install --verify [ID] [--json] [--manifest PATH]',
    '  siso-compute-install --dry-run [--install ID] [--json] [--manifest PATH]',
    '  siso-compute-install --install <ID> [--dry-run] [--json] [--manifest PATH] [--bin-dir DIR]',
    '',
    'Security invariants:',
    '  - Fail-closed SHA-256 verification against pinned checksum before placing into ~/.local/bin.',
    '  - Refuses unpinned or mismatched checksums and deletes staging artifacts on failure.',
    '  - Enforces PROCESS-only license fences for AGPL / GPL / BUSL / ELv2 runtimes.',
  ].join('\n');
}

export async function main(argv = process.argv.slice(2)) {
  let opts;
  try {
    opts = parseCliArgs(argv);
  } catch (err) {
    process.stderr.write(`Error: ${err.message}\n`);
    return 2;
  }

  try {
    if (opts.action === 'help') {
      process.stdout.write(usageText() + '\n');
      return 0;
    }

    if (opts.action === 'list') {
      const items = listEntries(opts.manifestPath);
      if (opts.json) {
        process.stdout.write(JSON.stringify(items, null, 2) + '\n');
      } else {
        for (const it of items) {
          const pin = it.pinned ? it.sha256.slice(0, 12) : 'unpinned';
          const kind = it.installable ? 'binary' : 'declarative';
          process.stdout.write(
            `${it.id.padEnd(28)} ${it.wave.padEnd(6)} ${kind.padEnd(12)} ${(it.pinnedRelease || '-').padEnd(22)} sha256:${pin} [${it.fence || '?'}]\n`
          );
          if (it.fence === 'PROCESS') {
            process.stdout.write(`  ! ${it.fenceNote}\n`);
          }
        }
      }
      return 0;
    }

    if (opts.action === 'status') {
      const items = getStatus(opts);
      if (opts.json) {
        process.stdout.write(JSON.stringify(items, null, 2) + '\n');
      } else {
        for (const it of items) {
          process.stdout.write(
            `${it.id.padEnd(28)} ${it.state.padEnd(20)} ${(it.pinnedRelease || '-').padEnd(22)} [${it.fence || '?'}] ${it.binaryPath || '-'}\n`
          );
        }
      }
      return 0;
    }

    if (opts.action === 'verify') {
      const res = await verifyStack(opts);
      if (opts.json) {
        process.stdout.write(JSON.stringify(res, null, 2) + '\n');
      } else if (res.ok) {
        process.stdout.write(`VERIFY PASS (${res.checks.length} installable entries checked, 0 policy/hash errors)\n`);
        for (const c of res.checks) {
          process.stdout.write(`  ok  ${c.id.padEnd(26)} ${c.status}\n`);
        }
      } else {
        for (const err of res.errors) {
          process.stderr.write(`VERIFY FAIL: ${err}\n`);
        }
      }
      return res.ok ? 0 : 1;
    }

    if (opts.action === 'dry-run-all') {
      const { entries } = loadManifest(opts.manifestPath);
      const plans = [];
      for (const e of entries) {
        if (!isInstallable(e)) continue;
        const r = await installTool(e.id, { ...opts, dryRun: true });
        plans.push(r.plan);
      }
      if (opts.json) {
        process.stdout.write(JSON.stringify(plans, null, 2) + '\n');
      } else {
        for (const p of plans) {
          process.stdout.write(`[DRY-RUN] ${p.id} ${p.pinnedRelease} -> ${p.destBinary}\n`);
          process.stdout.write(`  url:    ${p.url}\n`);
          process.stdout.write(`  sha256: ${p.expectedSha256}\n`);
          process.stdout.write(`  fence:  ${p.fenceNote}\n`);
        }
      }
      return 0;
    }

    if (opts.action === 'install') {
      if (!opts.id) {
        process.stderr.write('Error: --install requires a tool <ID>.\n');
        return 2;
      }
      const res = await installTool(opts.id, opts);
      if (opts.json) {
        process.stdout.write(JSON.stringify(res, null, 2) + '\n');
      } else if (res.dryRun) {
        const p = res.plan;
        process.stdout.write(`[DRY-RUN] ${p.id} ${p.pinnedRelease} -> ${p.destBinary}\n`);
        process.stdout.write(`  url:    ${p.url}\n`);
        process.stdout.write(`  sha256: ${p.expectedSha256}\n`);
        process.stdout.write(`  fence:  ${p.fenceNote}\n`);
      } else {
        const r = res.receipt;
        process.stdout.write(`INSTALLED ${r.id} ${r.pinnedRelease} -> ${r.binaryPath}\n`);
        process.stdout.write(`  asset sha256:  ${r.assetSha256} (verified)\n`);
        process.stdout.write(`  binary sha256: ${r.binarySha256}\n`);
        process.stdout.write(`  license fence: ${r.fenceNote}\n`);
      }
      return 0;
    }

    process.stderr.write(`Error: unhandled action ${opts.action}\n`);
    return 2;
  } catch (err) {
    process.stderr.write(`Error: ${err.message}\n`);
    return 1;
  }
}

if (import.meta.main) {
  main().then((code) => {
    process.exitCode = code;
  });
}
