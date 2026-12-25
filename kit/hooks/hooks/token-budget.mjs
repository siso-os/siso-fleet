#!/usr/bin/env node
// Opt-in PostToolUse hook: appends a lightweight remaining-context-budget footer to tool results.
// Gated OFF by default (SISO_TOKEN_BUDGET_FOOTER=1) pending blinded-eval proof (siso how 13).
// Appends only at the tail of the prompt via PostToolUse additionalContext (zero prompt-cache prefix invalidation).
import { closeSync, fstatSync, openSync, readFileSync, readSync, realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { additionalContext, readJsonLinesReverse, readPayload, safeId, stateRoot, writeJsonAtomic } from './lib/common.mjs';

const TAIL_BYTES = 65536;
const DEFAULT_WINDOW = 200_000;

export function modelContextWindow(model) {
  const m = String(model || '').toLowerCase();
  if (m.includes('[1m]') || /claude-opus-5-[56]/.test(m)) return 1_000_000;
  return DEFAULT_WINDOW;
}

export function resolveEffectiveWindow(model, env = process.env, settingsPath = join(homedir(), '.claude', 'settings.json')) {
  const explicit = Number.parseInt(env.SISO_TOKEN_BUDGET_WINDOW || '', 10);
  if (Number.isFinite(explicit) && explicit > 0) return explicit;

  const modelWin = modelContextWindow(model);
  const envCompact = Number.parseInt(env.CLAUDE_CODE_AUTO_COMPACT_WINDOW || '', 10);
  if (Number.isFinite(envCompact) && envCompact > 0) return Math.min(modelWin, envCompact);

  try {
    const raw = JSON.parse(readFileSync(settingsPath, 'utf8'));
    const compact = Number(raw?.autoCompactWindow ?? raw?.env?.CLAUDE_CODE_AUTO_COMPACT_WINDOW);
    if (Number.isFinite(compact) && compact > 0) return Math.min(modelWin, compact);
  } catch {
    // Missing or unreadable settings file; fall back to model window.
  }
  return modelWin;
}

function extractUsageRecord(obj) {
  if (!obj || obj.type !== 'assistant' || obj.isSidechain === true) return null;
  const msg = obj.message;
  if (!msg || !msg.usage || msg.model === '<synthetic>') return null;
  const u = msg.usage;
  const used = (u.input_tokens ?? 0) + (u.cache_read_input_tokens ?? 0) + (u.cache_creation_input_tokens ?? 0);
  if (!Number.isFinite(used) || used <= 0) return null;
  return { used, model: msg.model || '' };
}

export function readLatestUsage(transcriptPath) {
  if (!transcriptPath) return null;
  let fd;
  try {
    fd = openSync(transcriptPath, 'r');
    const size = fstatSync(fd).size;
    if (size === 0) return null;
    const len = Math.min(size, TAIL_BYTES);
    const buf = Buffer.alloc(len);
    readSync(fd, buf, 0, len, size - len);
    const lines = buf.toString('utf8').split('\n');
    // Drop the potentially bisected first line when reading from mid-file.
    const startIdx = size > len ? 1 : 0;
    for (let i = lines.length - 1; i >= startIdx; i -= 1) {
      const line = lines[i];
      if (!line || !line.includes('"usage"')) continue;
      try {
        const rec = extractUsageRecord(JSON.parse(line));
        if (rec) return rec;
      } catch {
        // Skip malformed or partial line.
      }
    }
  } catch {
    return null;
  } finally {
    if (fd !== undefined) closeSync(fd);
  }

  // Fallback for turns with >64 KB tool payloads between the last assistant turn and EOF.
  for (const obj of readJsonLinesReverse(transcriptPath, 262144)) {
    const rec = extractUsageRecord(obj);
    if (rec) return rec;
  }
  return null;
}

function nextCallCount(sessionId, env) {
  const dir = join(env.SISO_STATE_HOME || stateRoot(), 'token-budget');
  const file = join(dir, `${safeId(sessionId)}.json`);
  let count = 0;
  try {
    count = Number(JSON.parse(readFileSync(file, 'utf8')).count) || 0;
  } catch {
    count = 0;
  }
  count += 1;
  try {
    writeJsonAtomic(file, { count });
  } catch {
    // Non-fatal: cadence tracking fails open.
  }
  return count;
}

export function formatBudgetFooter(used, window) {
  const remaining = Math.max(0, window - used);
  const pct = Math.max(0, Math.min(100, Math.round((remaining / window) * 100)));
  return `[budget] tokens remaining: ${remaining.toLocaleString('en-US')} / ${window.toLocaleString('en-US')} (${pct}%)`;
}

export function evaluateBudget(input, env = process.env, settingsPath) {
  if (env.SISO_TOKEN_BUDGET_FOOTER !== '1') return null;
  if (!input || !input.transcript_path) return null;

  const latest = readLatestUsage(input.transcript_path);
  if (!latest) return null;

  const window = resolveEffectiveWindow(latest.model, env, settingsPath);
  const remaining = Math.max(0, window - latest.used);
  const pct = Math.max(0, Math.min(100, Math.round((remaining / window) * 100)));

  const belowPct = Number.parseInt(env.SISO_TOKEN_BUDGET_BELOW_PCT || '100', 10);
  const every = Math.max(1, Number.parseInt(env.SISO_TOKEN_BUDGET_EVERY || '1', 10) || 1);

  if (Number.isFinite(belowPct) && pct > belowPct) return null;
  if (every > 1) {
    const count = nextCallCount(input.session_id || 'default', env);
    if (count % every !== 0) return null;
  }
  return formatBudgetFooter(latest.used, window);
}

async function main() {
  if (process.env.SISO_TOKEN_BUDGET_FOOTER !== '1') return;
  const input = await readPayload();
  const msg = evaluateBudget(input, process.env);
  if (msg) additionalContext('PostToolUse', msg);
}

const isEntry = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isEntry) {
  main().catch(() => {});
}
