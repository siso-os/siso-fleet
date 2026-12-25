import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, utimesSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';
import { evaluateReadDedupe } from '../hooks/read-dedupe.mjs';

const temps = [];
const makeTemp = () => {
  const dir = mkdtempSync(join(tmpdir(), 'read-dedupe-'));
  temps.push(dir);
  return dir;
};
after(() => {
  for (const d of temps) rmSync(d, { recursive: true, force: true });
});

test('off by default and bypassed by SISO_DIET_RAW=1', () => {
  const dir = makeTemp();
  const target = join(dir, 'sample.ts');
  writeFileSync(target, 'export const x = 1;\n');
  const payload = { session_id: 's-off', tool_name: 'Read', tool_input: { file_path: target } };
  assert.equal(evaluateReadDedupe(payload, { SISO_STATE_HOME: dir }), null);
  assert.equal(evaluateReadDedupe(payload, { SISO_STATE_HOME: dir, SISO_READ_DEDUPE: '1', SISO_DIET_RAW: '1' }), null);
});

test('identical unchanged re-read emits hint; modified file resets and allows fresh read', () => {
  const dir = makeTemp();
  const target = join(dir, 'code.ts');
  writeFileSync(target, 'export const a = 1;\n');
  const env = { SISO_STATE_HOME: dir, SISO_READ_DEDUPE: '1' };
  const payload = { session_id: 's1', tool_name: 'Read', tool_input: { file_path: target, offset: 1, limit: 50 } };

  assert.equal(evaluateReadDedupe(payload, env, 1000)?.action, 'recorded');
  const second = evaluateReadDedupe(payload, env, 2000);
  assert.equal(second?.action, 'hint');
  assert.match(second?.message || '', /unchanged since your earlier read/);

  // Modify file content + mtime -> must NOT dedupe.
  writeFileSync(target, 'export const a = 2;\nexport const b = 3;\n');
  utimesSync(target, new Date(10_000), new Date(10_000));
  const third = evaluateReadDedupe(payload, env, 3000);
  assert.equal(third?.action, 'recorded');
});

test('Write/Edit invalidates seen record and SessionStart compact clears state (S19-060)', () => {
  const dir = makeTemp();
  const target = join(dir, 'mod.ts');
  writeFileSync(target, 'const v = 1;\n');
  const env = { SISO_STATE_HOME: dir, SISO_READ_DEDUPE: '1' };
  const readPayload = { session_id: 's2', tool_name: 'Read', tool_input: { file_path: target } };

  assert.equal(evaluateReadDedupe(readPayload, env, 1000)?.action, 'recorded');
  assert.equal(evaluateReadDedupe({ session_id: 's2', tool_name: 'Edit', tool_input: { file_path: target } }, env, 1500)?.action, 'invalidated');
  assert.equal(evaluateReadDedupe(readPayload, env, 2000)?.action, 'recorded');
  assert.equal(evaluateReadDedupe(readPayload, env, 2500)?.action, 'hint');

  // Compact wipes state so the compacted session is never blinded.
  assert.equal(evaluateReadDedupe({ session_id: 's2', hook_event_name: 'SessionStart', source: 'compact' }, env, 3000)?.action, 'cleared');
  assert.equal(evaluateReadDedupe(readPayload, env, 3500)?.action, 'recorded');
});

test('shadow mode counts hits without emitting hints, and secret paths are skipped', () => {
  const dir = makeTemp();
  const target = join(dir, 'plain.ts');
  const secret = join(dir, '.env.local');
  writeFileSync(target, 'hello\n');
  writeFileSync(secret, 'DUMMY=1\n');
  const shadowEnv = { SISO_STATE_HOME: dir, SISO_READ_DEDUPE: 'shadow' };

  assert.equal(evaluateReadDedupe({ session_id: 's3', tool_name: 'Read', tool_input: { file_path: target } }, shadowEnv, 1000)?.action, 'recorded');
  const hit = evaluateReadDedupe({ session_id: 's3', tool_name: 'Read', tool_input: { file_path: target } }, shadowEnv, 2000);
  assert.equal(hit?.action, 'shadow-hit');
  assert.equal(hit?.dedupeHits, 1);

  assert.equal(evaluateReadDedupe({ session_id: 's3', tool_name: 'Read', tool_input: { file_path: secret } }, { SISO_STATE_HOME: dir, SISO_READ_DEDUPE: '1' }, 3000), null);
});
