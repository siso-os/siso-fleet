// continue-until-accept Stop hook: planted negative controls (node --test).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';

const HOOK = path.join(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'tools', 'autonomy',
  'continue-until-accept.mjs');
const { decide, LOOP_CAP } = await import(HOOK);
const PAUSE = '⛔';

function setup(state) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'cua-'));
  if (state) fs.writeFileSync(path.join(dir, 's1.json'), JSON.stringify(state));
  return dir;
}
const events = (dir) => {
  const f = path.join(dir, 'events.jsonl');
  return fs.existsSync(f) ? fs.readFileSync(f, 'utf8').trim().split('\n').map((l) => JSON.parse(l)) : [];
};
const open = { accept: 'bin/ci-run exits 0', green: false };

test('hook file stays <= 60 lines', () => {
  assert.ok(fs.readFileSync(HOOK, 'utf8').trimEnd().split('\n').length <= 60);
});

test('(a) open ACCEPT + trailing ? without ⛔ -> BLOCKED (no ? escape hatch)', () => {
  const dir = setup(open);
  const out = decide({ session_id: 's1', last_assistant_message: 'Shall I merge it?' }, dir);
  assert.equal(out.decision, 'block');
  assert.match(out.reason, /ACCEPT still open \(1\/3\)/);
});

test('(b) open ACCEPT + ⛔ pause -> ALLOWED', () => {
  const dir = setup(open);
  assert.equal(decide({ session_id: 's1', last_assistant_message: `${PAUSE} 1. paste the token. Ready?` }, dir), null);
  assert.equal(JSON.parse(fs.readFileSync(path.join(dir, 's1.json'), 'utf8')).loops, undefined);
});

test('(c) ACCEPT green -> ALLOWED', () => {
  const dir = setup({ ...open, green: true });
  assert.equal(decide({ session_id: 's1', last_assistant_message: 'Want me to continue?' }, dir), null);
});

test('(d) 3rd loop hit -> writes BLOCKED event and ALLOWS the stop', () => {
  const dir = setup(open);
  const p = { session_id: 's1', last_assistant_message: 'Done for now.' };
  assert.equal(decide(p, dir).decision, 'block');
  assert.equal(decide(p, dir).decision, 'block');
  assert.equal(events(dir).length, 0);
  assert.equal(decide(p, dir), null);
  const ev = events(dir);
  assert.equal(ev.length, 1);
  assert.deepEqual([ev[0].event, ev[0].session_id, ev[0].loops], ['BLOCKED', 's1', LOOP_CAP]);
});

test('opt-in: no state file, empty ACCEPT or bad session id -> ALLOWED', () => {
  assert.equal(decide({ session_id: 's1', last_assistant_message: 'x?' }, setup(null)), null);
  assert.equal(decide({ session_id: 's1', last_assistant_message: 'x?' }, setup({ accept: ' ', green: false })), null);
  assert.equal(decide({ session_id: '../s1', last_assistant_message: 'x?' }, setup(open)), null);
});

test('reads the last reply from a Claude transcript when the payload has none', () => {
  const dir = setup(open);
  const tr = path.join(dir, 't.jsonl');
  const line = (text) => JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text }] } });
  fs.writeFileSync(tr, [line('Merge?'), line(`${PAUSE} 1. sign in`)].join('\n') + '\n');
  assert.equal(decide({ session_id: 's1', transcript_path: tr }, dir), null);
  fs.writeFileSync(tr, [line(`${PAUSE} old`), line('Merge?')].join('\n') + '\n');
  assert.equal(decide({ session_id: 's1', transcript_path: tr }, dir).decision, 'block');
});

test('CLI: blocks via stdout JSON, fails open (exit 0, no output) on garbage input or broken state', () => {
  const dir = setup(open);
  const run = (input) => spawnSync(process.execPath, [HOOK], { input, env: { ...process.env, SISO_ACCEPT_DIR: dir } });
  const r = run(JSON.stringify({ session_id: 's1', last_assistant_message: 'ok?' }));
  assert.equal(r.status, 0);
  assert.equal(JSON.parse(r.stdout.toString()).decision, 'block');
  assert.match(r.stderr.toString(), /DEPRECATED:.*stop-gate\.ts/);
  const g = run('not json');
  assert.deepEqual([g.status, g.stdout.toString()], [0, '']);
  fs.writeFileSync(path.join(dir, 's1.json'), '{broken');
  const b = run(JSON.stringify({ session_id: 's1', last_assistant_message: 'ok?' }));
  assert.deepEqual([b.status, b.stdout.toString()], [0, '']);
});
