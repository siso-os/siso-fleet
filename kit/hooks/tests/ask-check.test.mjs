import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { needlessAsk, score } from '../hooks/ask-check.mjs';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');

function seat(t) {
  const home = mkdtempSync(join(tmpdir(), 'ask-check-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  symlinkSync(join(root, 'hooks'), join(home, 'hooks')); // a seat starts every hook through a link
  const end = (input, ...args) => {
    const r = spawnSync(process.execPath, [join(home, 'hooks/ask-check.mjs'), ...args],
      { input: typeof input === 'string' ? input : JSON.stringify(input), encoding: 'utf8', env: { ...process.env, SISO_STATE_HOME: home, CLAUDE_PID: '1' } });
    assert.equal(r.status, 0, r.stderr);
    return r.stdout.trim();
  };
  const rows = () => (existsSync(join(home, 'ask-check.jsonl')) ? readFileSync(join(home, 'ask-check.jsonl'), 'utf8').trim().split('\n').map(JSON.parse) : []);
  return { home, end, rows };
}
const claude = (text, more = {}) => ({ hook_event_name: 'Stop', session_id: 'c1', stop_hook_active: false, last_assistant_message: text, ...more });

test('real closes that asked for what could be undone are found', () => {
  for (const text of [
    'Both fixes are ready.\n\nWant me to kick off **#1** (the pre-filter spike), **#2** (the bake-off), or both?',
    'Say the word if you want me to monitor and merge the 4 PRs on green, or kick off Wave 2 right after `#521` lands.',
    'Checks are green.\n\nShould I merge it?',
    'Turning them back on needs your say-so.',
    '**Your call:** the 8 GiB machine or the 16 GiB one. I would take 16.',
    `#854 is green. It waits for ${overlay('kit-hooks').ask?.owner ?? 'Alice'}'s yes in the morning.`,
    'Tell me which of those you want me to execute right now.',
    'It is ready. Reply **"go P0+P1"** and I port both.'
  ]) assert.ok(needlessAsk(text), text);
});

test('what is his alone, a plain report, and a question inside the work pass', () => {
  for (const text of [
    'GitHub Team would close that gap. It costs $4 a month, so it is your call.',
    'The reply to Sam is drafted. Say "send it" and I will send it to him on WhatsApp.',
    'Turning the strict gate on for LIVE needs your go-ahead.',
    'Shall I delete the only copy on the old disk for good?',
    'The key is in your Google account. Let me know when you have signed in.',
    'Merged as `ae669c0`, on DEV since 04:10Z. Undo: revert that commit.',
    'The answer `want me to merge it?` is logged as `waiting on you` in 6 rows.',
    'Of 22 cases 16 say `still open`, and the live reply `3EB0` made a real row.',
    'He wrote "should I merge the four of them now?" and the owner answered in the thread.',
    'I asked myself whether we should cache it, measured, and it is not worth it. Done.',
    '```\nWant me to continue?\n```\nThat prompt is gone from the installer.',
    ''
  ]) assert.equal(needlessAsk(text), null, text);
});

test('the turn is sent back once with his words, and the next close is scored', (t) => {
  const { end, rows } = seat(t);
  const said = JSON.parse(end(claude('All green. Want me to merge it?')));
  assert.equal(said.decision, 'block');
  assert.match(said.reason, /"Want me to merge it\?"/);
  assert.match(said.reason, /already given you permission/);
  assert.equal(end(claude('All green. Want me to merge it?', { stop_hook_active: true })), '');
  assert.equal(end(claude('Merged.', { stop_hook_active: true })), '', 'a second later close adds nothing');
  assert.deepEqual(rows().map((r) => r.ask ?? r.still), ['Want me to merge it?', 'Want me to merge it?']);
  assert.match(score(rows()), /^ask-check: 1 closing replies sent back since \d{4}-\d\d-\d\d; 1 came back, and 0 of those no longer asked\.$/);
});

test('Antigravity: the reply is read from the transcript, and an unfinished turn is left alone', (t) => {
  const { home, end, rows } = seat(t);
  const transcriptPath = join(home, 'transcript.jsonl');
  writeFileSync(transcriptPath, ['{"source":"MODEL","type":"PLANNER_RESPONSE","content":"Should I merge it?"}',
    '{"source":"MODEL","type":"GENERIC","content":"Command exited with code 0."}', ''].join('\n'));
  const stop = { executionNum: 0, terminationReason: 'NO_TOOL_CALL', fullyIdle: true, conversationId: 'a1', transcriptPath };
  assert.equal(JSON.parse(end(stop, '--agy')).decision, 'continue');
  for (const more of [{ fullyIdle: false }, { terminationReason: 'ERROR' }, { executionNum: 1 }]) assert.equal(end({ ...stop, ...more }, '--agy'), '{}');
  assert.equal(rows()[0].host, 'antigravity');
});

test('input it cannot read ends the turn', (t) => {
  const { end } = seat(t);
  for (const input of ['', 'not json', 'null', '{}']) { assert.equal(end(input), ''); assert.equal(end(input, '--agy'), '{}'); }
});
