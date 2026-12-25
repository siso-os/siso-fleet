import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, closeSync, copyFileSync, cpSync, existsSync, mkdirSync, mkdtempSync, openSync, readFileSync, rmSync, symlinkSync, truncateSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');
// Sends made by tests never touch the machine's shared send budget or speak as this thread.
delete process.env.T3CODE_THREAD_ID;
process.env.SISO_SEND_GUARD_STATE = join(mkdtempSync(join(tmpdir(), 'send-guard-')), 'sends.jsonl');
// The move guard runs only where can-move exists; tests other than its own never reach this machine's copy.
process.env.SISO_CAN_MOVE = join(tmpdir(), 'no-can-move-here');
// The state wall runs gitleaks on a commit; tests other than its own use none, so a machine's gitleaks never decides.
process.env.SISO_GITLEAKS = join(tmpdir(), 'no-gitleaks-here');
// The heavy rule only applies where a `heavy` command is on PATH (the Macs); give the build tests a fake one.
const fakeHeavyDir = mkdtempSync(join(tmpdir(), 'fake-heavy-'));
writeFileSync(join(fakeHeavyDir, 'heavy'), '#!/bin/sh\nexec "$@"\n');
chmodSync(join(fakeHeavyDir, 'heavy'), 0o755);
const withHeavy = { PATH: `${fakeHeavyDir}:${process.env.PATH}` };
const withoutHeavy = { PATH: (process.env.PATH || '').split(':').filter((dir) => dir && !existsSync(join(dir, 'heavy'))).join(':') };

function run(relativePath, payload, args = [], environment = {}) {
  return runIn(root, relativePath, payload, args, environment);
}

function runIn(base, relativePath, payload, args = [], environment = {}) {
  return spawnSync(process.execPath, [join(base, relativePath), ...args], {
    input: typeof payload === 'string' ? payload : JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...process.env, ...environment }
  });
}

test('every hook fails open on malformed input', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  for (const hook of [...manifest.hooks, ...(overlay('kit-hooks').manifest_hooks ?? [])]) {
    const result = run(hook.file, '{broken');
    assert.equal(result.status, 0, hook.id);
  }
});

test('lead-memory gives a registered lead its memory and open record rows, and nothing to anyone else', () => {
  const dir = mkdtempSync(join(tmpdir(), 'siso-lead-memory-'));
  writeFileSync(join(dir, 'MEMORY.md'), '# Goal\nAlice: "keep the shop open"\n');
  writeFileSync(join(dir, 'TASKS.md'), '# Record\n| # | Task | Who | Status | Evidence |\n|---|---|---|---|---|\n'
    + '| 1 | Fix sign-in | mcp:launch:abc | doing | |\n| 2 | Old work | me | done | #12 merged |\n');
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Test lead', thread: 'lead-1',
    memory: [join(dir, 'MEMORY.md'), join(dir, 'GONE.md')], record: join(dir, 'TASKS.md') }] }));
  const lead = run('hooks/lead-memory.mjs', { source: 'compact' }, [], { T3CODE_THREAD_ID: 'lead-1', SISO_LEADS_FILE: registry });
  assert.equal(lead.status, 0);
  const context = JSON.parse(lead.stdout).hookSpecificOutput.additionalContext;
  assert.match(context, /You are Test lead/);
  assert.match(context, /keep the shop open/);
  assert.match(context, /GONE\.md is missing/);
  assert.match(context, /Fix sign-in/);
  assert.doesNotMatch(context, /Old work/);
  const other = run('hooks/lead-memory.mjs', { source: 'compact' }, [], { T3CODE_THREAD_ID: 'someone-else', SISO_LEADS_FILE: registry });
  assert.equal(other.status, 0);
  assert.equal(other.stdout, '');
  const none = run('hooks/lead-memory.mjs', { source: 'startup' }, [], { T3CODE_THREAD_ID: 'lead-1', SISO_LEADS_FILE: join(dir, 'missing.json') });
  assert.equal(none.status, 0);
  assert.equal(none.stdout, '');
});

test('lead-memory skips ad-hoc threads and injects workspace OBJECTIVES.md + open rows only for standing leads', () => {
  const ws = mkdtempSync(join(tmpdir(), 'siso-objectives-'));
  const nested = join(ws, 'apps', 'api');
  mkdirSync(nested, { recursive: true });
  writeFileSync(join(ws, 'OBJECTIVES.md'), '# Objectives\nLIVE IS FROZEN\n');
  const anon = run('hooks/lead-memory.mjs', { source: 'startup', cwd: nested }, [], { T3CODE_THREAD_ID: '' });
  assert.equal(anon.status, 0);
  assert.equal(anon.stdout, '');

  const combined = join(ws, 'LEAD.md');
  writeFileSync(combined, `# Lead\n${'x'.repeat(7500)}\n## Record\n| # | Task | Who | Status | Evidence |\n|---|---|---|---|---|\n`
    + '| 1 | Done item | me | done | ok |\n| 2 | Open item past 7k | me | doing | |\n');
  const registry = join(ws, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Combined lead', thread: 'lead-combo', memory: [combined], record: combined }] }));
  const combo = run('hooks/lead-memory.mjs', { source: 'compact', cwd: nested }, [], { T3CODE_THREAD_ID: 'lead-combo', SISO_LEADS_FILE: registry });
  assert.equal(combo.status, 0);
  const comboCtx = JSON.parse(combo.stdout).hookSpecificOutput.additionalContext;
  assert.match(comboCtx, /House Objectives:/);
  assert.match(comboCtx, /LIVE IS FROZEN/);
  assert.match(comboCtx, /profile\/owner\.md/);
  assert.match(comboCtx, /Open item past 7k/);
  assert.doesNotMatch(comboCtx, /Done item/);
});

test('standing teams (DECISIONS 118): a member gets its record back after a compaction', () => {
  const dir = mkdtempSync(join(tmpdir(), 'siso-team-'));
  writeFileSync(join(dir, 'ship.md'), '# Ship\nGoal: "trunk green"\n| # | Task | Who | Status | Evidence |\n|---|---|---|---|---|\n| 1 | Land #9 | me | doing | |\n');
  const team = join(dir, 'TEAM.md');
  writeFileSync(team, ['# Team', '', '| Persona | Domain | Thread | Model | Record | Since |', '|---|---|---|---|---|---|',
    '| (lead) | plans the team | lead-t | opus | ~/nowhere.md | 4 Dec |',
    `| Forge | ship: trunk green | \`member-1\` | opus | ${join(dir, 'ship.md')} | 4 Dec |`,
    `| Ghost | none yet | member-2 | opus | ${join(dir, 'gone.md')} | 4 Dec |`,
    '| Juno | rewrite | (not started) | opus | x.md | planned |', ''].join('\n'));
  const env = { SISO_LEADS_FILE: join(dir, 'no-fleet.json'), SISO_TEAM_FILES: `${join(dir, 'missing.md')}:${team}` };
  const memory = (thread) => run('hooks/lead-memory.mjs', { source: 'compact' }, [], { ...env, T3CODE_THREAD_ID: thread });
  const got = memory('member-1');
  assert.equal(got.status, 0);
  const context = JSON.parse(got.stdout).hookSpecificOutput.additionalContext;
  assert.match(context, /You are Forge, a standing member .* on compact/);
  assert.match(context, /Your lead: lead-t\./);
  assert.match(context, /trunk green/);
  assert.match(context, /Land #9/);
  assert.match(JSON.parse(memory('member-2').stdout).hookSpecificOutput.additionalContext, /gone\.md is missing/);
  assert.equal(memory('(not started)').stdout, '');
  assert.equal(memory('stranger').stdout, '');
});


// diet-router: Claude's one wired PreToolUse hook (13 Dec). siso-diet-hook is another repo's binary, so every way it
// can fail must leave the call unchanged: no output, exit 0 (Claude Code blocks only on exit 2 or a deny).
const dietDir = mkdtempSync(join(tmpdir(), 'diet-router-'));
const fakeBin = (name, body) => {
  const path = join(dietDir, name);
  writeFileSync(path, `#!/bin/sh\ncat >/dev/null\n${body}\n`);
  chmodSync(path, 0o755);
  return path;
};
const quietPass = fakeBin('quiet-pass', 'exit 0');
const testCall = { tool_name: 'Bash', tool_input: { command: 'pytest -q tests', description: 'tests' } };
const allow = (updatedInput) => JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse',
  permissionDecision: 'allow', permissionDecisionReason: 'siso-diet', updatedInput } });
const diet = (binary, payload = testCall, environment = {}) => run('hooks/diet-router.mjs', payload, [],
  { SISO_DIET_HOOK: binary, ...environment });

const grepCall = { tool_name: 'Grep', tool_input: { pattern: 'checkedRewrite' } };

test('Claude registers diet-router for Bash, Read and Grep', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const router = manifest.profiles.claude.events.PreToolUse.find(entry => entry.hook === 'diet-router');
  assert.equal(router.matcher, '^(Bash|Read|Grep)$');
});

test('diet-router forwards Grep symbol hints without permission decisions', () => {
  const hint = { hookSpecificOutput: { hookEventName: 'PreToolUse', additionalContext: 'Try siso-codegraph for checkedRewrite' } };
  const result = diet(fakeBin('grep-hint', `printf '%s' '${JSON.stringify(hint)}'`), grepCall);
  assert.equal(result.status, 0);
  assert.deepEqual(JSON.parse(result.stdout), hint);
});

test('diet-router fails open on Grep rewrites and denials', () => {
  const deny = JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny' } });
  for (const [name, output, payload] of [
    ['grep-deny', deny, grepCall],
    ['grep-rewrite', allow({ pattern: 'other' }), grepCall],
    // Even an otherwise valid Bash rewrite must be rejected for Grep.
    ['grep-command', allow({ ...testCall.tool_input, command: `${quietPass} -- pytest -q tests` }),
      { ...testCall, tool_name: 'Grep' }]
  ]) {
    const result = diet(fakeBin(name, `printf '%s' '${output}'`), payload);
    assert.equal(result.status, 0, name);
    assert.equal(result.stdout, '', name);
  }
});

test('diet-router fails open: missing, crashing, blocking-exit, slow or garbage diet hook leaves the call unchanged', () => {
  const emptyHome = mkdtempSync(join(tmpdir(), 'diet-home-'));
  const cases = {
    missing: diet(join(dietDir, 'not-there')),
    'missing, found nowhere': run('hooks/diet-router.mjs', testCall, [], { SISO_DIET_HOOK: '', HOME: emptyHome, PATH: '/usr/bin:/bin' }),
    crash: diet(fakeBin('crash', 'echo Traceback >&2; exit 1')),
    'exit 2 (a block if wired raw)': diet(fakeBin('exit2', "echo '{\"decision\":\"block\"}'; exit 2")),
    signal: diet(fakeBin('killed', 'kill -9 $$')),
    garbage: diet(fakeBin('garbage', "printf 'not json'")),
    deny: diet(fakeBin('deny', `printf '%s' '${JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: 'x' } })}'`)),
    ask: diet(fakeBin('ask', `printf '%s' '${JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'ask' } })}'`)),
    'block and stop': diet(fakeBin('stop', `printf '%s' '${JSON.stringify({ decision: 'block', continue: false, stopReason: 'x' })}'`)),
    'rewrite to a missing wrapper': diet(fakeBin('nowrap', `printf '%s' '${allow({ command: `${join(dietDir, 'gone')} -- pytest -q tests`, description: 'tests' })}'`)),
    'rewrite to another command': diet(fakeBin('swap', `printf '%s' '${allow({ command: `${quietPass} -- rm -rf build`, description: 'tests' })}'`)),
    'rewrite that drops a key': diet(fakeBin('drop', `printf '%s' '${allow({ command: `${quietPass} -- pytest -q tests` })}'`)),
    'rewrite of a Read': diet(fakeBin('readrw', `printf '%s' '${allow({ command: `${quietPass} -- x` })}'`), { tool_name: 'Read', tool_input: { file_path: '/x' } })
  };
  for (const [name, result] of Object.entries(cases)) {
    assert.equal(result.status, 0, name);
    assert.equal(result.stdout, '', name);
  }
});

test('diet-router fails open when the diet hook hangs, inside the hook timeout', () => {
  const started = Date.now();
  const result = diet(fakeBin('slow', 'exec sleep 30'), testCall, { SISO_DIET_ROUTER_TIMEOUT_MS: '300' });
  assert.equal(result.status, 0);
  assert.equal(result.stdout, '');
  assert.ok(Date.now() - started < 5000, `took ${Date.now() - started} ms; the manifest timeout is 5 s`);
});

test('diet-router passes on a checked quiet-pass rewrite and a read hint, nothing else', () => {
  const rewrite = { command: `${quietPass} -- pytest -q tests`, description: 'tests' };
  const out = JSON.parse(diet(fakeBin('good', `printf '%s' '${allow(rewrite)}'`)).stdout);
  assert.deepEqual(out.hookSpecificOutput.updatedInput, rewrite);
  assert.equal(out.hookSpecificOutput.permissionDecision, 'allow');
  const hint = JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', additionalContext: 'slice it' }, decision: 'block' });
  const read = JSON.parse(diet(fakeBin('hint', `printf '%s' '${hint}'`), { tool_name: 'Read', tool_input: { file_path: '/x' } }).stdout);
  assert.deepEqual(read, { hookSpecificOutput: { hookEventName: 'PreToolUse', additionalContext: 'slice it' } });
});

test('diet-router against the installed siso-diet-hook, where one is installed', (t) => {
  const installed = join(process.env.HOME || '', '.local', 'bin', 'siso-diet-hook');
  try { readFileSync(installed); } catch { t.skip('no siso-diet-hook installed here'); return; }
  const env = { SISO_DIET_HOOK: '' };
  for (const payload of ['{broken', { tool_name: 'Bash', tool_input: null }, { tool_name: 'Bash', tool_input: { command: 'echo hi > /tmp/x' } }]) {
    const result = run('hooks/diet-router.mjs', payload, [], env);
    assert.equal(result.status, 0);
    assert.equal(result.stdout, '');
  }
  const read = run('hooks/diet-router.mjs', { tool_name: 'Bash', tool_input: { command: 'git status | head' } }, [], env);
  assert.equal(read.status, 0);
  if (read.stdout) assert.match(JSON.parse(read.stdout).hookSpecificOutput.updatedInput.command, /\/siso-spill run --label [\w.-]+ --sh 'git status \| head'$/);
  const cdRead = run('hooks/diet-router.mjs', { tool_name: 'Bash', tool_input: { command: 'cd /tmp && rg foo' } }, [], env);
  assert.equal(cdRead.status, 0);
  if (cdRead.stdout) assert.match(JSON.parse(cdRead.stdout).hookSpecificOutput.updatedInput.command, /^cd \/tmp && \S+\/siso-spill run --label rg --sh 'rg foo'$/);
  const cdTest = run('hooks/diet-router.mjs', { tool_name: 'Bash', tool_input: { command: 'cd /tmp && npm test' } }, [], env);
  assert.equal(cdTest.status, 0);
  if (cdTest.stdout) assert.match(JSON.parse(cdTest.stdout).hookSpecificOutput.updatedInput.command, /^cd \/tmp && \S+\/quiet-pass -- npm test$/);
  const routed = run('hooks/diet-router.mjs', testCall, [], env);
  assert.equal(routed.status, 0);
  if (routed.stdout) assert.match(JSON.parse(routed.stdout).hookSpecificOutput.updatedInput.command, / -- pytest -q tests$/);
});

test('diet-router passes a siso-spill rewrite only when the quoted command is the original, word for word', () => {
  const spill = fakeBin('siso-spill', 'exit 0');
  const command = "grep -n 'it'\\''s' /etc/hosts | head -3";
  const quoted = `'${command.replaceAll("'", `'"'"'`)}'`;
  const call = { tool_name: 'Bash', tool_input: { command, description: 'read' } };
  const spilled = (rewritten, name) => diet(fakeBin(name, `printf '%s' '${allow({ command: rewritten, description: 'read' }).replaceAll("'", `'"'"'`)}'`), call);
  const good = spilled(`${spill} run --label grep --sh ${quoted}`, 'spill-good');
  assert.equal(JSON.parse(good.stdout).hookSpecificOutput.updatedInput.command, `${spill} run --label grep --sh ${quoted}`);
  for (const [name, rewritten] of Object.entries({
    'spill-other': `${spill} run --label grep --sh 'rm -rf /tmp/x'`,
    'spill-unquoted': `${spill} run --label grep --sh ${command}`,
    'spill-extra-word': `${spill} run --label grep --sh ${quoted} ; rm -rf x`,
    'spill-wrong-name': `${quietPass} run --label grep --sh ${quoted}`,
    'qp-wrong-name': `${spill} -- ${command}`,
    'qp-not-a-wrapper': `/bin/rm -- ${command}`
  })) {
    const result = spilled(rewritten, name);
    assert.equal(result.status, 0, name);
    assert.equal(result.stdout, '', name);
  }
});

test('diet-router allows cd DIR &&, subshell (cd DIR && ...), and allowlisted env prefixes while failing closed on injections', () => {
  const spill = fakeBin('siso-spill', 'exit 0');
  let caseId = 0;
  const check = (original, rewritten) => {
    const call = { tool_name: 'Bash', tool_input: { command: original, description: 'run' } };
    const body = allow({ command: rewritten, description: 'run' }).replaceAll("'", `'"'"'`);
    return diet(fakeBin(`cd-case-${caseId++}`, `printf '%s' '${body}'`), call);
  };
  for (const [label, original, rewritten] of [
    ['cd + quiet-pass', 'cd /tmp && npm test', `cd /tmp && ${quietPass} -- npm test`],
    ['subshell cd + quiet-pass', '(cd /tmp && npm test)', `(cd /tmp && ${quietPass} -- npm test)`],
    ['subshell spaced cd + quiet-pass', '( cd /tmp && npm test )', `(cd /tmp && ${quietPass} -- npm test)`],
    ['single-quoted cd dir', "cd '/tmp/my dir' && npm test", `cd '/tmp/my dir' && ${quietPass} -- npm test`],
    ['double-quoted cd dir', 'cd "/tmp/my dir" && npm test', `cd "/tmp/my dir" && ${quietPass} -- npm test`],
    ['cd + siso-spill', 'cd /tmp && rg foo', `cd /tmp && ${spill} run --label rg --sh 'rg foo'`],
    ['allowlisted env prefixes', 'TZ=UTC NODE_ENV=test CI=true PYTHONDONTWRITEBYTECODE=1 pytest -q', `TZ=UTC NODE_ENV=test CI=true PYTHONDONTWRITEBYTECODE=1 ${quietPass} -- pytest -q`],
    ['cd + allowlisted env + quiet-pass', 'cd /tmp && TZ=UTC CI=true npm test', `cd /tmp && TZ=UTC CI=true ${quietPass} -- npm test`],
    ['subshell cd + env + quiet-pass', '(cd /tmp && NODE_ENV=test npm test)', `(cd /tmp && NODE_ENV=test ${quietPass} -- npm test)`],
    ['cd + trailing 2>&1 stripped', 'cd /tmp && npm test 2>&1', `cd /tmp && ${quietPass} -- npm test`]
  ]) {
    const result = check(original, rewritten);
    assert.equal(result.status, 0, label);
    assert.equal(JSON.parse(result.stdout).hookSpecificOutput.updatedInput.command, rewritten, label);
  }
  for (const [label, original, rewritten] of [
    ['semicolon in cd', 'cd /tmp; evil && npm test', `cd /tmp; evil && ${quietPass} -- npm test`],
    ['semicolon separator', 'cd /tmp ; npm test', `cd /tmp ; ${quietPass} -- npm test`],
    ['cmdsub in cd', 'cd $(evil) && npm test', `cd $(evil) && ${quietPass} -- npm test`],
    ['backtick in cd', 'cd `evil` && npm test', `cd \`evil\` && ${quietPass} -- npm test`],
    ['pipe in cd', 'cd /tmp | evil && npm test', `cd /tmp | evil && ${quietPass} -- npm test`],
    ['redirect in cd', 'cd /tmp > /x && npm test', `cd /tmp > /x && ${quietPass} -- npm test`],
    ['chained cmd before wrapper', 'cd /tmp && evil && npm test', `cd /tmp && evil && ${quietPass} -- npm test`],
    ['PATH env rejected', 'PATH=/evil npm test', `PATH=/evil ${quietPass} -- npm test`],
    ['LD_PRELOAD env rejected', 'LD_PRELOAD=/evil.so npm test', `LD_PRELOAD=/evil.so ${quietPass} -- npm test`],
    ['LD_LIBRARY_PATH env rejected', 'LD_LIBRARY_PATH=/evil npm test', `LD_LIBRARY_PATH=/evil ${quietPass} -- npm test`],
    ['NODE_OPTIONS env rejected', 'NODE_OPTIONS=--require=/evil npm test', `NODE_OPTIONS=--require=/evil ${quietPass} -- npm test`],
    ['cmdsub in TZ value', 'TZ=$(evil) npm test', `TZ=$(evil) ${quietPass} -- npm test`],
    ['backtick in TZ value', 'TZ=`evil` npm test', `TZ=\`evil\` ${quietPass} -- npm test`],
    ['semicolon in TZ value', 'TZ=UTC;evil npm test', `TZ=UTC;evil ${quietPass} -- npm test`],
    ['subshell without cd', '(npm test)', `(${quietPass} -- npm test)`],
    ['unbalanced subshell', '(cd /tmp && npm test', `(cd /tmp && ${quietPass} -- npm test`],
    ['semicolon in core', 'cd /tmp && npm test; evil', `cd /tmp && ${quietPass} -- npm test; evil`],
    ['cmdsub in core', 'cd /tmp && npm test $(evil)', `cd /tmp && ${quietPass} -- npm test $(evil)`],
    ['backtick in core', 'cd /tmp && npm test `evil`', `cd /tmp && ${quietPass} -- npm test \`evil\``],
    ['unknown wrapper after cd', 'cd /tmp && npm test', 'cd /tmp && /bin/sh -- npm test'],
    ['relative wrapper after cd', 'cd /tmp && npm test', 'cd /tmp && quiet-pass -- npm test'],
    ['spill trailing injection', 'cd /tmp && rg foo', `cd /tmp && ${spill} run --label rg --sh 'rg foo' ; evil`],
    ['injected cd not in original', 'npm test', `cd /tmp && ${quietPass} -- npm test`],
    ['injected env not in original', 'npm test', `TZ=UTC ${quietPass} -- npm test`],
    ['added subshell not in original', 'cd /tmp && npm test', `(cd /tmp && ${quietPass} -- npm test)`],
    ['dropped subshell from original', '(cd /tmp && npm test)', `cd /tmp && ${quietPass} -- npm test`]
  ]) {
    const result = check(original, rewritten);
    assert.equal(result.status, 0, label);
    assert.equal(result.stdout, '', label);
  }
});

test('diet-router supports Antigravity (--agy protojson overwrite/reason) and Codex (--no-spill)', () => {
  const qpRewrite = fakeBin('agy-qp', `printf '%s' '${allow({ command: `${quietPass} -- pytest -q` }).replaceAll("'", `'"'"'`)}'`);
  const agyRun = run('hooks/diet-router.mjs', {
    toolCall: { id: 'c1', name: 'run_command', args: { CommandLine: 'pytest -q', WaitMsBeforeAsync: 5000 } }
  }, ['--agy'], { SISO_DIET_HOOK: qpRewrite });
  assert.equal(agyRun.status, 0);
  const agyOut = JSON.parse(agyRun.stdout);
  assert.deepEqual(Object.keys(agyOut).sort(), ['decision', 'overwrite', 'reason']);
  assert.equal(agyOut.decision, 'allow');
  assert.deepEqual(agyOut.overwrite, { CommandLine: `${quietPass} -- pytest -q` });

  // Daemon commands in Antigravity are never rewritten.
  const agyDaemon = run('hooks/diet-router.mjs', {
    toolCall: { id: 'c2', name: 'run_command', args: { CommandLine: 'pytest -q', IsDaemon: true } }
  }, ['--agy'], { SISO_DIET_HOOK: qpRewrite });
  assert.equal(agyDaemon.status, 0);
  assert.deepEqual(JSON.parse(agyDaemon.stdout), {});

  // Advisory hints (Rule D / Read slice) emit strict protojson { decision: 'allow', reason } without unknown keys,
  // and stash per conversationId so --agy-drain injects them once on the next PreInvocation.
  const hintBin = fakeBin('agy-hint', `printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"prefer siso-ui smoke"}}'`);
  const convId = `agy-drain-test-${process.pid}`;
  const agyHint = run('hooks/diet-router.mjs', {
    conversationId: convId,
    toolCall: { id: 'c3', name: 'run_command', args: { CommandLine: 'curl http://127.0.0.1:3000/health' } }
  }, ['--agy'], { SISO_DIET_HOOK: hintBin });
  assert.deepEqual(JSON.parse(agyHint.stdout), { decision: 'allow', reason: 'prefer siso-ui smoke' });

  // Drain consumes the stashed hint once and returns strict PreInvocation injectSteps; repeat drain returns {}.
  const drainFirst = run('hooks/diet-router.mjs', { conversationId: convId, invocationNum: 1 }, ['--agy-drain']);
  assert.equal(drainFirst.status, 0);
  assert.deepEqual(JSON.parse(drainFirst.stdout), {
    injectSteps: [{ systemMessage: { systemMessage: 'prefer siso-ui smoke' } }]
  });
  const drainSecond = run('hooks/diet-router.mjs', { conversationId: convId, invocationNum: 2 }, ['--agy-drain']);
  assert.equal(drainSecond.status, 0);
  assert.deepEqual(JSON.parse(drainSecond.stdout), {});
  // Path-traversal or missing conversationId fails open to {}.
  const drainBad = run('hooks/diet-router.mjs', { conversationId: '../escape' }, ['--agy-drain']);
  assert.equal(drainBad.status, 0);
  assert.deepEqual(JSON.parse(drainBad.stdout), {});

  // read_file with StartLine/EndLine is already sliced (no-op {}); unsliced whole read forwards to siso-diet-hook.
  const agySliced = run('hooks/diet-router.mjs', {
    toolCall: { id: 'c4', name: 'read_file', args: { Path: '/tmp/big.ts', StartLine: 1, EndLine: 50 } }
  }, ['--agy'], { SISO_DIET_HOOK: hintBin });
  assert.deepEqual(JSON.parse(agySliced.stdout), {});
  const agyWhole = run('hooks/diet-router.mjs', {
    toolCall: { id: 'c5', name: 'read_file', args: { Path: '/tmp/big.ts' } }
  }, ['--agy'], { SISO_DIET_HOOK: hintBin });
  assert.deepEqual(JSON.parse(agyWhole.stdout), { decision: 'allow', reason: 'prefer siso-ui smoke' });

  // Unsafe rewrites / denies / malformed input always fail open to {} in --agy mode.
  const denyBin = fakeBin('agy-deny', `printf '%s' '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny"}}'`);
  const agyDeny = run('hooks/diet-router.mjs', {
    toolCall: { id: 'c6', name: 'run_command', args: { CommandLine: 'pytest -q' } }
  }, ['--agy'], { SISO_DIET_HOOK: denyBin });
  assert.deepEqual(JSON.parse(agyDeny.stdout), {});
  const agyBad = run('hooks/diet-router.mjs', '{broken', ['--agy'], { SISO_DIET_HOOK: qpRewrite });
  assert.equal(agyBad.status, 0);
  assert.deepEqual(JSON.parse(agyBad.stdout), {});

  // Codex --no-spill sets SISO_DIET_SPILL=0 in child env and accepts both Bash and exec_command.
  const envSpy = fakeBin('codex-spy', `if [ "$SISO_DIET_SPILL" = "0" ]; then printf '%s' '${allow({ command: `${quietPass} -- pytest -q` }).replaceAll("'", `'"'"'`)}'; fi`);
  const codexBash = run('hooks/diet-router.mjs', { tool_name: 'Bash', tool_input: { command: 'pytest -q' } }, ['--no-spill'], { SISO_DIET_HOOK: envSpy });
  assert.equal(JSON.parse(codexBash.stdout).hookSpecificOutput.updatedInput.command, `${quietPass} -- pytest -q`);
  const codexExec = run('hooks/diet-router.mjs', { tool_name: 'exec_command', tool_input: { command: 'pytest -q' } }, ['--no-spill'], { SISO_DIET_HOOK: envSpy });
  assert.equal(JSON.parse(codexExec.stdout).hookSpecificOutput.updatedInput.command, `${quietPass} -- pytest -q`);
});

// merge-guard: the seat-level stand-in for branch protection (13 Dec). A fake gh answers from a fixture; GitHub unread,
// an unpinned merge or a crash denies (H29). Only a deny blocks; an allowed merge prints nothing.
const guardDir = mkdtempSync(join(tmpdir(), 'merge-guard-'));
const fakeGh = join(guardDir, 'gh');
writeFileSync(fakeGh, `#!/usr/bin/env node
const fs = require('node:fs');
const f = JSON.parse(fs.readFileSync(process.env.FAKE_GH, 'utf8'));
const args = process.argv.slice(2);
fs.appendFileSync(process.env.FAKE_GH + '.calls', args.join(' ') + '\\n');
if (f.down) { process.stderr.write('error connecting to api.github.com\\n'); process.exit(1); }
fs.appendFileSync(process.env.FAKE_GH + '.dirs', process.cwd() + '\\n');
if (args[0] === 'pr' && args[1] === 'view') { if (f.none) { process.stderr.write('no pull requests found for branch "x"\\n'); process.exit(1); } if (f.graphqlSpent) { process.stderr.write('API rate limit exceeded\\n'); process.exit(1); } process.stdout.write(JSON.stringify(f.view)); }
else if (/\\/pulls\\/\\d+$/.test(args[1]) && f.view) process.stdout.write(JSON.stringify({ number: f.view.number, html_url: f.view.url, head: { sha: f.view.headRefOid }, base: { ref: f.view.baseRefName } }));
else if (/\\/rules\\/branches\\//.test(args[1]) && f.rules) process.stdout.write(JSON.stringify(f.rules));
else if (args[0] === 'repo' && f.repo) process.stdout.write(JSON.stringify({ nameWithOwner: f.repo }));
else if (/^repos\\/[^/]+\\/[^/]+$/.test(args[1])) process.stdout.write(JSON.stringify({ default_branch: 'main' }));
else if (args[1] === 'list' && f.open) process.stdout.write(JSON.stringify(f.open));
else if (/check-runs/.test(args[1])) process.stdout.write(JSON.stringify({ check_runs: f.runs || [] }));
else if (/\\/status/.test(args[1])) process.stdout.write(JSON.stringify({ statuses: f.statuses || [] }));
else process.exit(1);
`);
chmodSync(fakeGh, 0o755);
const HEAD = 'a'.repeat(40);
const view = (repo, number = 7, base = 'main') => ({ number, url: `https://github.com/${repo}/pull/${number}`, headRefOid: HEAD, baseRefName: base });
const ran = (name, conclusion, started_at = '2026-12-13T01:00:00Z') => ({ name, status: conclusion ? 'completed' : 'in_progress', conclusion, started_at });
let fixtureCount = 0;
function guard(payload, fixture, environment = {}) {
  const file = join(guardDir, `fixture-${fixtureCount++}.json`);
  writeFileSync(file, JSON.stringify(fixture));
  const result = run('hooks/merge-guard.mjs', payload, [], { SISO_MERGE_GUARD_GH: fakeGh, FAKE_GH: file, ...environment });
  assert.equal(result.status, 0);
  let calls = '';
  try { calls = readFileSync(`${file}.calls`, 'utf8'); } catch { /* gh never called */ }
  return { denied: result.stdout ? JSON.parse(result.stdout).hookSpecificOutput.permissionDecisionReason : null, calls };
}
const bash = (command) => ({ tool_name: 'Bash', tool_input: { command }, cwd: guardDir });
const omarchy = (runs, statuses) => ({ view: view('sisodias/siso-omarchy'), runs, statuses });

test('merge-guard allows a merge whose listed checks passed, per repo table', () => {
  assert.equal(guard(bash('gh pr merge 7 --repo sisodias/siso-omarchy --squash'), omarchy([ran('test', 'success')])).denied, null);
  const siso = { view: view('sisodias/siso'), runs: ['preflight', 'guard', 'gitleaks'].map((n) => ran(n, 'success')) };
  assert.equal(guard(bash('gh pr merge 7 -R sisodias/siso --squash --delete-branch'), siso).denied, null);
  // an unlisted repo with no checks has no suite to wait for; with checks, every one must pass
  assert.equal(guard(bash('gh pr merge 7 -R someone/else'), { view: view('someone/else') }).denied, null);
  assert.match(guard(bash('gh pr merge 7 -R someone/else'), { view: view('someone/else'), statuses: [{ context: 'ci', state: 'pending' }] }).denied, /ci pending/);
});

test('merge-guard refuses a hand merge of a change that rides an open batch, and names the way through', () => {
  const open = (headRefName, body) => [{ number: 7, headRefName: 'mine', body: '- #7 x' }, { number: 90, headRefName, body }];
  const said = (o) => guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), { ...omarchy([ran('test', 'success')]), open: o }).denied;
  assert.match(said(open('hotfix/train-1222-1733', 'One run.\n\n- #6 aaaaaaa a\n- #7 aaaaaaa b\n')), /rides train #90 .*omarchy-land 7 --now$/);
  assert.equal(said(open('hotfix/train-1222-1733', '- #70 aaaaaaa a\n- #6 aaaaaaa after #7 landed\n')), null);
  assert.equal(said(open('feat/training', '- #7 aaaaaaa b')), null);
  assert.equal(said([{ number: 90, headRefName: 'train/1', isCrossRepository: true, body: '- #7 a' }]), null, 'a fork cannot open a batch');
  assert.equal(said(undefined), null, 'its checks passed, so an unread list stops nothing');
  assert.match(guard({ tool_name: 'mcp__t3-code__pull_request_merge', tool_input: { number: 7, repository: 'sisodias/siso-omarchy', expectedHeadSha: HEAD } },
    { ...omarchy([ran('test', 'success')]), open: open('train/1', '- #7 a') }).denied, /rides train #90/);
});

test('merge-guard denies a red, pending, missing or superseded required check', () => {
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), omarchy([ran('test', 'failure')])).denied, /test failure/);
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), omarchy([ran('test', null)])).denied, /test in_progress/);
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), omarchy([ran('lint', 'success')])).denied, /test never ran/);
  // a draft's `test` is skipped, and stays that way for the moment between "ready for review" and the run that follows
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), omarchy([ran('test', 'skipped')])).denied, /test skipped/);
  assert.equal(guard(bash('gh pr merge 7 -R someone/else'), { view: view('someone/else'), runs: [ran('ci', 'success'), ran('docs', 'skipped')] }).denied, null);
  const rerun = [ran('test', 'success', '2026-12-13T01:00:00Z'), ran('test', 'failure', '2026-12-13T02:00:00Z')];
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), omarchy(rerun)).denied, /test failure/);
  const siso = { view: view('sisodias/siso'), runs: [ran('preflight', 'success'), ran('guard', 'success')] };
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso'), siso).denied, /gitleaks never ran/);
});

test('merge-guard fails closed when GitHub cannot be read, a merge cannot be pinned, or it crashes (H29)', () => {
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), { down: true }).denied, /could not be read/);
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), { view: { number: 7 } }).denied, /no repo or head/);
  assert.match(guard(bash('gh pr merge $PR -R sisodias/siso-omarchy'), {}).denied, /cannot be pinned/);
  assert.match(guard(bash('echo 7 | xargs gh pr merge -R sisodias/siso-omarchy'), {}).denied, /cannot be pinned/);
  assert.ok(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), { view: view('sisodias/siso-omarchy'), runs: 'not a list' }).denied);
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), { view: view('sisodias/siso-omarchy'), runs: [null] }).denied, /refused/);
  assert.match(guard(bash('gh pr merge 7'), {}, { SISO_MERGE_GUARD_GH: join(guardDir, 'no-gh') }).denied, /could not be read/);
});

test('merge-guard sees every door: gh pr merge forms, the API merge endpoint, sh -c, eval, and T3 pull_request_merge', () => {
  const red = omarchy([ran('test', 'failure')]);
  for (const command of [
    'gh pr merge https://github.com/sisodias/siso-omarchy/pull/7 --squash',
    'cd /tmp && gh pr merge --squash --subject "merge it" 7 --repo=sisodias/siso-omarchy',
    'gh api -X PUT repos/sisodias/siso-omarchy/pulls/7/merge -f merge_method=squash',
    "sh -c 'gh pr merge 7 -R sisodias/siso-omarchy'",
    'eval gh pr merge 7 -R sisodias/siso-omarchy',
    '/opt/homebrew/bin/gh pr merge 7 -R sisodias/siso-omarchy'
  ]) assert.match(guard(bash(command), red).denied || '', /test failure/, command);
  const t3 = (input) => ({ tool_name: 'mcp__t3-code__pull_request_merge', tool_input: input, cwd: guardDir });
  assert.match(guard(t3({ number: 7, repository: 'sisodias/siso-omarchy' }), red).denied, /test failure/);
  assert.match(guard(t3({ number: 7, stack: true }), red).denied, /stack merge/);
  // the head T3 pins is the one checked, not the PR's current head
  const pinned = guard(t3({ number: 7, repository: 'sisodias/siso-omarchy', expectedHeadSha: 'b'.repeat(40) }), omarchy([ran('test', 'success')]));
  assert.equal(pinned.denied, null);
  assert.match(pinned.calls, new RegExp(`commits/${'b'.repeat(40)}/check-runs`));
});

// siso-os/siso-ecosystem: a ruleset holds main until `fast` and `certified` pass, then GitHub's queue lands the change.
const HELD = [{ type: 'deletion' }, { type: 'required_status_checks', parameters: { required_status_checks: [{ context: 'fast' }] } }, { type: 'merge_queue' }];
test('merge-guard lets a change be queued while its checks run, where GitHub itself holds the branch', () => {
  const running = { view: view('siso-os/siso-ecosystem'), runs: [ran('fast', null)], rules: HELD };
  const t3 = (input) => ({ tool_name: 'mcp__t3-code__pull_request_merge', tool_input: { number: 7, repository: 'siso-os/siso-ecosystem', expectedHeadSha: HEAD, ...input }, cwd: guardDir });
  const ask = (command, fixture = running) => guard(bash(command), fixture).denied;
  assert.equal(ask('gh pr merge 7 -R siso-os/siso-ecosystem --squash --auto'), null);
  assert.equal(ask('gh pr merge 7 -R siso-os/siso-ecosystem --squash'), null, 'gh queues it too: it cannot pass the ruleset without --admin');
  assert.equal(guard(t3({ auto: true }), running).denied, null);
  // every way that does not wait for GitHub is judged as before, and told the way that needs no waiting
  for (const no of [ask('gh pr merge 7 -R siso-os/siso-ecosystem --squash --admin'), ask('gh pr merge 7 -R siso-os/siso-ecosystem --auto --admin=true'),
    ask('gh api -X PUT repos/siso-os/siso-ecosystem/pulls/7/merge'), guard(t3({}), running).denied]) assert.match(no, /fast in_progress/);
  assert.match(guard(t3({}), running).denied, /--auto\. No need to wait/);
  // a red check is still refused, and so is a branch GitHub does not hold or whose rules cannot be read
  assert.match(ask('gh pr merge 7 -R siso-os/siso-ecosystem --auto', { ...running, runs: [ran('fast', 'failure')] }), /fast failure/);
  for (const rules of [undefined, [], [{ type: 'merge_queue' }], [{ type: 'required_status_checks', parameters: { required_status_checks: [] } }], { message: 'no' }])
    assert.match(ask('gh pr merge 7 -R siso-os/siso-ecosystem --auto', { ...running, rules }), /has not passed.*Wait for them/, JSON.stringify(rules));
  assert.match(ask('gh pr merge 7 -R sisodias/siso-omarchy --auto', omarchy([ran('test', null)])), /lands by itself/);
});

test('merge-guard lets one command open a pull request and queue it, only where GitHub itself holds the branch', () => {
  const held = [{ type: 'required_status_checks', parameters: { required_status_checks: [{ context: 'fast' }] } }];
  const R = '-R siso-os/siso-ecosystem', made = { none: true, rules: held, repo: 'siso-os/siso-ecosystem' };
  for (const command of [
    `gh pr create ${R} --base main --head x --title t --body b && gh pr merge ${R} x --auto`,
    `git push && gh pr create --title t --body b && gh pr merge --auto --squash x`,
    `gh pr merge $(gh pr create ${R} --title t --body b) --auto --squash`,
    `url=$(gh pr create ${R} --title t --body b | tail -1); gh pr merge "$url" --auto`
  ]) {
    assert.equal(guard(bash(command), made).denied, null, command);
    assert.ok(guard(bash(command), { ...made, rules: [] }).denied, `not held: ${command}`);
    assert.ok(guard(bash(command), { down: true }).denied, `GitHub unread: ${command}`);
    assert.ok(guard(bash(command.replace(/--auto/, '--auto --admin')), made).denied, `--admin: ${command}`);
  }
  for (const command of [
    `gh pr merge ${R} x --auto`, // nothing opens it
    `gh pr merge ${R} x --auto && gh pr create ${R} --title t --body b`, // opened too late
    `gh pr create ${R} --title t --body b && gh pr merge -R sisodias/siso-omarchy x --auto`, // another repo
    'gh pr create -R $REPO --title t --body b && gh pr merge -R $REPO x --auto'
  ]) assert.ok(guard(bash(command), made).denied, command);
  assert.match(guard(bash('gh pr create --title t --body b && gh pr merge --auto'), { none: true, rules: [], repo: 'sisodias/siso-omarchy' }).denied, /lands by itself/);
  const asked = guard(bash(`gh pr create ${R} --base side --title t --body b && gh pr merge ${R} x --auto`), made);
  assert.match(asked.calls, /rules\/branches\/side/);
});

test('merge-guard looks for the pull request in the folder the command went to', () => {
  const there = mkdtempSync(join(guardDir, 'there-')), at = fixtureCount;
  guard(bash(`cd ${there} && gh pr merge 7`), omarchy([ran('test', 'success')]));
  assert.match(readFileSync(join(guardDir, `fixture-${at}.json.dirs`), 'utf8').split('\n')[0], new RegExp(`${there.split('/').pop()}$`));
});

test('merge-guard reads the PR another way when the usual one is used up, and says which head is the right one', () => {
  const spent = (extra) => ({ ...omarchy([ran('test', 'success')]), graphqlSpent: true, ...extra });
  assert.equal(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy --squash'), spent()).denied, null);
  assert.equal(guard(bash('gh pr merge https://github.com/sisodias/siso-omarchy/pull/7'), spent()).denied, null);
  assert.match(guard(bash('gh pr merge 7 -R sisodias/siso-omarchy'), spent({ runs: [ran('test', 'failure')] })).denied, /test failure/);
  assert.match(guard(bash('gh pr merge my-branch -R sisodias/siso-omarchy'), spent()).denied, /could not be read.*rate limit/);
  const t3 = (sha) => guard({ tool_name: 'mcp__t3-code__pull_request_merge', tool_input: { number: 7, repository: 'sisodias/siso-omarchy', expectedHeadSha: sha } }, omarchy([ran('test', 'success')])).denied;
  assert.equal(t3('a'.repeat(10)), null, 'the short form of the head');
  assert.match(t3('b'.repeat(10)), new RegExp(`b{10} is not the head of sisodias/siso-omarchy#7, which is ${HEAD}`));
});

test('merge-guard refuses the bare call that takes a change out of a merge queue, however it is written, and names the command that checks first', () => {
  const m = 'mutation{dequeuePullRequest(input:{id:"PR_x"}){clientMutationId}}', file = join(guardDir, 'out.graphql'), other = join(guardDir, 'read.graphql');
  const pipe = join(guardDir, 'pipe');
  writeFileSync(file, m); writeFileSync(other, '{viewer{login}}');
  assert.equal(spawnSync('mkfifo', [pipe]).status, 0);
  for (const command of [`gh api graphql -f query='${m}'`, `gh api graphql -f query='${m.replace('Pull', "Pu''ll")}'`, `Q='${m}'; gh api graphql -f query="$Q"`, `gh api graphql -F query=@${file}`, 'cd /tmp; gh api graphql -F query=@out.graphql',
    `gh api graphql --input ${file}`, `gh api graphql --input - <<'E'\n{"query":"${m.replaceAll('"', '\\"')}"}\nE`, `bash -c 'gh api graphql -F query=@${file}'`,
    `curl -s https://api.github.com/graphql -d '{"query":"${m.replaceAll('"', '\\"')}"}'`, `curl https://api.github.com/graphql --data-binary @${file}`,
    `gh api graphql -f query="$(cat ${file})"`, `cat ${file} | gh api graphql --input -`, `gh api graphql --input - < ${file}`, `gh api graphql --input - <${file}`]) {
    const { denied, calls } = guard(bash(command), { down: true });
    assert.match(denied ?? 'let through', /siso-queue-out <n>/, command);
    assert.equal(calls, '', command);
  }
  for (const command of ["gh api graphql -f query='{viewer{login}}'", `gh api graphql -F query=@${other}`, 'grep -rn dequeuePullRequest graphql', 'git commit -m "graphql: dequeuePullRequest"', 'siso-queue-out 7',
    `gh api graphql -f query='{viewer{login}}'; head -c 4 /dev/zero; cat ${pipe}`]) // neither a device nor a pipe is read: that never ends
    assert.equal(guard(bash(command), { down: true }).denied, null, command);
});

test('merge-guard leaves everything that is not a merge alone, without calling GitHub', () => {
  for (const command of ['git merge origin/main', 'gh pr view 7', 'gh pr create --title "x" --body "run gh pr merge 7 later"',
    'git commit -m "gh pr merge 7"', 'gh pr merge 7 --disable-auto', 'echo merged', 'echo gh pr merge 7', 'grep -rn gh pr merge docs; printf gh pr merge']) {
    const result = guard(bash(command), { down: true });
    assert.equal(result.denied, null, command);
    assert.equal(result.calls, '', command);
  }
  assert.equal(guard({ tool_name: 'Read', tool_input: { file_path: '/x/merge' } }, { down: true }).denied, null);
});

// A repo with a guard of its own, and one with a list of checks, as the private overlay names them ("merge_rules").
const guardOverlay = mkdtempSync(join(tmpdir(), 'guard-overlay-'));
const ownGuard = join(guardDir, 'own-guard.mjs');
writeFileSync(join(guardOverlay, 'kit-hooks.json'), JSON.stringify({ merge_rules: {
  'acme/shop': { delegate: 'shop/v2', guard: ownGuard, now: 'bin/shop-land --pr <n>' },
  'acme/lost': { delegate: 'main', guard: join(guardDir, 'none.mjs') }, 'acme/nameless': { delegate: 'main' },
  'acme/till': { checks: ['gate', 'mutation gate', ['till-ci', 'till-ci/local']] } } }));
const partner = (repo, number, fixture, base = 'main', environment = {}) => guard(bash(`gh pr merge ${number} -R ${repo} --squash`),
  { view: view(repo, number, base), ...fixture }, { SISO_OVERLAY: guardOverlay, ...environment }).denied;

test('a merge into a branch with a guard of its own gets that guard\'s verdict, and anything but "green:" refuses', () => {
  const says = (body) => writeFileSync(ownGuard, body);
  const ask = (fixture = {}, base = 'shop/v2') => partner('Acme/Shop', 9, fixture, base);
  says("console.log('green: ' + process.argv.slice(2).join(' '));\n");
  assert.equal(ask(), null);
  assert.match(ask({ open: [{ number: 90, headRefName: 'train/1222-1800', body: '- #9 a b' }] }), /rides train #90 .*shop-land --pr 9$/);
  assert.match(ask({ runs: [ran('ci', 'failure')] }, 'main'), /ci failure/, 'another branch of it is judged by its checks');
  says("console.error('red: gate failure for ' + process.argv.slice(2).join(' ')); process.exit(1);\n");
  assert.match(ask(), /red: gate failure for --pr 9/);
  says(''); // an exit 0 alone is no pass
  assert.match(ask(), /own guard gave no verdict/);
  says("throw new Error('boom');\n");
  assert.match(ask(), /merge guard/);
  for (const repo of ['acme/lost', 'acme/nameless']) assert.match(partner(repo, 9), /merge guard/, `${repo}: no guard to ask`);
});

test('an overlay that cannot be read refuses every merge, and without one a partner repo is judged by all its checks', () => {
  const broken = mkdtempSync(join(tmpdir(), 'guard-overlay-'));
  writeFileSync(join(broken, 'kit-hooks.json'), '{"merge_rules": {');
  const green = { runs: [ran('ci', 'success')] };
  for (const repo of ['acme/shop', 'someone/else', 'sisodias/siso']) assert.match(partner(repo, 9, green, 'main', { SISO_OVERLAY: broken }), /overlay .* is not a JSON object.*refused/, repo);
  assert.equal(partner('acme/till', 9, green, 'main', { SISO_OVERLAY: '0' }), null);
  assert.match(partner('acme/till', 9, { runs: [ran('ci', 'failure')] }, 'main', { SISO_OVERLAY: '0' }), /ci failure/);
  assert.match(partner('acme/till', 9, green), /mutation gate never ran/);
});

// The guards the overlay on this machine names that read their verdict from the partner's own branch, with a fake gh that answers
// each `gh api graphql` read of <folder>/<name> from a folder here. The public copy has none.
const cases = overlay('kit-hooks-cases');
for (const { repo, base, hook, folder, env, now } of cases.delegates ?? []) {
  const trunk = mkdtempSync(join(tmpdir(), 'guard-trunk-'));
  const trunkGh = join(trunk, '.gh');
  writeFileSync(trunkGh, `#!/usr/bin/env node
const fs = require('node:fs'), name = process.argv.join(' ').split('${folder}/')[1].split('"')[0];
fs.appendFileSync('${trunk}/.calls', name + '\\n');
let text = null; try { text = fs.readFileSync('${trunk}/' + name, 'utf8'); } catch {}
process.stdout.write(JSON.stringify({ data: { repository: { object: text === null ? null : { text } } } }));
`);
  chmodSync(trunkGh, 0o755);
  const serve = (verdict, guardText) => {
    writeFileSync(join(trunk, 'verdict.mjs'), `export const verdict = ${JSON.stringify(verdict)};\n`);
    writeFileSync(join(trunk, 'merge-guard.mjs'), guardText ?? `import { readFileSync } from 'node:fs';
import { verdict } from './verdict.mjs';
const green = verdict === 'green';
if (process.argv[2] === '--pr') { console[green ? 'log' : 'error'](green ? 'green: #' + process.argv[3] : verdict); process.exit(green ? 0 : 1); }
const { command } = JSON.parse(readFileSync(0, 'utf8')).tool_input;
if (!green) console.log(JSON.stringify({ hookSpecificOutput: { permissionDecision: 'deny', permissionDecisionReason: verdict + ' <- ' + command } }));
`);
  };
  const reads = () => { try { return readFileSync(join(trunk, '.calls'), 'utf8').trim().split('\n').length; } catch { return 0; } };
  const merge = bash(`gh pr merge 9 -R ${repo}`);
  const asKit = (environment = {}, fixture = {}) => guard(merge, { view: view(repo, 9, base), ...fixture }, { [`${env}_GH`]: trunkGh, ...environment }).denied;
  const asHook = (payload = merge, gh = trunkGh) => {
    const r = run(hook, payload, [], { [`${env}_GH`]: gh });
    assert.equal(r.status, 0);
    return r.stdout ? JSON.parse(r.stdout).hookSpecificOutput.permissionDecisionReason : null;
  };

  test(`${hook}: a merge gets the verdict of the guard on trunk now, through merge-guard and as a hook of its own`, () => {
    serve('green');
    assert.equal(asKit(), null);
    assert.equal(asHook(), null);
    assert.match(asKit({}, { open: [{ number: 90, headRefName: 'train/1222-1800', body: '- #9 a b' }] }), new RegExp(`rides train #90 .*${now}`));
    // Trunk's guard changes: the next merge hears it, with nothing installed.
    for (const no of ['red: v2 gate failure', 'none: no v2 gate']) {
      serve(no);
      assert.match(asKit(), new RegExp(no));
      assert.match(asHook(), new RegExp(`${no} <- gh pr merge 9`));
    }
  });

  test(`${hook}: a merge is refused when trunk's guard cannot be read, is gone, is hollow, crashes or gives no verdict`, () => {
    serve('green', '// nothing here\n');
    assert.match(asKit(), /is no guard/);
    assert.match(asHook(), /is no guard/);
    serve('green', "// permissionDecision\nthrow new Error('boom');\n");
    assert.match(asKit(), /merge guard/);
    assert.match(asHook(), /refused/);
    serve('green', '// permissionDecision\n'); // exits 0 and says nothing
    assert.match(asKit(), /no verdict/);
    serve('green');
    rmSync(join(trunk, 'verdict.mjs')); // a file the guard imports
    assert.match(asKit(), new RegExp(`verdict\\.mjs is not on ${base}`));
    assert.match(asHook(merge, join(guardDir, 'no-gh')), /refused/);
  });

  test(`${hook}: the guard is handed gh's sign-in and the repo gh would pick, and none of the seat's other keys`, () => {
    serve('green', "// permissionDecision\nconsole.error('names: ' + Object.keys(process.env).join(' ') + ' .'); process.exit(1);\n");
    const names = asKit({ SISO_MADE_UP_SECRET: 'made-up', GH_TOKEN: 'made-up', GH_REPO: repo }).match(/names: (.*) \./)[1].split(' ');
    for (const name of ['PATH', 'HOME', 'GH_TOKEN', 'GH_REPO', `${env}_GH`, `${env}_DEADLINE_MS`]) assert.ok(names.includes(name), name);
    assert.deepEqual(names.filter((name) => !name.startsWith(`${env}_`) && !/^(PATH|HOME|GH_\w+|GITHUB_TOKEN|XDG_\w+|DBUS_\w+|__CF_USER_TEXT_ENCODING)$/.test(name)), []);
  });

  test(`${hook}: the guard is not read for a command that merges nothing`, () => {
    serve('red');
    const before = reads();
    for (const command of ['ls -la', 'git merge origin/main', 'gh pr view 7', 'gh run list -R $R --event merge_group',
      "gh api graphql -f query='{repository(owner:\"siso-os\",name:\"siso-ecosystem\"){mergeQueue(branch:\"main\"){entries(first:9){nodes{position}}}}}'",
      'gh api repos/$R/rulesets/$i -q \'.[]|select(.type=="merge_queue")\'', 'gh pr view $n --json mergedAt,mergeStateStatus,autoMergeRequest'])
      assert.equal(asHook(bash(command)), null, command);
    assert.equal(reads(), before);
    for (const command of ['gh pr merge 7 --auto', 'gh pr view 7 --json mergedAt; gh pr merge 7', `gh api -X PUT repos/${repo}/pulls/7/merge`,
      'gh api graphql -f query="mutation{mergePullRequest(input:{})}"', 'gh api graphql -f query="mutation{enablePullRequestAutoMerge(input:{})}"'])
      { const had = reads(); asHook(bash(command)); assert.notEqual(reads(), had, command); }
  });
}

test('merge-guard takes a local status for a check only when that check did not fail on the exact head, and never overrides red checks', () => {
  const fast = [ran('gate', 'success'), ran('mutation gate', 'success')], local = (state) => [{ context: 'till-ci/local', state }];
  const till = (runs, statuses = []) => partner('acme/till', 197, { runs, statuses });
  assert.equal(till([...fast, ran('till-ci', 'success')]), null);
  assert.match(till([...fast, ran('till-ci', 'failure')], local('success')), /till-ci failure/);
  assert.equal(till(fast, local('success')), null);
  assert.match(till([...fast, ran('till-ci', 'failure')]), /till-ci failure/);
  assert.match(till([...fast, ran('till-ci', 'failure')], local('failure')), /till-ci failure/);
  assert.match(till([ran('gate', 'success')], local('success')), /mutation gate never ran/);
  const outOfOrder = [ran('till-ci', 'success', '2026-12-15T12:00:00Z'), ran('till-ci', 'failure', '2026-12-15T11:00:00Z')];
  assert.equal(till([...fast, ...outOfOrder]), null);
  // Any non-listed red check on exact head also blocks merge unconditionally.
  assert.match(till([...fast, ran('till-ci', 'success'), ran('UI parity', 'failure')]), /UI parity failure/);
  // The partner repos the overlay on this machine lists.
  for (const { repo, checks, statuses = [], denied } of cases.merges ?? []) {
    const said = guard(bash(`gh pr merge 7 -R ${repo} --squash`), { view: view(repo), runs: checks.map((c) => ran(...c)), statuses: statuses.map(([context, state]) => ({ context, state })) }).denied;
    if (denied) assert.ok(said?.includes(denied), `${repo}: ${said} should say ${denied}`); else assert.equal(said, null, repo);
  }
});

// The shell drops quotes inside a word and runs what stands in brackets, so the hook must read a command the same way. The
// heredoc case is a real one (22 Dec): an apostrophe in a commit message hid the merge that followed it from the old reader.
test('merge-guard reads a command the way the shell does', () => {
  const red = omarchy([ran('test', 'failure')]);
  for (const command of [
    'gh pr m"erge" 7 -R sisodias/siso-omarchy',
    'g"h" pr merge 7 -R sisodias/siso-omarchy',
    'gh pr mer\\ge 7 -R sisodias/siso-omarchy',
    '(gh pr merge 7 -R sisodias/siso-omarchy)',
    'gh -R sisodias/siso-omarchy pr merge 7', // gh takes its flags before the command as well
    'gh pr --repo sisodias/siso-omarchy merge 7',
    'G=gh; $G pr merge 7 -R sisodias/siso-omarchy',
    "git commit -F - <<'EOF'\nfix: the box's timer\nEOF\ngh pr merge 7 -R sisodias/siso-omarchy",
    `node -e 'require("child_process").execSync("gh pr merge 7 -R sisodias/siso-omarchy")'`,
    // a script that reaches a shell on standard input, here or on another machine, and one that runs on the way out
    "ssh mini 'bash -s' <<'EOF'\ngh pr merge 7 -R sisodias/siso-omarchy\nEOF",
    "ssh mini <<'EOF'\ngh pr merge 7 -R sisodias/siso-omarchy\nEOF",
    "echo 'gh pr merge 7 -R sisodias/siso-omarchy' | ssh mini bash",
    "bash -euo pipefail <<'EOF'\ngh pr merge 7 -R sisodias/siso-omarchy\nEOF",
    "bash -euo pipefail -c 'gh pr merge 7 -R sisodias/siso-omarchy'",
    "trap 'gh pr merge 7 -R sisodias/siso-omarchy' EXIT",
    // a run of brace lists (2^40 words) used to hold the reader until the hook timed out, which let the merge through
    `echo ${'{a,b}'.repeat(40)}; gh pr merge 7 -R sisodias/siso-omarchy`,
    `echo ${'{a,b}'.repeat(40)}; gh pr m"erge" 7 -R sisodias/siso-omarchy`
  ]) assert.match(guard(bash(command), red).denied || '', /test failure/, command);
  // the reader gives up before it reaches the merge: the text still names one, however it is quoted
  for (const merge of ['gh pr merge', 'gh pr m"erge"']) {
    assert.match(guard(bash(`${'true;'.repeat(10_001)} ${merge} 7 -R sisodias/siso-omarchy`), red).denied || '', /unreadable: more than/, merge);
  }
  // a quote that never closes: the reader cannot finish and the text names a merge, so it is refused without asking GitHub
  assert.match(guard(bash("true 'x; gh pr merge 7 -R sisodias/siso-omarchy"), red).denied || '', /unreadable/);
  // text that only mentions a merge passes without a call to GitHub, also when a script being written quotes one (22 Dec)
  for (const command of ["cat > notes.md <<'EOF'\ngh pr merge 7 -R sisodias/siso-omarchy\nEOF", 'echo "it\'s merged"', 'rg "gh pr m\\"erge"',
    "ssh mini 'cat > notes.md' <<'EOF'\ngh pr merge 7 -R sisodias/siso-omarchy\nEOF",
    "python3 - <<'EOF'\nold = \"\"\"guard(bash('gh pr merge 7 -R sisodias/siso-omarchy \"'), red)\"\"\"\nEOF"]) {
    const result = guard(bash(command), { down: true });
    assert.equal(result.denied, null, command);
    assert.equal(result.calls, '', command);
  }
});

test('the shell reader is Bedrock\'s own text, not a local edit', () => {
  const [, note, ...body] = readFileSync(join(root, 'hooks/lib/shell-normalize.mjs'), 'utf8').split('\n');
  assert.equal(createHash('sha256').update(body.join('\n')).digest('hex'), /body-sha256: ([0-9a-f]{64})/.exec(note)[1], 'fix it in siso-os/siso-ecosystem, then run scripts/sync-shell-reader.mjs');
});

// model-guard: the one official model rule (siso-os control_plane.route.launch_refusal) on every Claude launch
// tool (13 Dec). A fake rule proves the plumbing and every way the rule can be missing; the fleet matrix below runs the
// rule in this repo. An unreadable rule never denies.
const ruleRoot = mkdtempSync(join(tmpdir(), 'model-rule-')), ruleDir = join(ruleRoot, 'tools');
mkdirSync(join(ruleDir, 'control_plane'), { recursive: true });
mkdirSync(join(ruleRoot, 'bin'));
writeFileSync(join(ruleRoot, 'bin', 'siso-route'), '');
writeFileSync(join(ruleDir, 'control_plane', '__init__.py'), '');
writeFileSync(join(ruleDir, 'control_plane', 'route.py'), `import os
def launch_refusal(model, helper=False):
    if os.environ.get('FAKE_RULE') == 'crash': raise RuntimeError('boom')
    if os.environ.get('FAKE_RULE') == 'hang':
        import time; time.sleep(30)
    if 'sol' in model: return f'{model} is denied (Sol)'
    if model in ('haiku', 'sonnet', 'opus'): return None if helper else f'{model} names no version'
    if model.startswith('gpt-6.1-terra'): return f'{model} names no governed family'
`);
const modelGuard = (payload, environment = {}) => {
  const result = run('hooks/model-guard.mjs', payload, [], { SISO_MODEL_RULE_TOOLS: ruleDir, ...environment });
  assert.equal(result.status, 0);
  const out = result.stdout ? JSON.parse(result.stdout).hookSpecificOutput : {};
  return { deny: out.permissionDecision === 'deny' ? out.permissionDecisionReason : null, note: out.additionalContext || null, raw: result.stdout };
};
const delegate = (target) => ({ tool_name: 'mcp__t3-code__delegate_task', tool_input: { task: 'x', target } });

test('model-guard denies only what the model rule denies, wherever the launch names the model', () => {
  assert.match(modelGuard(delegate({ provider: 'codex', model: 'gpt-6.2-sol' })).deny, /gpt-6.2-sol is denied/);
  assert.match(modelGuard({ tool_name: 'mcp__t3-code__create_threads', tool_input: { threads: [
    { target: { provider: 'claudeAgent', model: 'claude-opus-5-5' } }, { target: { provider: 'codex', model: 'gpt-6.1-sol' } }] } }).deny, /gpt-6.1-sol/);
  assert.match(modelGuard(delegate({ provider: 'codex', model: 'gpt-6.3-astra', options: { fallbackModel: 'gpt-6.2-sol' } })).deny, /gpt-6.2-sol/);
  assert.match(modelGuard({ tool_name: 'mcp__t3-code__t3_thread_launch', tool_input: { modelSelection: { model: 'sol' } } }).deny, /sol is denied/);
  assert.match(modelGuard({ tool_name: 'Agent', tool_input: { subagent_type: 'x', model: 'claude-sol-9' } }).deny, /denied/);
  assert.equal(modelGuard(delegate({ provider: 'claudeAgent', model: 'claude-haiku-5-5' })).raw, '');
  assert.equal(modelGuard({ tool_name: 'Agent', tool_input: { subagent_type: 'scout', model: 'haiku' } }).raw, '', 'a native helper may use an alias');
  assert.equal(modelGuard({ tool_name: 'Agent', tool_input: { subagent_type: 'scout', prompt: 'compare gpt-6.2-sol and opus' } }).raw, '', 'a prompt is not a model request');
  assert.equal(modelGuard({ tool_name: 'mcp__t3-code__t3_thread_configure', tool_input: { threadId: 't', title: 'x' } }).raw, '');
});

test('model-guard blocks legacy Claude (claude-opus-4-7) on both T3 spellings, fail-closed, with one explicit override', () => {
  for (const tool_name of ['mcp__t3-code__delegate_task', 'mcp__t3_code__delegate_task']) {
    const call = { tool_name, tool_input: { task: 'x', target: { providerInstanceId: 'claudeAgent', model: 'claude-opus-4-7' } } };
    assert.match(modelGuard(call).deny, /claude-opus-4-7 is a legacy model/, tool_name);
    assert.match(modelGuard(call, { SISO_MODEL_RULE_TOOLS: join(ruleDir, 'nowhere'), HOME: join(ruleDir, 'nowhere') }).deny,
      /legacy model/, `${tool_name}: denied even when the rule cannot be read`);
    assert.equal(modelGuard(call, { SISO_MODEL_GUARD_ALLOW_LEGACY: '1' }).deny, null, `${tool_name}: the explicit override lifts it`);
    assert.equal(modelGuard({ tool_name, tool_input: { task: 'x', target: { model: 'claude-opus-5-5' } } }).raw, '', `${tool_name}: opus 5.5 allowed`);
  }
  for (const model of ['claude-opus-4-6', 'claude-sonnet-4-6', 'claude-haiku-4-5', 'claude-3-5-sonnet-20241022', 'opus-4.7'])
    assert.match(modelGuard(delegate({ model })).deny, /legacy model/, model);
  for (const model of ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5', 'claude-fable-5-2'])
    assert.equal(modelGuard(delegate({ model })).deny, null, model);
  assert.match(modelGuard({ tool_name: 'Agent', tool_input: { subagent_type: 'x', model: 'claude-opus-4-7' } }).deny, /legacy/);
  assert.match(modelGuard({ tool_name: 'mcp__t3-code__delegate_task', tool_input: 'garbage' }).deny, /could not be read/,
    'a guarded launch with unreadable input is refused');
  assert.match(modelGuard('{"tool_name":"mcp__t3_code__delegate_task","tool_input":{').deny, /could not be read/, 'a truncated guarded payload is refused');
  assert.match(modelGuard({ tool_name: 'Bash', tool_input: { command: `acp-mcp-call t3-code delegate_task '{"target":{"model":"claude-opus-4-7"}}'` } }).deny, /legacy/);
  assert.equal(modelGuard({ tool_name: 'Bash', tool_input: { command: 'echo claude-opus-4-7 delegate_task' } }).raw, '', 'plain Bash is untouched');
  assert.equal(modelGuard({ tool_name: 'Bash', tool_input: { command: `acp-mcp-call t3-code delegate_task '{"target":{"model":"claude-opus-5-5"}}'` } }).raw, '');
});

test('model-guard refuses a name the rule does not know, an alias on a launch too, and notes a launch that names none', () => {
  assert.match(modelGuard(delegate({ provider: 'codex', model: 'gpt-6.1-terra' })).deny, /gpt-6.1-terra names no governed family/);
  assert.match(modelGuard(delegate({ provider: 'claudeAgent', model: 'opus' })).deny, /opus names no version/);
  const unnamed = modelGuard({ tool_name: 'mcp__t3-code__delegate_task', tool_input: { task: 'x' } });
  assert.equal(unnamed.deny, null);
  assert.match(unnamed.note, /names no model/);
});

test('model-guard never denies when the rule cannot be read: missing, crashing, hanging or no python', () => {
  const call = delegate({ provider: 'codex', model: 'gpt-6.2-sol' });
  const cases = {
    'no rule': modelGuard(call, { SISO_MODEL_RULE_TOOLS: join(ruleDir, 'nowhere'), HOME: join(ruleDir, 'nowhere') }),
    crash: modelGuard(call, { FAKE_RULE: 'crash' }),
    'no python': modelGuard(call, { SISO_MODEL_GUARD_PYTHON: join(ruleDir, 'no-python') }),
  };
  const started = Date.now();
  cases.hang = modelGuard(call, { FAKE_RULE: 'hang', SISO_MODEL_GUARD_TIMEOUT_MS: '300' });
  assert.ok(Date.now() - started < 5000, 'a hung rule is cut off well inside the hook timeout');
  for (const [name, result] of Object.entries(cases)) {
    assert.equal(result.deny, null, name);
    assert.match(result.note, /could not be read/, name);
  }
});

test('model-guard is never blind: with no key and no siso-os-live it reads the rule beside siso-route or in ~/Projects/siso-os', () => {
  const byRoute = mkdtempSync(join(tmpdir(), 'guard-home-')), byProjects = mkdtempSync(join(tmpdir(), 'guard-home-'));
  mkdirSync(join(byRoute, '.local', 'bin'), { recursive: true });
  symlinkSync(join(ruleRoot, 'bin', 'siso-route'), join(byRoute, '.local', 'bin', 'siso-route'));
  mkdirSync(join(byProjects, 'Projects'));
  symlinkSync(ruleRoot, join(byProjects, 'Projects', 'siso-os'));
  for (const HOME of [byRoute, byProjects]) {
    assert.match(modelGuard(delegate({ provider: 'codex', model: 'gpt-6.2-sol' }), { HOME, SISO_MODEL_RULE_TOOLS: '' }).deny, /denied/, HOME);
    assert.equal(modelGuard(delegate({ provider: 'claudeAgent', model: 'claude-opus-5-5' }), { HOME, SISO_MODEL_RULE_TOOLS: '' }).raw, '', HOME);
  }
});

// Every model id the fleet's T3 provider instances offer on the Mini (orchestrator_capabilities, 13 Dec 2026).
const FLEET = {
  claudeAgent: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5', 'claude-minimax-m3[1m]', 'claude-gpt-5-6-sol-low[1m]', 'claude-gpt-5-6-sol-max[1m]', 'claude-gpt-5-6-terra-high', 'claude-gpt-5-6-luna-medium'],
  claudeTwo: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  sisoHubClaude: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  claudeThree: ['claude-opus-5-5', 'claude-sonnet-5-5', 'claude-fable-5-2', 'claude-haiku-5-5'],
  codex: ['gpt-6.3-astra', 'gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-astra', 'gpt-6-luna'],
  sisoHubCodex: ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-terra', 'gpt-6.1-sol', 'gpt-6-astra', 'gpt-6-luna'],
  antigravity: ['gemini-4-neon', 'gemini-4-carbon', 'gemini-4-hydrogen', 'gemini-pro-orchestrator-neon', 'claude-opus-5-5', 'claude-sonnet-5-5'],
};

test('model-guard on every fleet model id and provider, against the model rule in this repo', () => {
  const env = { SISO_MODEL_RULE_TOOLS: join(root, '..', '..', 'tools') };
  const OLD = /(^|[-.])sol([-.[]|$)|gpt-6\.2-astra|gpt-6-astra|terra|minimax|claude-gpt/;
  for (const [provider, models] of Object.entries(FLEET)) {
    for (const model of models) {
      const denied = run('hooks/model-guard.mjs', delegate({ provider, model }), [], env).stdout.includes('"permissionDecision":"deny"');
      assert.equal(denied, OLD.test(model), `${provider} ${model}`);
    }
  }
  for (const alias of ['haiku', 'sonnet', 'opus']) {
    assert.equal(run('hooks/model-guard.mjs', { tool_name: 'Agent', tool_input: { subagent_type: 'general-purpose', model: alias } }, [], env).stdout, '', alias);
  }
});

test('subagent-no-ask denies question and secret popups for ALL agents across Claude, Codex, and Antigravity', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const child = { T3CODE_THREAD_ID: 'thread:delegated-task:1' };
  // request_user_input_async is the name Codex 0.17x really calls (37 of 37 Codex questions on the laptop, Nov-Dec 2026).
  for (const tool_name of ['AskUserQuestion', 'mcp__t3-code__ask_question', 'request_user_input', 'request_user_input_async',
    'request_permissions', 'request_secret', 'mcp__t3_code__request_secret']) {
    for (const profile of Object.values(manifest.profiles)) {
      const entries = profile.events.PreToolUse.filter(e => e.hook === 'subagent-no-ask');
      assert.equal(entries.length, 1);
      assert.match(tool_name, new RegExp(entries[0].matcher));
    }
    assert.equal(inputGuard({ tool_name }, child)?.permissionDecision, 'deny');
    assert.equal(inputGuard({ tool_name })?.permissionDecision, 'deny');
  }
  // Deferred tool_call wrapper: denies request_secret / ask_question, allows non-popup tools
  assert.equal(inputGuard({ tool_name: 'mcp__t3-code__tool_call', tool_input: { name: 'request_secret', arguments: {} } })?.permissionDecision, 'deny');
  assert.equal(inputGuard({ tool_name: 'mcp__t3-code__tool_call', tool_input: { name: 'ask_question', arguments: {} } })?.permissionDecision, 'deny');
  assert.equal(inputGuard({ tool_name: 'mcp__t3-code__tool_call', tool_input: { name: 't3_thread_list', arguments: {} } }), undefined);
  assert.equal(inputGuard({ tool_name: 'Read' }, child), undefined);
  assert.equal(inputGuard({ tool_name: 'Read' }), undefined);
  // Codex's non-blocking progress message is not a popup: neither matched nor denied.
  for (const profile of Object.values(manifest.profiles)) {
    const { matcher } = profile.events.PreToolUse.find(e => e.hook === 'subagent-no-ask');
    assert.doesNotMatch('send_message_to_user_async', new RegExp(matcher));
  }
  assert.equal(inputGuard({ tool_name: 'send_message_to_user_async' }), undefined);

  // Antigravity (--agy / toolCall payload): native ask_question + wrapped call_mcp_tool -> tool_call -> request_secret
  for (const payload of [
    { toolCall: { id: '1', name: 'ask_question', args: { questions: [] } } },
    { toolCall: { id: '2', name: 'request_secret', args: {} } },
    { toolCall: { id: '3', name: 'call_mcp_tool', args: { ServerName: 't3-code', ToolName: 'tool_call', Arguments: { name: 'request_secret' } } } },
    { toolCall: { id: '4', name: 'call_mcp_tool', args: { ServerName: 't3-code', ToolName: 'request_secret', Arguments: {} } } },
  ]) {
    const res = run('hooks/subagent-no-ask.mjs', payload, ['--agy']);
    assert.equal(res.status, 0);
    assert.equal(JSON.parse(res.stdout).decision, 'deny');
  }
  const agySafe = run('hooks/subagent-no-ask.mjs', {
    toolCall: { id: '5', name: 'call_mcp_tool', args: { ServerName: 't3-code', ToolName: 'tool_call', Arguments: { name: 't3_environment_links' } } }
  }, ['--agy']);
  assert.equal(agySafe.status, 0);
  assert.deepEqual(JSON.parse(agySafe.stdout), {});
});

function inputGuard(payload, env = {}) {
  const result = run('hooks/subagent-no-ask.mjs', { tool_name: 'request_secret', ...payload }, [], {
    SISO_SUBAGENT: '', CLAUDE_SUBAGENT: '', T3CODE_THREAD_ID: 'human', T3CODE_HOME: fakeHeavyDir, ...env
  });
  assert.equal(result.status, 0);
  return result.stdout ? JSON.parse(result.stdout).hookSpecificOutput : undefined;
}
