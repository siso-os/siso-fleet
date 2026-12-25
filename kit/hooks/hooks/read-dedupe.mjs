#!/usr/bin/env node
// Opt-in hook: detects unchanged file re-reads within one session to cut redundant Read input tokens
// (BM-CTX-OUTPUT-REREAD 29.1% Codex, BM-CTX-READ-WHOLE 4.64% Claude).
// Gated OFF by default (SISO_READ_DEDUPE=1 emits tail pointer hint; SISO_READ_DEDUPE=shadow records
// hit metrics only; SISO_DIET_RAW=1 bypasses). Never stores file contents, never denies/blocks,
// skips secret paths, and clears state on Write/Edit/MultiEdit or SessionStart compact (S19-060).
import { readFileSync, realpathSync, rmSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { additionalContext, readPayload, safeId, stateRoot, stripToolName, writeJsonAtomic } from './lib/common.mjs';

const SECRET_PATH = /(?:^|\/)(?:\.env[^/]*|\.credentials|\.ssh|\.gnupg|\.aws|secrets?|credentials?|id_[a-z0-9]+)(?:\/|$)|\.(?:pem|key|p12|pfx|keystore)$|secret|credential|token|passw/i;
const READ_TOOLS = new Set(['Read', 'read_file']);
const MUTATE_TOOLS = new Set(['Write', 'Edit', 'MultiEdit', 'write_file', 'edit_file', 'NotebookEdit']);
const MAX_ENTRIES = 256;

function modeOf(env) {
  if (env.SISO_DIET_RAW === '1') return 'off';
  const raw = String(env.SISO_READ_DEDUPE || '').trim().toLowerCase();
  if (raw === '1' || raw === 'true' || raw === 'on') return 'hint';
  if (raw === 'shadow') return 'shadow';
  return 'off';
}

function stateFile(sessionId, env) {
  return join(env.SISO_STATE_HOME || stateRoot(), 'read-dedupe', `${safeId(sessionId)}.json`);
}

function loadState(file) {
  try {
    const data = JSON.parse(readFileSync(file, 'utf8'));
    if (data && typeof data === 'object' && data.reads && typeof data.reads === 'object') {
      return { reads: data.reads, dedupeHits: Number(data.dedupeHits) || 0 };
    }
  } catch {
    // Missing or malformed state starts fresh.
  }
  return { reads: {}, dedupeHits: 0 };
}

function normalizeTargetPath(toolInput, cwd) {
  const raw = toolInput?.file_path ?? toolInput?.Path ?? toolInput?.path ?? '';
  if (typeof raw !== 'string' || !raw.trim()) return null;
  if (SECRET_PATH.test(raw)) return null;
  const full = resolve(cwd || process.cwd(), raw);
  if (SECRET_PATH.test(full)) return null;
  return full;
}

function rangeOf(toolInput) {
  const start = Number(toolInput?.offset ?? toolInput?.StartLine ?? 0) || 0;
  const end = Number(toolInput?.limit ?? toolInput?.EndLine ?? 0) || 0;
  return `${start}:${end}`;
}

function pruneReads(reads) {
  const keys = Object.keys(reads);
  if (keys.length <= MAX_ENTRIES) return reads;
  const kept = keys
    .map((k) => [k, reads[k]])
    .sort((a, b) => (Number(b[1]?.at) || 0) - (Number(a[1]?.at) || 0))
    .slice(0, MAX_ENTRIES);
  return Object.fromEntries(kept);
}

export function evaluateReadDedupe(payload, env = process.env, nowMs = Date.now()) {
  const mode = modeOf(env);
  if (mode === 'off' || !payload || typeof payload !== 'object') return null;

  const sessionId = payload.session_id || payload.sessionId;
  if (!sessionId) return null;
  const file = stateFile(sessionId, env);
  const eventName = String(payload.hook_event_name || payload.event || 'PreToolUse');

  // S19-060: after compaction the model no longer has earlier read contents; wipe seen map.
  if (eventName === 'SessionStart' && String(payload.source || '').toLowerCase() === 'compact') {
    try { rmSync(file, { force: true }); } catch { /* ignore */ }
    return { action: 'cleared', reason: 'compact' };
  }

  const tool = stripToolName(payload.tool_name || payload.tool || '');
  const target = normalizeTargetPath(payload.tool_input, payload.cwd);
  if (!target) return null;

  const state = loadState(file);

  if (MUTATE_TOOLS.has(tool)) {
    let changed = false;
    for (const key of Object.keys(state.reads)) {
      if (state.reads[key]?.path === target) {
        delete state.reads[key];
        changed = true;
      }
    }
    if (changed) writeJsonAtomic(file, state);
    return { action: 'invalidated', path: target };
  }

  if (!READ_TOOLS.has(tool)) return null;

  let stat;
  try {
    stat = statSync(target);
    if (!stat.isFile()) return null;
  } catch {
    return null;
  }

  const range = rangeOf(payload.tool_input);
  const key = `${target}#${range}`;
  const prev = state.reads[key];
  const mtimeMs = Math.trunc(stat.mtimeMs);
  const size = stat.size;

  if (prev && prev.mtimeMs === mtimeMs && prev.size === size) {
    state.dedupeHits += 1;
    state.reads[key] = { ...prev, at: nowMs, hits: (Number(prev.hits) || 0) + 1 };
    writeJsonAtomic(file, state);
    if (mode === 'shadow') return { action: 'shadow-hit', path: target, range, dedupeHits: state.dedupeHits };
    const scope = range === '0:0' ? 'whole file' : `range ${range}`;
    return {
      action: 'hint',
      eventName,
      message: `siso-read-dedupe: '${target}' (${scope}, ${size} B) is unchanged since your earlier read in this session; reuse that context or pass SISO_DIET_RAW=1 / narrower offset+limit.`,
    };
  }

  state.reads[key] = { path: target, range, mtimeMs, size, at: nowMs, hits: 0 };
  state.reads = pruneReads(state.reads);
  writeJsonAtomic(file, state);
  return { action: 'recorded', path: target, range };
}

async function main() {
  const payload = await readPayload();
  const result = evaluateReadDedupe(payload, process.env);
  if (result?.action === 'hint' && result.message) {
    additionalContext(result.eventName || 'PreToolUse', result.message);
  }
}

const isEntry = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isEntry) {
  main().catch(() => { /* fail-open always */ });
}
