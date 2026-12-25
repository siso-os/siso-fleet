// lead-memory on a resume, and the record block under its cap with doing rows first (Agent OS v1 sprint 1:
// INV-03, INV-04; review-v1-opus findings 1 and 2). Run: node --test hooks/
import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';

const here = import.meta.dirname;
const hook = resolve(here, '..', 'hooks', 'lead-memory.mjs');
const manifest = JSON.parse(readFileSync(resolve(here, '..', 'hooks.manifest.json'), 'utf8'));
const RECORD_CAP = Number(readFileSync(hook, 'utf8').match(/const RECORD_CAP = (\d+)/)[1]);
const ROW_CAP = Number(readFileSync(hook, 'utf8').match(/const ROW_CAP = (\d+)/)[1]);
const HEAD = '| # | Task | Who | Status | Evidence | Updated |\n|---|---|---|---|---|---|\n';

function lead(record, source = 'compact') {
  const dir = mkdtempSync(join(tmpdir(), 'lead-memory-test-'));
  const file = join(dir, 'lead.md');
  writeFileSync(file, `# Lead\n\n## Memory\nOwner: "keep the flow"\n\n## Record\n${HEAD}${record}`);
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Test lead', thread: 'lead-x', memory: [file], record: file }] }));
  const env = { ...process.env, T3CODE_THREAD_ID: 'lead-x', SISO_LEADS_FILE: registry, SISO_OBJECTIVES_FILE: join(dir, 'none.md') };
  const run = spawnSync(process.execPath, [hook], { input: JSON.stringify({ hook_event_name: 'SessionStart', source }), encoding: 'utf8', env });
  assert.equal(run.status, 0, run.stderr);
  const context = JSON.parse(run.stdout).hookSpecificOutput.additionalContext;
  const block = context.slice(context.indexOf('## Task record:'));
  return { context, block: block.slice(block.indexOf('\n') + 1) };
}

const row = (n, status, words = 10) => `| ${n} | task ${n} ${'word '.repeat(words)}end${n} | me | ${status} | ev${n} | 5 Dec |\n`;
const rowsOf = (block) => block.split('\n').filter((l) => /^\| \d+ \|/.test(l));

test('the claude matcher includes resume, and a SessionStart resume gets the lead its memory and owner.md pointer', () => {
  const matcher = manifest.profiles.claude.events.SessionStart.find((e) => e.hook === 'lead-memory').matcher;
  for (const source of ['startup', 'resume', 'clear', 'compact']) assert.match(source, new RegExp(matcher), source);
  const { context } = lead(row(1, 'doing'), 'resume');
  assert.match(context, /You are Test lead, a standing lead \(hook lead-memory, on resume\)/);
  assert.match(context, /profile\/owner\.md/);
  assert.match(context, /keep the flow/);
  assert.match(context, /task 1 /);
});

test('ad-hoc threads get zero bytes even when OBJECTIVES.md sits in cwd', () => {
  const dir = mkdtempSync(join(tmpdir(), 'lead-memory-adhoc-'));
  writeFileSync(join(dir, 'OBJECTIVES.md'), '# House Objectives\nLots of standing context.\n');
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Other lead', thread: 'lead-other', memory: [] }] }));
  const env = { ...process.env, T3CODE_THREAD_ID: 'adhoc-thread-1', SISO_LEADS_FILE: registry };
  delete env.SISO_OBJECTIVES_FILE;
  const run = spawnSync(process.execPath, [hook], {
    input: JSON.stringify({ hook_event_name: 'SessionStart', source: 'startup', cwd: dir }),
    encoding: 'utf8',
    env,
  });
  assert.equal(run.status, 0, run.stderr);
  assert.equal(run.stdout.trim(), '', 'ad-hoc thread should not get OBJECTIVES.md injected');
});

test('doing rows come before every other open row, in record order; done rows are left out', () => {
  const { block } = lead(row(1, 'waiting: a merge') + row(2, 'done') + row(3, '**doing**') + row(4, 'not started') + row(5, 'doing: next 09:00Z'));
  assert.deepEqual(rowsOf(block).map((l) => l.split('|')[1].trim()), ['3', '5', '1', '4']);
});

test('a long row is capped at ROW_CAP and keeps its Status, Evidence and Updated cells', () => {
  const { block } = lead(row(7, 'doing', 600));
  const [line] = rowsOf(block);
  assert.ok(line.length <= ROW_CAP, `${line.length}`);
  assert.match(line, /…/);
  assert.match(line, /\| me \| doing \| ev7 \| 5 Dec \|$/);
});

test('14 long rows all fit under RECORD_CAP with nothing cut', () => {
  const { block } = lead(Array.from({ length: 14 }, (_, i) => row(i + 1, i % 2 ? 'doing' : 'waiting', 300)).join(''));
  assert.equal(rowsOf(block).length, 14);
  assert.ok(block.length <= RECORD_CAP, `${block.length}`);
  assert.doesNotMatch(block, /cut from the end/);
});

test('over the cap: rows that are not doing are cut from the end, every doing row stays, and the cut is counted', () => {
  const rows = Array.from({ length: 20 }, (_, i) => row(i + 1, i < 6 ? 'waiting' : i < 14 ? 'doing' : 'not started', 300));
  const { block } = lead(rows.join(''));
  const kept = rowsOf(block).map((l) => Number(l.split('|')[1]));
  assert.deepEqual(kept.slice(0, 8), [7, 8, 9, 10, 11, 12, 13, 14], 'all eight doing rows, first');
  const cut = 20 - kept.length;
  assert.ok(cut > 0);
  assert.deepEqual(kept.slice(8), [1, 2, 3, 4, 5, 6, 15, 16, 17, 18, 19, 20].slice(0, 12 - cut), 'cut from the end');
  assert.match(block, new RegExp(`… \\(${cut} rows not doing cut from the end to stay under ${RECORD_CAP} characters`));
  assert.ok(block.slice(0, block.lastIndexOf('\n…')).length <= RECORD_CAP);
});

// SA-19: a long OBJECTIVES.md / memory file was cut mid-sentence at 5000 / 7000 characters with no word on what went.
function objectivesRun(text) {
  const dir = mkdtempSync(join(tmpdir(), 'lead-memory-obj-'));
  const obj = join(dir, 'OBJECTIVES.md');
  writeFileSync(obj, text);
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Test lead', thread: 'lead-x', memory: [] }] }));
  const env = { ...process.env, T3CODE_THREAD_ID: 'lead-x', SISO_LEADS_FILE: registry, SISO_OBJECTIVES_FILE: obj };
  const run = spawnSync(process.execPath, [hook], { input: JSON.stringify({ hook_event_name: 'SessionStart', source: 'startup' }), encoding: 'utf8', env });
  assert.equal(run.status, 0, run.stderr);
  const context = JSON.parse(run.stdout).hookSpecificOutput.additionalContext;
  const start = context.indexOf('\n') + 1;
  const end = context.indexOf('\n\nYou are Test lead');
  return context.slice(start, end);
}
const section = (n, sentences) => `## Section ${n}: wall ${n}\n${`Rule ${n} says never do the forbidden thing number ${n}. `.repeat(sentences)}\n\n`;

test('the caps are 10000 for OBJECTIVES.md and memory', () => {
  const src = readFileSync(hook, 'utf8');
  assert.equal(Number(src.match(/const OBJECTIVES_CAP = (\d+)/)[1]), 10000);
  assert.equal(Number(src.match(/const MEMORY_CAP = (\d+)/)[1]), 10000);
});

test('a file under the cap loads whole, with no cut notice', () => {
  const text = `# House Objectives\n\n${section(1, 20)}${section(2, 20)}`;
  assert.ok(text.length < 10000);
  const body = objectivesRun(text);
  assert.equal(body, text);
  assert.doesNotMatch(body, /cut at/);
});

test('a 12 KB file is cut at a heading boundary and the notice lists every dropped ## heading', () => {
  let text = '# House Objectives\n\nIntro line.\n\n';
  for (let n = 1; n <= 8; n += 1) text += section(n, 28); // 8 sections of about 1.5 KB
  assert.ok(text.length > 11000 && text.length < 13000, `${text.length}`);
  const body = objectivesRun(text);
  const m = body.match(/\n… \(cut at section boundary; dropped sections: (.+) — open file for the rest\)$/);
  assert.ok(m, body.slice(-300));
  const kept = body.slice(0, m.index);
  assert.ok(kept.length <= 10000, `${kept.length}`);
  const keptHeads = [...kept.matchAll(/^## (.+)$/gm)].map((x) => x[1]);
  const droppedHeads = m[1].split('; ');
  const allHeads = [...text.matchAll(/^## (.+)$/gm)].map((x) => x[1]);
  assert.deepEqual([...keptHeads, ...droppedHeads], allHeads, 'kept + dropped is every heading, once, in order');
  assert.ok(droppedHeads.length >= 1 && droppedHeads.includes('Section 8: wall 8'));
  assert.ok(text.startsWith(kept), 'the kept part is an exact prefix of the file');
  assert.match(kept, /forbidden thing number \d+\.$/, 'ends on a whole sentence, not mid-sentence');
  assert.doesNotMatch(body, /cut at \d+ characters/);
});

test('a ## line inside a code fence is not a section boundary', () => {
  const fence = `## Fenced\n\`\`\`\n## not a heading\n${'x'.repeat(200)}\n\`\`\`\n\n`;
  let text = `# Top\n\n${fence}`;
  for (let n = 1; n <= 8; n += 1) text += section(n, 28);
  const body = objectivesRun(text);
  const m = body.match(/dropped sections: (.+) — open file/);
  assert.ok(m);
  assert.ok(!m[1].split('; ').includes('not a heading'));
});

test('when the first ## section alone is over the cap the cut is at a line break and says so', () => {
  const text = `# Top\n\n## Only walls\n${'A whole line of walls here.\n'.repeat(500)}\n## Later\nmore\n`;
  assert.ok(text.length > 10000);
  const body = objectivesRun(text);
  assert.match(body, /\n… \(cut at a line break inside "Only walls"; dropped sections: Later — open file for the rest\)$/);
  assert.match(body.slice(0, body.lastIndexOf('\n…')), /walls here\.$/);
});

test('a lead\'s memory file over the cap is cut the same way, listing what went', () => {
  const dir = mkdtempSync(join(tmpdir(), 'lead-memory-mem-'));
  const file = join(dir, 'BRAIN.md');
  let text = '# Brain\n\n';
  for (let n = 1; n <= 8; n += 1) text += section(n, 28);
  writeFileSync(file, text);
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [{ name: 'Test lead', thread: 'lead-x', memory: [file] }] }));
  const env = { ...process.env, T3CODE_THREAD_ID: 'lead-x', SISO_LEADS_FILE: registry, SISO_OBJECTIVES_FILE: join(dir, 'none.md') };
  const run = spawnSync(process.execPath, [hook], { input: JSON.stringify({ hook_event_name: 'SessionStart', source: 'startup' }), encoding: 'utf8', env });
  const context = JSON.parse(run.stdout).hookSpecificOutput.additionalContext;
  assert.match(context, /cut at section boundary; dropped sections: .*Section 8: wall 8 — open file for the rest/);
});

// Antigravity (--agy), skipObjectives and wakeHeaderCmd. Generic fixtures only (ACME house, temp dirs).
function agyFixture(opts = {}) {
  const { skipObjectives = true, wakeHeaderCmd } = opts;
  const dir = mkdtempSync(join(tmpdir(), 'lead-memory-agy-'));
  const file = join(dir, 'lead.md');
  writeFileSync(file, `# ACME charter\n\n## Memory\nACME rule: ship small\n\n## Record\n${HEAD}| 1 | ACME widget | lead | doing | pr | today |\n| 2 | ACME old | lead | done | pr | today |\n`);
  const objectives = join(dir, 'OBJECTIVES.md');
  writeFileSync(objectives, '# ACME house objectives\nQUARANTINED-OBJECTIVES-MARKER\n');
  const lead = { name: 'ACME · 00 · Standing Owner', thread: 'acme-lead', house: 'ACME', memory: [file], record: file };
  if (!('skipObjectives' in opts) || opts.skipObjectives !== undefined) lead.skipObjectives = skipObjectives;
  if (wakeHeaderCmd !== undefined) lead.wakeHeaderCmd = wakeHeaderCmd;
  const registry = join(dir, 'fleet.json');
  writeFileSync(registry, JSON.stringify({ leads: [lead] }));
  const env = { ...process.env, T3CODE_THREAD_ID: 'acme-lead', SISO_LEADS_FILE: registry, SISO_OBJECTIVES_FILE: objectives,
    SISO_STATE_HOME: join(dir, 'state') };
  const artifacts = join(dir, 'artifacts');
  const call = (payload, { agy = true, envOver = {} } = {}) => {
    const run = spawnSync(process.execPath, [hook, ...(agy ? ['--agy'] : [])], { input: JSON.stringify(payload), encoding: 'utf8', env: { ...env, ...envOver } });
    assert.equal(run.status, 0, run.stderr);
    return run.stdout;
  };
  return { dir, artifacts, call };
}
const WAKE = [process.execPath, '-e', "console.log('ACME-WAKE ' + Date.now())"];
const injected = (stdout) => {
  const out = JSON.parse(stdout);
  assert.deepEqual(Object.keys(out).filter((k) => k !== 'injectSteps'), [], `only injectSteps allowed: ${stdout.slice(0, 200)}`);
  return (out.injectSteps || []).map((step) => {
    assert.deepEqual(Object.keys(step), ['systemMessage']);
    assert.deepEqual(Object.keys(step.systemMessage), ['systemMessage']);
    return step.systemMessage.systemMessage;
  });
};

test('--agy on a non-lead thread prints {} (0 injected steps)', () => {
  const { call } = agyFixture({ wakeHeaderCmd: WAKE });
  for (const payload of [{ hookEventName: 'SessionStart' }, { hookEventName: 'PreInvocation', invocationNum: 0, initialNumSteps: 0, conversationId: 'c-0' }]) {
    const out = call(payload, { envOver: { T3CODE_THREAD_ID: 'ad-hoc-chat' } });
    assert.equal(out, '{}');
  }
  assert.equal(call({ hookEventName: 'SessionStart' }, { envOver: { T3CODE_THREAD_ID: '' } }), '{}');
});

test('--agy SessionStart: skipObjectives drops OBJECTIVES.md; injectSteps carries wake header, charter and open rows only', () => {
  const { call } = agyFixture({ wakeHeaderCmd: WAKE });
  const out = call({ hookEventName: 'SessionStart', conversationId: 'c-1' });
  assert.ok(!/hookSpecificOutput|additionalContext/.test(out), 'no Claude wire keys under --agy');
  const steps = injected(out);
  assert.equal(steps.length, 1);
  const [text] = steps;
  assert.match(text, /^## Live Wake Header\nACME-WAKE \d+/);
  assert.match(text, /ACME · 00 · Standing Owner/);
  assert.match(text, /ACME rule: ship small/);
  assert.match(text, /ACME widget/);
  assert.doesNotMatch(text, /ACME old/, 'done rows stay out');
  assert.doesNotMatch(text, /QUARANTINED-OBJECTIVES-MARKER|House Objectives/);
});

test('--agy PreInvocation mid-turn (invocationNum 1) prints {}', () => {
  const { call, artifacts } = agyFixture({ wakeHeaderCmd: WAKE });
  assert.equal(call({ hookEventName: 'PreInvocation', invocationNum: 1, initialNumSteps: 40, conversationId: 'c-2', artifactDirectoryPath: artifacts }), '{}');
  assert.equal(call({ invocationNum: 3, initialNumSteps: 0, conversationId: 'c-new' }), '{}', 'even on a conversation never seen');
});

test('--agy PreInvocation: full bundle first, wake header alone on the next turn, full again after compaction', () => {
  const { call, artifacts } = agyFixture({ wakeHeaderCmd: WAKE });
  const turn = (initialNumSteps) => injected(call({ hookEventName: 'PreInvocation', invocationNum: 0, initialNumSteps, conversationId: 'c-3', artifactDirectoryPath: artifacts }));
  const first = turn(30);
  assert.equal(first.length, 1);
  assert.match(first[0], /## Live Wake Header/);
  assert.match(first[0], /ACME · 00 · Standing Owner[\s\S]*ACME widget/);
  const state = JSON.parse(readFileSync(join(artifacts, 'scratch', '.lead-memory-state.json'), 'utf8'));
  assert.equal(state.conversationId, 'c-3');
  assert.equal(state.lastInitialNumSteps, 30);
  assert.ok(state.lastFullInjectAtMs > 0);

  const second = turn(40);
  assert.equal(second.length, 1);
  assert.match(second[0], /^## Live Wake Header\nACME-WAKE \d+$/, 'wake header only, no charter repeat');

  const compacted = turn(2); // 40 -> 2: the conversation was compacted
  assert.match(compacted[0], /## Live Wake Header/);
  assert.match(compacted[0], /on compact/);
  assert.match(compacted[0], /ACME · 00 · Standing Owner[\s\S]*ACME rule: ship small[\s\S]*ACME widget/);
  assert.doesNotMatch(compacted[0], /QUARANTINED-OBJECTIVES-MARKER/);

  assert.match(turn(5)[0], /^## Live Wake Header\nACME-WAKE \d+$/);
  assert.match(turn(0)[0], /ACME widget/, 'a reset (0 steps) re-injects the full bundle');
});

test('--agy PreInvocation without artifactDirectoryPath keeps state under SISO_STATE_HOME; no wake command means {} on later turns', () => {
  const { call, dir } = agyFixture({});
  const turn = (n) => call({ hookEventName: 'PreInvocation', invocationNum: 0, initialNumSteps: n, conversationId: 'c/4' });
  assert.match(injected(turn(3))[0], /ACME widget/);
  assert.ok(readFileSync(join(dir, 'state', 'lead-memory-agy', 'c_4.json'), 'utf8').includes('"lastInitialNumSteps": 3'));
  assert.equal(turn(9), '{}');
});

test('wakeHeaderCmd fails open (missing binary, non-zero exit) and is capped at 3072 UTF-8 bytes', () => {
  for (const cmd of [['/nonexistent/acme-wake'], 'exit 3', [process.execPath, '-e', 'setTimeout(() => {}, 5000)']]) {
    const { call } = agyFixture({ wakeHeaderCmd: cmd });
    const [text] = injected(call({ hookEventName: 'SessionStart' }));
    assert.doesNotMatch(text, /Live Wake Header/);
    assert.match(text, /ACME widget/);
  }
  const { call } = agyFixture({ wakeHeaderCmd: "printf 'é%.0s' $(seq 1 4000)" });
  const [text] = injected(call({ hookEventName: 'SessionStart' }));
  const header = text.slice('## Live Wake Header\n'.length, text.indexOf('\n\n'));
  assert.ok(Buffer.byteLength(header, 'utf8') <= 3072, `${Buffer.byteLength(header, 'utf8')} bytes`);
  assert.ok(!header.includes('\uFFFD'), 'never cut inside a character');
  assert.match(header, /^é+…$/);
});

test('Claude/Codex (no --agy): additionalContext wire kept, OBJECTIVES.md still injected unless skipObjectives, wake header honored', () => {
  const unset = agyFixture({ skipObjectives: undefined });
  const ctx = JSON.parse(unset.call({ hook_event_name: 'SessionStart', source: 'startup' }, { agy: false })).hookSpecificOutput;
  assert.equal(ctx.hookEventName, 'SessionStart');
  assert.match(ctx.additionalContext, /## House Objectives:[\s\S]*QUARANTINED-OBJECTIVES-MARKER/);
  assert.match(ctx.additionalContext, /ACME widget/);

  const skipped = agyFixture({ wakeHeaderCmd: WAKE });
  const out = JSON.parse(skipped.call({ hook_event_name: 'SessionStart', source: 'compact' }, { agy: false }));
  assert.ok(!('injectSteps' in out));
  assert.match(out.hookSpecificOutput.additionalContext, /^## Live Wake Header\nACME-WAKE \d+/);
  assert.doesNotMatch(out.hookSpecificOutput.additionalContext, /QUARANTINED-OBJECTIVES-MARKER/);

  assert.equal(skipped.call({ hook_event_name: 'SessionStart' }, { agy: false, envOver: { T3CODE_THREAD_ID: 'ad-hoc' } }), '', 'ad-hoc: nothing');
});
