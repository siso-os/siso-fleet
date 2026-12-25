import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { LINES } from '../hooks/session-guard.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const HOOK = join(HERE, '..', 'hooks', 'session-guard.mjs');
const OS = join(HERE, '..', '..', '..');

function chat(t) {
  const dir = mkdtempSync(join(tmpdir(), 'session-guard-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const transcript_path = join(dir, 'chat.jsonl');
  return (used, { env = {}, ...input } = {}) => {
    writeFileSync(transcript_path, JSON.stringify({ type: 'assistant', message: { model: 'claude-opus-5-6', usage: { cache_read_input_tokens: used } } }) + '\n');
    const said = execFileSync(process.execPath, [HOOK], { encoding: 'utf8', input: JSON.stringify({ session_id: 's', transcript_path, ...input }),
      env: { ...process.env, SISO_STATE_HOME: dir, SISO_SESSION_GUARD: '', SISO_SESSION_GUARD_BIN: join(OS, 'bin/siso-session-guard'), ...env } });
    return said && JSON.parse(said).hookSpecificOutput;
  };
}

test('one line of advice at each context line, and again after the chat was compacted', (t) => {
  const call = chat(t);
  assert.equal(call(99_000), '');
  const first = call(101_000);
  assert.equal(first.hookEventName, 'PreToolUse');
  assert.equal(first.permissionDecision, undefined);
  assert.match(first.additionalContext, /carries 101k tokens.*At the next natural break.*siso-chain relay-pack --goal/);
  assert.equal(call(110_000), '');
  assert.match(call(125_000).additionalContext, /Finish the step you are on/);
  assert.equal(call(190_000), '');
  assert.equal(call(30_000), '');
  assert.match(call(100_000).additionalContext, /carries 100k/);
});

test('silent when switched off, in a helper, and when anything is missing or broken', (t) => {
  const call = chat(t);
  assert.equal(call(150_000, { env: { SISO_SESSION_GUARD: '0' } }), '');
  assert.equal(call(150_000, { agent_id: 'a1' }), '');
  assert.equal(call(150_000, { transcript_path: '/nonexistent' }), '');
  assert.equal(call(150_000, { env: { SISO_SESSION_GUARD_BIN: '/nonexistent' } }), '');
  assert.equal(execFileSync(process.execPath, [HOOK], { input: '{broken', encoding: 'utf8' }), '');
});

test('the two lines are the ones siso-session-guard draws', () => {
  const [, high, very] = readFileSync(join(OS, 'tools/control_plane/session_guard.py'), 'utf8').match(/^HIGH_CTX, VERY_HIGH_CTX = ([\d_]+), ([\d_]+)$/m);
  assert.deepEqual(LINES, [high, very].map((n) => Number(n.replaceAll('_', ''))));
});
