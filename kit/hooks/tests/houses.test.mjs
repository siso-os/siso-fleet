// The overlay in force here: the house table hooks/lib/houses.mjs builds from it, the seat hooks and the closing-reply words. The
// cases stand in the overlay beside the table (kit-hooks-cases.json), as both name partners; the public copy has neither, and
// there every list below is empty. safety.test.mjs proves the same walls on a made-up table.
import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { needlessAsk, reason } from '../hooks/ask-check.mjs';
import { fences, objectives, seats } from '../hooks/lib/houses.mjs';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');
const cases = overlay('kit-hooks-cases');
// Sends made by tests never touch the machine's shared send budget or speak as this thread.
delete process.env.T3CODE_THREAD_ID;
process.env.SISO_SEND_GUARD_STATE = join(mkdtempSync(join(tmpdir(), 'send-guard-')), 'sends.jsonl');

function run(relativePath, payload, args = [], environment = {}) {
  return spawnSync(process.execPath, [join(root, relativePath), ...args], {
    input: typeof payload === 'string' ? payload : JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...process.env, ...environment }
  });
}

test('every hook the overlay adds is in the hooks payload, and the public manifest does not name it', () => {
  const extra = overlay('kit-hooks').manifest_hooks ?? [];
  assert.deepEqual(extra.map((hook) => hook.id), cases.manifest_hooks ?? []);
  const ids = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8')).hooks.map((hook) => hook.id);
  for (const hook of extra) {
    assert.ok(existsSync(join(root, hook.file)), hook.file);
    assert.ok(!ids.includes(hook.id), hook.id);
  }
});

test('each house is kept from the others, as the overlay says', () => {
  assert.equal(seats.fallback, 'siso');
  assert.deepEqual(fences.map((fence) => [fence.house, fence.open || []]), cases.fences ?? []);
  for (const { seat, command, refused } of cases.walls ?? []) {
    const { stdout } = run('hooks/merge-guard.mjs', { tool_name: 'Bash', cwd: tmpdir(), tool_input: { command } }, [], { CLAUDE_CONFIG_DIR: seat, CODEX_HOME: '' });
    const said = stdout ? JSON.parse(stdout).hookSpecificOutput.permissionDecisionReason : null;
    if (refused) assert.ok(said?.includes(refused), `${seat}: ${command}: ${said}`); else assert.equal(said, null, `${seat}: ${command}`);
  }
  for (const [by, asked, file] of cases.objectives ?? []) assert.equal(objectives[by].find(([pattern]) => pattern.test(asked))?.[1], file, asked);
});

test('a close is judged by the overlay\'s own names, and the send-back speaks in its words', () => {
  assert.ok(needlessAsk('It is ready. It waits for Alice\'s yes.') || overlay('kit-hooks').ask?.owner, 'with no name to go by, anybody\'s yes counts');
  assert.match(reason('Merge it? $& $1'), /^You are ending your turn on an ask: "Merge it\? \$& \$1"\. /);
  for (const text of cases.asks?.found ?? []) assert.ok(needlessAsk(text), text);
  for (const text of cases.asks?.pass ?? []) assert.equal(needlessAsk(text), null, text);
  for (const words of cases.asks?.says ?? []) assert.ok(reason('x').includes(words), words);
});

test('ask-check sends a turn back once when the overlay cannot be read', () => {
  const dir = mkdtempSync(join(tmpdir(), 'ask-overlay-'));
  writeFileSync(join(dir, 'kit-hooks.json'), '{');
  const end = (more = {}) => run('hooks/ask-check.mjs', { session_id: 'c', last_assistant_message: 'Done.', ...more }, [], { SISO_OVERLAY: dir, SISO_STATE_HOME: dir, CLAUDE_PID: '1' }).stdout;
  assert.match(JSON.parse(end()).reason, /could not be checked: the private overlay .* is not a JSON object/);
  assert.equal(end({ stop_hook_active: true }), '');
});

test('the manifest starts the hooks it should', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  assert.deepEqual(manifest.profiles.claude.events.PreToolUse.map(e => e.hook),
    ['diet-router', 'merge-guard', 'model-guard', 'model-guard', 'subagent-no-ask', 'watch-guard', 'watch-guard', 'session-guard']);
  assert.deepEqual(manifest.profiles.codex.events.PreToolUse.map(e => e.hook), ['diet-router', 'subagent-no-ask', 'watch-guard']);
  assert.deepEqual(manifest.profiles.antigravity.events.PreToolUse.map(e => e.hook),
    ['diet-router', 'subagent-no-ask', 'model-guard', 'watch-guard']);
  assert.deepEqual(Object.keys(manifest.profiles.antigravity.events), ['SessionStart', 'PreInvocation', 'PreToolUse', 'Stop']);
  assert.deepEqual(manifest.profiles.antigravity.events.Stop.map(e => [e.hook, e.args]), [['ask-check', ['--agy']], ['end-check', ['--agy']]]);
  assert.deepEqual(manifest.profiles.claude.events.Stop.map(e => e.hook), ['ask-check']);
  assert.deepEqual(manifest.profiles.codex.events.Stop.map(e => e.hook), ['end-check']);
  assert.deepEqual(manifest.profiles.antigravity.events.SessionStart.map(e => [e.hook, e.args, e.matcher]), [['lead-memory', ['--agy'], undefined]]);
  assert.deepEqual(manifest.profiles.antigravity.events.PreInvocation.map(e => [e.hook, e.args, e.matcher]), [['lead-memory', ['--agy'], undefined], ['diet-router', ['--agy-drain'], undefined]]);
  assert.ok(!manifest.profiles.claude.events.PostToolUse);
  assert.ok(!manifest.profiles.codex.events.PostToolUse);
  assert.deepEqual(manifest.opt_in.ids, []);
});
