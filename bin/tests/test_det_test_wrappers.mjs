import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const BIN_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const WRAPPERS = ['siso-ui', 'siso-ui-fuzz', 'siso-api-fuzz', 'siso-tools-doctor', 'siso-formal'];
const REF = 'cdada4632b8f139c07bcdd926f305ee7ce67a748';

function writeStub(root, rel, tag) {
  const full = join(root, rel);
  mkdirSync(dirname(full), { recursive: true });
  writeFileSync(full, `console.log(${JSON.stringify(`${tag}:${rel}`)});\n`);
}

function populateBedrock(root, tag, { withSmoke = true } = {}) {
  writeStub(root, 'packages/ui-verify/siso-ui.ts', tag);
  writeStub(root, 'packages/ui-verify/ui-gate.ts', tag);
  writeStub(root, 'packages/shadow/api-parity-gate.ts', tag);
  writeStub(root, 'packages/kit/toolchain.ts', tag);
  if (withSmoke) writeStub(root, 'packages/ui-verify/smoke.ts', tag);
}

function runWrapper(name, cwd, env) {
  return spawnSync('sh', [join(BIN_DIR, name), '--probe'], {
    cwd,
    env: { PATH: process.env.PATH || '/usr/bin:/bin', SISO_NODE: process.execPath, ...env },
    encoding: 'utf8',
  });
}

test('deterministic-testing wrappers pass sh -n syntax check', () => {
  for (const name of WRAPPERS) {
    const res = spawnSync('sh', ['-n', join(BIN_DIR, name)], { encoding: 'utf8' });
    assert.equal(res.status, 0, `${name}: ${res.stderr}`);
  }
});

test('non-ui wrappers require only their own entrypoint and work on Bedrock without smoke.ts', () => {
  const root = mkdtempSync(join(tmpdir(), 'det-wrappers-nosmoke-'));
  try {
    const repo = join(root, 'repo');
    const home = join(root, 'home');
    const store = join(root, 'store');
    const pinned = join(store, REF);
    mkdirSync(repo, { recursive: true });
    mkdirSync(home, { recursive: true });
    writeFileSync(join(repo, 'kit.lock'), JSON.stringify({ kitVersion: '2.18.0', bedrockRef: REF }));
    populateBedrock(pinned, 'pinned-218', { withSmoke: false });

    const env = { HOME: home, SISO_KIT_STORE: store };
    for (const [name, entry] of [
      ['siso-ui-fuzz', 'packages/ui-verify/ui-gate.ts'],
      ['siso-api-fuzz', 'packages/shadow/api-parity-gate.ts'],
      ['siso-tools-doctor', 'packages/kit/toolchain.ts'],
    ]) {
      const res = runWrapper(name, repo, env);
      assert.equal(res.status, 0, `${name} failed: ${res.stderr}`);
      assert.equal(res.stdout.trim(), `pinned-218:${entry}`);
    }

    // siso-ui genuinely depends on smoke.ts and must fail closed naming the missing req + kit.lock ref.
    const uiRes = runWrapper('siso-ui', repo, env);
    assert.equal(uiRes.status, 2);
    assert.match(uiRes.stderr, /packages\/ui-verify\/smoke\.ts/);
    assert.match(uiRes.stderr, new RegExp(REF));
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('wrappers prefer pinned kit.lock cache over an unpinned ~/Projects/siso-ecosystem checkout', () => {
  const root = mkdtempSync(join(tmpdir(), 'det-wrappers-pinned-'));
  try {
    const repo = join(root, 'repo');
    const home = join(root, 'home');
    const store = join(root, 'store');
    const pinned = join(store, REF);
    const unpinned = join(home, 'Projects', 'siso-ecosystem');
    mkdirSync(repo, { recursive: true });
    writeFileSync(join(repo, 'kit.lock'), JSON.stringify({ kitVersion: '2.28.0', bedrockRef: REF }));
    populateBedrock(pinned, 'pinned-228', { withSmoke: true });
    populateBedrock(unpinned, 'unpinned-home', { withSmoke: true });

    const env = { HOME: home, SISO_KIT_STORE: store };
    for (const [name, entry] of [
      ['siso-ui', 'packages/ui-verify/siso-ui.ts'],
      ['siso-ui-fuzz', 'packages/ui-verify/ui-gate.ts'],
      ['siso-api-fuzz', 'packages/shadow/api-parity-gate.ts'],
      ['siso-tools-doctor', 'packages/kit/toolchain.ts'],
    ]) {
      const res = runWrapper(name, repo, env);
      assert.equal(res.status, 0, `${name} failed: ${res.stderr}`);
      assert.equal(res.stdout.trim(), `pinned-228:${entry}`, `${name} must select pinned store over unpinned home`);
    }
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('clean machine with kit.lock and no hydrated Bedrock fails closed naming the pinned ref and cache path', () => {
  const root = mkdtempSync(join(tmpdir(), 'det-wrappers-missing-'));
  try {
    const repo = join(root, 'repo');
    const home = join(root, 'home');
    const store = join(root, 'empty-store');
    mkdirSync(repo, { recursive: true });
    mkdirSync(home, { recursive: true });
    mkdirSync(store, { recursive: true });
    writeFileSync(join(repo, 'kit.lock'), JSON.stringify({ kitVersion: '2.28.0', bedrockRef: REF }));

    const env = { HOME: home, SISO_KIT_STORE: store };
    for (const name of ['siso-ui', 'siso-ui-fuzz', 'siso-api-fuzz', 'siso-tools-doctor']) {
      const res = runWrapper(name, repo, env);
      assert.equal(res.status, 2, `${name} must exit 2 when Bedrock is absent`);
      assert.match(res.stderr, new RegExp(REF), `${name} stderr must name pinned bedrockRef`);
      assert.match(res.stderr, new RegExp(`\\.cache/siso-kit/${REF}`), `${name} stderr must name cache hydration path`);
    }
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
});

test('outside any repo, a wrapper uses the current clone (siso-os-ecosystem) before the retired one', () => {
  const home = mkdtempSync(join(tmpdir(), 'det-wrappers-clone-'));
  try {
    populateBedrock(join(home, 'Projects/siso-ecosystem'), 'retired');
    populateBedrock(join(home, 'Projects/siso-os-ecosystem'), 'current');
    for (const name of ['siso-ui', 'siso-ui-fuzz', 'siso-api-fuzz', 'siso-tools-doctor']) {
      const res = runWrapper(name, home, { HOME: home, SISO_KIT_STORE: join(home, 'none') });
      assert.equal(res.status, 0, `${name}: ${res.stderr}`);
      assert.match(res.stdout, /^current:/, name);
    }
  } finally {
    rmSync(home, { recursive: true, force: true });
  }
});
