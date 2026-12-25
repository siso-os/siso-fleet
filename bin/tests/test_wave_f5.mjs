import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, rmSync, writeFileSync, readdirSync, symlinkSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { generateKeyPairSync } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { analyze } from '../../tools/autonomy/pilot-stop-hook.mjs';
import { observe } from '../../tools/autonomy/forge-observe.mjs';
import { signReceipt, verifyReceipt, witnessOf } from '../../tools/control_plane/prove-sign.mjs';

test('strict A2 boundary and incomplete reviews', () => {
  const blocks = (n) =>
    Array.from({ length: n }, (_, i) => JSON.stringify({ decision: 'block', false_block: i === 0 })).join(
      '\n',
    );
  assert.equal(analyze(blocks(20)).belowFivePercent, false);
  assert.equal(analyze(blocks(21)).belowFivePercent, true);
  assert.equal(analyze(blocks(21) + '\n{"decision":"block"}').belowFivePercent, null);
  assert.equal(analyze('{"decision":"allow"}').rate, null);
});
test('only selected seat writes minimal events and preserves loop cap', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'pilot-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  writeFileSync(join(dir, 'one.json'), '{"accept":"private objective"}');
  const run = (...args) =>
    spawnSync(
      process.execPath,
      [fileURLToPath(new URL('../../tools/autonomy/pilot-stop-hook.mjs', import.meta.url)), ...args],
      {
        encoding: 'utf8',
        input: '{"session_id":"one"}',
        env: { SISO_PILOT_SEAT: 'test', SISO_ACCEPT_DIR: dir },
      },
    ).stdout;
  run();
  run('--enable-seat', 'other');
  assert.deepEqual(readdirSync(dir), ['one.json']);
  const stop = () => run('--enable-seat', 'test');
  assert.equal(JSON.parse(stop()).decision, 'block');
  stop();
  assert.equal(stop(), '');
  const text = readFileSync(join(dir, 'pilot.jsonl'), 'utf8');
  assert.equal(analyze(text).blocks, 2);
  assert.doesNotMatch(text, /private objective|session_id/);
});
test('forge excludes stale, future and malformed records, emits only counts', async () => {
  const now = Date.UTC(2026, 0, 20);
  const row = (days, arg) =>
    JSON.stringify({ at: new Date(now - days * 86400000).toISOString(), command: 'tool check ' + arg });
  assert.deepEqual(
    await observe([row(0, 'private'), row(13, 'else'), row(14, 'old'), row(-1, 'future'), 'invalid'], now),
    { scanned: 2, candidates: 1, repeats: [2] },
  );
});
test('forge never executes command input', async () => {
  assert.deepEqual(await observe(['{"at":"2026-01-01","command":"exit 1"}'], Date.UTC(2026, 0, 1)), {
    scanned: 1,
    candidates: 0,
    repeats: [],
  });
});
const r = {
  schema: 'siso.proof/3',
  feature: 'sample',
  verifier: ['node'],
  tree: { sha256: 'abc', files: 1 },
  runs: [],
  planted: [],
  node: '22',
};
test('matches Teeth witnessOf reference vector', () => {
  assert.equal(witnessOf(r), '0df13408016575ebba8daa91962e522888bb8cc459dbbddaa352989d73ff7c2a');
});
test('signature survives key reordering but fails tamper, stale witness and wrong key', () => {
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const signed = signReceipt(r, privateKey);
  assert.ok(verifyReceipt({ ...signed, tree: { files: 1, sha256: 'abc' } }, publicKey));
  assert.equal(verifyReceipt({ ...signed, runs: [{}] }, publicKey), false);
  assert.equal(verifyReceipt({ ...signed, ed25519: signed.ed25519 + '?' }, publicKey), false);
  assert.equal(verifyReceipt(signed, generateKeyPairSync('ed25519').publicKey), false);
  assert.throws(() => signReceipt({ ...signed, node: '23' }, privateKey));
});
test('CLI entry guards run through a symlink and all use import.meta.main', (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'guard-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  symlinkSync(fileURLToPath(new URL('../../bin/siso-mcp-gateway.mjs', import.meta.url)), join(dir, 'gw.mjs'));
  assert.match(spawnSync(process.execPath, [join(dir, 'gw.mjs'), '--help'], { encoding: 'utf8' }).stdout, /^usage: /);
  const root = fileURLToPath(new URL('../../', import.meta.url));
  const mjs = ['bin', 'tools'].flatMap((d) => readdirSync(root + d, { recursive: true }).map((f) => join(d, f)));
  const bad = mjs.filter((f) => f.endsWith('.mjs') && /argv\[1\].*import\.meta\.url|import\.meta\.url.*argv\[1\]/.test(readFileSync(root + f, 'utf8')));
  assert.deepEqual(bad, [], 'use if (import.meta.main): Node >= 22.18, symlink-safe, false on import');
});
