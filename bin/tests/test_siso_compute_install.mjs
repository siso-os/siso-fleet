import assert from 'node:assert/strict';
import { execFileSync, spawn, spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { describe, test } from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import {
  DEFAULT_MANIFEST_PATH,
  formatLicenseFenceNote,
  getStatus,
  installTool,
  listEntries,
  validateManifestPolicy,
  verifyStack,
} from '../siso-compute-install.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const WRAPPER = resolve(HERE, '..', 'siso-compute-install');

function sha256Buf(buf) {
  return createHash('sha256').update(buf).digest('hex');
}

function runCli(args, env = {}) {
  return spawnSync(WRAPPER, args, {
    encoding: 'utf8',
    env: { ...process.env, ...env },
  });
}

function runCliAsync(args, env = {}) {
  return new Promise((resolveDone, reject) => {
    const child = spawn(WRAPPER, args, {
      env: { ...process.env, ...env },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    child.stdout.setEncoding('utf8');
    child.stderr.setEncoding('utf8');
    child.stdout.on('data', (c) => (stdout += c));
    child.stderr.on('data', (c) => (stderr += c));
    child.on('error', reject);
    child.on('close', (status) => resolveDone({ status, stdout, stderr }));
  });
}

describe('siso-compute-install declarative SHA-256 installer', () => {
  test('real agent-compute-stack.json passes --list, --status, --dry-run, --verify in temp HOME with license fences', (t) => {
    const tmpHome = mkdtempSync(join(tmpdir(), 'siso-ci-home-'));
    t.after(() => rmSync(tmpHome, { recursive: true, force: true }));

    // Programmatic checks on real manifest
    const entries = listEntries(DEFAULT_MANIFEST_PATH);
    assert.ok(entries.length >= 6, 'expected wave1+wave2 entries in agent-compute-stack.json');

    const lp = entries.find((e) => e.id === 'lightpanda-cdp');
    assert.ok(lp, 'lightpanda-cdp must be present');
    assert.equal(lp.fence, 'PROCESS');
    assert.equal(lp.pinned, true);
    assert.match(lp.fenceNote, /PROCESS-ONLY.*AGPL-3\.0/);

    const rtk = entries.find((e) => e.id === 'rtk-oss-cli');
    assert.ok(rtk && rtk.pinned && rtk.fence === 'PROCESS');
    assert.match(rtk.fenceNote, /PROCESS-ONLY/);

    const ctx = entries.find((e) => e.id === 'context-mode-sqlite');
    assert.ok(ctx && ctx.fence === 'PROCESS');
    assert.match(ctx.fenceNote, /PROCESS-ONLY.*ELv2/);

    // CLI wrapper checks in isolated temp HOME
    const listRes = runCli(['--list'], { HOME: tmpHome });
    assert.equal(listRes.status, 0, listRes.stderr);
    assert.match(listRes.stdout, /lightpanda-cdp/);
    assert.match(listRes.stdout, /pinchtab-shared-chrome/);
    assert.match(listRes.stdout, /PROCESS-ONLY license fence/);

    const statusRes = runCli(['--status', '--json'], { HOME: tmpHome });
    assert.equal(statusRes.status, 0, statusRes.stderr);
    const statuses = JSON.parse(statusRes.stdout);
    const lpStatus = statuses.find((s) => s.id === 'lightpanda-cdp');
    assert.equal(lpStatus.state, 'not-installed');
    assert.equal(lpStatus.binaryExists, false);

    const dryRes = runCli(['--dry-run', '--install', 'lightpanda-cdp'], { HOME: tmpHome });
    assert.equal(dryRes.status, 0, dryRes.stderr);
    assert.match(dryRes.stdout, /\[DRY-RUN\] lightpanda-cdp/);
    assert.match(dryRes.stdout, /9f43f78b8737c4ac37b031a48b2943a9d81680a2c54bdca91d3db21517a981c8/);
    assert.match(dryRes.stdout, /PROCESS-ONLY/);
    assert.equal(existsSync(join(tmpHome, '.local', 'bin', 'lightpanda')), false, 'dry-run must write nothing');

    const verifyRes = runCli(['--verify'], { HOME: tmpHome });
    assert.equal(verifyRes.status, 0, verifyRes.stderr);
    assert.match(verifyRes.stdout, /VERIFY PASS/);
  });

  test('installs pinned raw binary over local HTTP into temp HOME, updates status, and detects post-install tamper', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-ci-raw-'));
    const tmpHome = join(dir, 'home');
    mkdirSync(tmpHome, { recursive: true });
    t.after(() => rmSync(dir, { recursive: true, force: true }));

    const payload = Buffer.from('#!/bin/sh\necho "mock-tool-v1"\n', 'utf8');
    const goodSha = sha256Buf(payload);

    const server = createServer((req, res) => {
      if (req.url === '/mock-tool-arm64') {
        res.writeHead(200, { 'content-type': 'application/octet-stream' });
        res.end(payload);
        return;
      }
      res.writeHead(404);
      res.end('not found');
    });
    await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen));
    t.after(() => {
      server.closeAllConnections?.();
      server.close();
    });
    const { port } = server.address();

    const manifestPath = join(dir, 'manifest.json');
    writeFileSync(
      manifestPath,
      JSON.stringify({
        schema: 'siso.omarchy.agent-compute-stack/1',
        wave1: [
          {
            id: 'mock-agpl-bin',
            pinnedRelease: 'v1.0.0',
            asset: 'mock-tool-arm64',
            url: `http://127.0.0.1:${port}/mock-tool-arm64`,
            sha256: goodSha,
            archiveFormat: 'raw',
            binaryName: 'mock-tool',
            license: 'AGPL-3.0',
            fence: 'PROCESS',
          },
        ],
        wave2: [],
      })
    );

    const installRes = await runCliAsync(['--install', 'mock-agpl-bin', '--manifest', manifestPath], { HOME: tmpHome });
    assert.equal(installRes.status, 0, installRes.stderr);
    assert.match(installRes.stdout, /INSTALLED mock-agpl-bin/);
    assert.match(installRes.stdout, /PROCESS-ONLY license fence \(AGPL-3\.0\)/);

    const installedBin = join(tmpHome, '.local', 'bin', 'mock-tool');
    assert.equal(existsSync(installedBin), true);
    assert.ok((statSync(installedBin).mode & 0o111) !== 0, 'installed binary must be executable');
    assert.equal(execFileSync(installedBin, [], { encoding: 'utf8' }).trim(), 'mock-tool-v1');

    const status = getStatus({ manifestPath, home: tmpHome });
    assert.equal(status[0].state, 'installed-pinned');
    assert.equal(status[0].pinnedMatch, true);

    const v1 = await verifyStack({ manifestPath, home: tmpHome });
    assert.equal(v1.ok, true);
    assert.equal(v1.checks[0].status, 'verified');

    // Planted tamper after install: verify must fail closed!
    writeFileSync(installedBin, '#!/bin/sh\necho "tampered"\n');
    chmodSync(installedBin, 0o755);
    const v2 = await verifyStack({ manifestPath, home: tmpHome });
    assert.equal(v2.ok, false);
    assert.equal(v2.checks[0].status, 'binary-tampered');
    assert.match(v2.errors[0], /live binary SHA-256 mismatch/);
  });

  test('installs pinned tar.gz archive with binary + companion file into temp HOME', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-ci-tar-'));
    const tmpHome = join(dir, 'home');
    const srcDir = join(dir, 'src');
    mkdirSync(tmpHome, { recursive: true });
    mkdirSync(srcDir, { recursive: true });
    t.after(() => rmSync(dir, { recursive: true, force: true }));

    writeFileSync(join(srcDir, 'inner-bin'), '#!/bin/sh\necho "tar-ok"\n', { mode: 0o755 });
    writeFileSync(join(srcDir, 'companion.so'), 'mock-shared-lib-bytes');
    const tarPath = join(dir, 'pkg.tar.gz');
    execFileSync('tar', ['-czf', tarPath, '-C', srcDir, 'inner-bin', 'companion.so']);
    const tarSha = sha256Buf(readFileSync(tarPath));

    const manifestPath = join(dir, 'manifest.json');
    writeFileSync(
      manifestPath,
      JSON.stringify({
        schema: 'siso.omarchy.agent-compute-stack/1',
        wave1: [
          {
            id: 'mock-tar-tool',
            pinnedRelease: 'v2.1.0',
            asset: 'pkg.tar.gz',
            url: pathToFileURL(tarPath).href,
            sha256: tarSha,
            archiveFormat: 'tar.gz',
            archiveEntry: 'inner-bin',
            companionEntries: ['companion.so'],
            binaryName: 'tar-tool',
            license: 'MIT',
            fence: 'DIRECT',
          },
        ],
        wave2: [],
      })
    );

    const res = await installTool('mock-tar-tool', { manifestPath, home: tmpHome });
    assert.equal(res.ok, true);
    const installedBin = join(tmpHome, '.local', 'bin', 'tar-tool');
    const installedComp = join(tmpHome, '.local', 'lib', 'siso-compute-stack', 'mock-tar-tool', 'companion.so');
    assert.equal(execFileSync(installedBin, [], { encoding: 'utf8' }).trim(), 'tar-ok');
    assert.equal(readFileSync(installedComp, 'utf8'), 'mock-shared-lib-bytes');
  });

  test('PLANTED FAILURE ORACLES: rejects corrupted SHA-256, unpinned entries, and license fence violations fail-closed', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-ci-fail-'));
    const tmpHome = join(dir, 'home');
    mkdirSync(tmpHome, { recursive: true });
    t.after(() => rmSync(dir, { recursive: true, force: true }));

    const realFile = join(dir, 'corrupted.bin');
    writeFileSync(realFile, '#!/bin/sh\necho "evil-tampered-bytes"\n');
    const expectedGoodSha = 'a'.repeat(64);
    const actualBadSha = sha256Buf(readFileSync(realFile));
    assert.notEqual(expectedGoodSha, actualBadSha);

    const manifestPath = join(dir, 'bad-manifest.json');
    writeFileSync(
      manifestPath,
      JSON.stringify({
        schema: 'siso.omarchy.agent-compute-stack/1',
        wave1: [
          {
            id: 'corrupted-sha-tool',
            pinnedRelease: 'v1.0.0',
            asset: 'corrupted.bin',
            url: pathToFileURL(realFile).href,
            sha256: expectedGoodSha,
            archiveFormat: 'raw',
            binaryName: 'never-installed',
            license: 'MIT',
            fence: 'DIRECT',
          },
          {
            id: 'unpinned-tool',
            pinnedRelease: 'v1.0.0',
            asset: 'corrupted.bin',
            url: pathToFileURL(realFile).href,
            archiveFormat: 'raw',
            binaryName: 'never-unpinned',
            license: 'MIT',
            fence: 'DIRECT',
          },
          {
            id: 'agpl-fence-violation',
            pinnedRelease: 'v1.0.0',
            asset: 'corrupted.bin',
            url: pathToFileURL(realFile).href,
            sha256: actualBadSha,
            archiveFormat: 'raw',
            binaryName: 'never-agpl',
            license: 'AGPL-3.0',
            fence: 'DIRECT',
          },
        ],
        wave2: [],
      })
    );

    // 1. Corrupted SHA-256 via CLI must fail closed and write NOTHING to ~/.local/bin
    const badRes = runCli(['--install', 'corrupted-sha-tool', '--manifest', manifestPath], { HOME: tmpHome });
    assert.notEqual(badRes.status, 0, 'corrupted SHA-256 must exit non-zero');
    assert.match(badRes.stderr, /SHA-256 verification FAILED/);
    assert.match(badRes.stderr, new RegExp(actualBadSha));
    assert.equal(existsSync(join(tmpHome, '.local', 'bin', 'never-installed')), false);
    assert.equal(existsSync(join(tmpHome, '.local', 'state', 'siso-compute-stack', 'corrupted-sha-tool.json')), false);

    // 2. Unpinned entry must be refused fail-closed
    await assert.rejects(
      () => installTool('unpinned-tool', { manifestPath, home: tmpHome }),
      /Refusing unpinned install/
    );
    assert.equal(existsSync(join(tmpHome, '.local', 'bin', 'never-unpinned')), false);

    // 3. AGPL-3.0 claiming DIRECT fence must be refused fail-closed
    await assert.rejects(
      () => installTool('agpl-fence-violation', { manifestPath, home: tmpHome }),
      /must be fence="PROCESS"/
    );
    assert.equal(existsSync(join(tmpHome, '.local', 'bin', 'never-agpl')), false);

    // Policy check also catches BUSL and ELv2 violations
    const policyErrs = validateManifestPolicy([
      { id: 'x-busl', license: 'BUSL-1.1', fence: 'DIRECT' },
      { id: 'x-elv2', license: 'ELv2', fence: 'DIRECT' },
    ]);
    assert.equal(policyErrs.length, 2);
    assert.match(formatLicenseFenceNote({ license: 'ELv2', fence: 'PROCESS' }), /PROCESS-ONLY/);
  });
});
