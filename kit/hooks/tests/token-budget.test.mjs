import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { evaluateBudget, readLatestUsage, resolveEffectiveWindow } from '../hooks/token-budget.mjs';

const HERE = dirname(fileURLToPath(import.meta.url));
const HOOK = join(HERE, '..', 'hooks', 'token-budget.mjs');

function makeDir() {
  return mkdtempSync(join(tmpdir(), 'token-budget-test-'));
}

function runHook(stdin, env = {}) {
  return execFileSync(process.execPath, [HOOK], {
    input: typeof stdin === 'string' ? stdin : JSON.stringify(stdin),
    encoding: 'utf8',
    env: { ...process.env, SISO_TOKEN_BUDGET_FOOTER: '', CLAUDE_CODE_AUTO_COMPACT_WINDOW: '', ...env },
  });
}

test('disabled by default and fails open on malformed stdin', () => {
  assert.equal(runHook({ transcript_path: '/nonexistent.jsonl' }), '');
  assert.equal(runHook('{broken', { SISO_TOKEN_BUDGET_FOOTER: '1' }), '');
  assert.equal(runHook({ transcript_path: '/nonexistent.jsonl' }, { SISO_TOKEN_BUDGET_FOOTER: '1' }), '');
});

test('computes tokens remaining while skipping sidechain and synthetic records', () => {
  const dir = makeDir();
  try {
    const file = join(dir, 'session.jsonl');
    const lines = [
      JSON.stringify({
        type: 'assistant',
        isSidechain: false,
        message: { model: 'claude-opus-5-6', usage: { input_tokens: 10, cache_read_input_tokens: 120_000, cache_creation_input_tokens: 5_000 } },
      }),
      JSON.stringify({
        type: 'assistant',
        isSidechain: true,
        message: { model: 'claude-opus-5-6', usage: { input_tokens: 999, cache_read_input_tokens: 999, cache_creation_input_tokens: 0 } },
      }),
      JSON.stringify({
        type: 'assistant',
        isSidechain: false,
        message: { model: '<synthetic>', usage: { input_tokens: 500, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 } },
      }),
    ];
    writeFileSync(file, `${lines.join('\n')}\n`, 'utf8');

    const out = runHook(
      { session_id: 's1', transcript_path: file, tool_name: 'Bash' },
      { SISO_TOKEN_BUDGET_FOOTER: '1', CLAUDE_CODE_AUTO_COMPACT_WINDOW: '270000' },
    );
    const parsed = JSON.parse(out);
    assert.equal(parsed.hookSpecificOutput.hookEventName, 'PostToolUse');
    assert.equal(
      parsed.hookSpecificOutput.additionalContext,
      '[budget] tokens remaining: 144,990 / 270,000 (54%)',
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('falls back cleanly when >64 KB tool output follows last assistant usage', () => {
  const dir = makeDir();
  try {
    const file = join(dir, 'big-tail.jsonl');
    const usageLine = JSON.stringify({
      type: 'assistant',
      message: { model: 'claude-sonnet-5-5', usage: { input_tokens: 5, cache_read_input_tokens: 79_995, cache_creation_input_tokens: 0 } },
    });
    const hugeTool = JSON.stringify({ type: 'user', content: 'x'.repeat(80_000) });
    writeFileSync(file, `${usageLine}\n${hugeTool}\n`, 'utf8');

    const latest = readLatestUsage(file);
    assert.deepEqual(latest, { used: 80_000, model: 'claude-sonnet-5-5' });
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});

test('window resolution precedence and threshold/cadence knobs', () => {
  const dir = makeDir();
  try {
    const settings = join(dir, 'settings.json');
    writeFileSync(settings, JSON.stringify({ autoCompactWindow: 270_000 }), 'utf8');

    assert.equal(resolveEffectiveWindow('claude-opus-5-6', { SISO_TOKEN_BUDGET_WINDOW: '180000', CLAUDE_CODE_AUTO_COMPACT_WINDOW: '270000' }, settings), 180_000);
    assert.equal(resolveEffectiveWindow('claude-opus-5-6', { CLAUDE_CODE_AUTO_COMPACT_WINDOW: '250000' }, settings), 250_000);
    assert.equal(resolveEffectiveWindow('claude-opus-5-6', {}, settings), 270_000);
    assert.equal(resolveEffectiveWindow('claude-sonnet-5-5', {}, settings), 200_000);

    const file = join(dir, 'session.jsonl');
    writeFileSync(
      file,
      `${JSON.stringify({ type: 'assistant', message: { model: 'claude-sonnet-5-5', usage: { input_tokens: 100_000 } } })}\n`,
      'utf8',
    );
    const baseEnv = { SISO_TOKEN_BUDGET_FOOTER: '1', SISO_TOKEN_BUDGET_WINDOW: '200000', SISO_STATE_HOME: dir };
    // 50% remaining -> suppressed when BELOW_PCT=40
    assert.equal(evaluateBudget({ session_id: 'c1', transcript_path: file }, { ...baseEnv, SISO_TOKEN_BUDGET_BELOW_PCT: '40' }, settings), null);
    // Cadence EVERY=2 -> suppressed on call 1, emitted on call 2
    assert.equal(evaluateBudget({ session_id: 'c2', transcript_path: file }, { ...baseEnv, SISO_TOKEN_BUDGET_EVERY: '2' }, settings), null);
    assert.match(
      evaluateBudget({ session_id: 'c2', transcript_path: file }, { ...baseEnv, SISO_TOKEN_BUDGET_EVERY: '2' }, settings) || '',
      /100,000 \/ 200,000 \(50%\)/,
    );
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
});
