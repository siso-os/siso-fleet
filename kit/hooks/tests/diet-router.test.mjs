import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const ROUTER = join(ROOT, 'kit/hooks/hooks/diet-router.mjs');
const HOOK = join(ROOT, 'bin/siso-diet-hook');

function runRouter(payload, extraEnv = {}) {
  const env = { ...process.env, PATH: `${join(ROOT, 'bin')}:${process.env.PATH || ''}`, ...extraEnv };
  delete env.SISO_DIET_RAW;
  if (!('SISO_DIET_HOOK' in extraEnv)) delete env.SISO_DIET_HOOK;
  const res = spawnSync(process.execPath, [ROUTER], {
    input: JSON.stringify(payload),
    encoding: 'utf8',
    env,
  });
  assert.equal(res.status, 0, res.stderr);
  return res.stdout ? JSON.parse(res.stdout) : null;
}

test('cd prefix parity: $VAR, semicolon, and newline spill rewrites pass checkedRewrite', () => {
  for (const cmd of [
    'cd $HOME/p && git status',
    "cd /tmp; sed -n '1,5p' a",
    'cd /tmp\ncat a\ncat b',
  ]) {
    const out = runRouter({ tool_name: 'Bash', tool_input: { command: cmd } }, { SISO_DIET_HOOK: HOOK });
    assert.ok(out?.hookSpecificOutput?.updatedInput?.command?.includes('siso-spill'), `dropped rewrite for: ${cmd}`);
  }
});

test('cd prefix still rejects command substitution inside double quotes', () => {
  const out = runRouter(
    { tool_name: 'Bash', tool_input: { command: 'cd "$(pwd)" && cat x' } },
    { SISO_DIET_HOOK: HOOK },
  );
  assert.equal(out, null);
});

test('fast-path handles Grep and no-op Bash without spawning python', () => {
  const ident = runRouter({ tool_name: 'Grep', tool_input: { pattern: 'loadUser' } });
  assert.match(ident?.hookSpecificOutput?.additionalContext || '', /siso-codegraph find loadUser/);

  assert.equal(runRouter({ tool_name: 'Grep', tool_input: { pattern: 'foo.*bar' } }), null);
  assert.equal(runRouter({ tool_name: 'Grep', tool_input: { pattern: 'loadUser', path: 'config/.env.local' } }), null);

  for (const cmd of ['git commit -m fix', 'git -C /tmp push origin main', 'mkdir -p /tmp/x', 'ssh worker hostname']) {
    assert.equal(runRouter({ tool_name: 'Bash', tool_input: { command: cmd } }), null, cmd);
  }
});

test('fast-path never bypasses repo_guard or advisory sleep/grep rules', () => {
  const denied = runRouter({ tool_name: 'Bash', tool_input: { command: 'gh repo create sisodias/unregistered-xyz' } }, { SISO_DIET_HOOK: HOOK });
  assert.equal(denied, null); // diet-router never forwards deny; fails open safely

  const sleepHint = runRouter({ tool_name: 'Bash', tool_input: { command: 'sleep 30' } }, { SISO_DIET_HOOK: HOOK });
  assert.match(sleepHint?.hookSpecificOutput?.additionalContext || '', /sleep polling/);

  const grepOut = runRouter({ tool_name: 'Bash', tool_input: { command: 'grep -rn TODO src' } }, { SISO_DIET_HOOK: HOOK });
  assert.match(grepOut?.hookSpecificOutput?.additionalContext || '', /prefer `rg`/);
  assert.match(grepOut?.hookSpecificOutput?.updatedInput?.command || '', /siso-spill/);
});

test('large unbounded Read of a .diff/.txt gets a non-blocking slice hint; bounded or small Reads stay silent', () => {
  const dir = mkdtempSync(join(tmpdir(), 'diet-read-'));
  const big = join(dir, 'change.diff');
  const small = join(dir, 'small.diff');
  writeFileSync(big, '+ some changed line of reasonable width here\n'.repeat(900));
  writeFileSync(small, '+ tiny\n');
  const hint = runRouter({ tool_name: 'Read', tool_input: { file_path: big } }, { SISO_DIET_HOOK: HOOK });
  const hs = hint?.hookSpecificOutput;
  assert.match(hs?.additionalContext || '', /offset\+limit/);
  assert.equal(hs?.permissionDecision, undefined);
  assert.equal(hs?.updatedInput, undefined);
  for (const ti of [{ file_path: big, limit: 100 }, { file_path: big, offset: 5 }, { file_path: small }]) {
    assert.equal(runRouter({ tool_name: 'Read', tool_input: ti }, { SISO_DIET_HOOK: HOOK }), null, JSON.stringify(ti));
  }
});
