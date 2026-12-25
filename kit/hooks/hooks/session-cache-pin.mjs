#!/usr/bin/env node
// Opt-in hook implementing S19-067 (Prompt-Cache Seat Pin & 5-Minute TTL-Cliff Meter):
// "A Chat That Changes Login or Sits Silent for Five Minutes Pays for Its Whole History Again."
// Gated OFF by default (SISO_CACHE_PIN_GUARD=1). Appends tail additionalContext only on real
// seat flips (>= 40k ctx) or > 270s idle gaps (>= 80k ctx). Never stores secrets, fail-open.
import { readFileSync, realpathSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { additionalContext, readPayload, safeId, stateRoot, writeJsonAtomic } from './lib/common.mjs';
import { readLatestUsage } from './token-budget.mjs';

export const DEFAULT_SEAT_FLIP_MIN_TOKENS = 40_000;
export const DEFAULT_TTL_CLIFF_MIN_TOKENS = 80_000;
export const DEFAULT_TTL_CLIFF_MS = 270_000; // 4.5 min (warns just before 5-min prompt-cache TTL)

function enabled(env) {
  const raw = String(env.SISO_CACHE_PIN_GUARD || '').trim().toLowerCase();
  return raw === '1' || raw === 'true' || raw === 'on';
}

function stateFile(sessionId, env) {
  return join(env.SISO_STATE_HOME || stateRoot(), 'cache-pin', `${safeId(sessionId)}.json`);
}

function loadPin(file) {
  try {
    const raw = JSON.parse(readFileSync(file, 'utf8'));
    if (raw && typeof raw === 'object') return raw;
  } catch {
    // First turn for this session.
  }
  return null;
}

function resolveSeat(payload, env) {
  const raw = payload.seat || payload.provider_seat || env.SISO_SEAT || env.CLAUDE_CONFIG_DIR || env.SISO_ACCOUNT || 'default';
  // Keep only basename/label, never full sensitive paths.
  const text = String(raw).trim();
  const tail = text.includes('/') ? text.split('/').filter(Boolean).pop() || 'default' : text;
  return safeId(tail);
}

function resolveTokens(payload) {
  const direct = Number(payload.est_tokens ?? payload.estTokens ?? payload.context_tokens);
  if (Number.isFinite(direct) && direct > 0) return Math.trunc(direct);
  const usage = readLatestUsage(payload.transcript_path);
  return usage ? Math.trunc(usage.used) : 0;
}

export function evaluateCachePin(payload, env = process.env, nowMs = Date.now()) {
  if (!enabled(env) || !payload || typeof payload !== 'object') return null;

  const sessionId = payload.session_id || payload.sessionId;
  if (!sessionId) return null;

  const seat = resolveSeat(payload, env);
  const estTokens = resolveTokens(payload);
  const file = stateFile(sessionId, env);
  const prev = loadPin(file);

  const flipMin = Number.parseInt(env.SISO_CACHE_PIN_FLIP_TOKENS || '', 10) || DEFAULT_SEAT_FLIP_MIN_TOKENS;
  const ttlMin = Number.parseInt(env.SISO_CACHE_PIN_TTL_TOKENS || '', 10) || DEFAULT_TTL_CLIFF_MIN_TOKENS;
  const ttlMs = Number.parseInt(env.SISO_CACHE_PIN_TTL_MS || '', 10) || DEFAULT_TTL_CLIFF_MS;

  const alerts = [];
  if (prev && typeof prev.lastTsMs === 'number') {
    const idleMs = Math.max(0, nowMs - prev.lastTsMs);
    const effectiveTokens = Math.max(estTokens, Number(prev.estTokens) || 0);
    if (prev.seat && prev.seat !== seat && effectiveTokens >= flipMin) {
      alerts.push({
        code: 'SEAT_FLIP_REBILL',
        message: `seat changed (${prev.seat} -> ${seat}) at ~${Math.round(effectiveTokens / 1000)}k ctx (prompt cache rebilled)`,
      });
    }
    if (idleMs > ttlMs && effectiveTokens >= ttlMin) {
      alerts.push({
        code: 'TTL_CLIFF_RISK',
        message: `idle ${Math.round(idleMs / 1000)}s (> ${Math.round(ttlMs / 1000)}s) at ~${Math.round(effectiveTokens / 1000)}k ctx (5-min prompt cache likely cold)`,
      });
    }
  }

  const next = {
    seat,
    lastTsMs: nowMs,
    estTokens,
    seatFlips: (Number(prev?.seatFlips) || 0) + (alerts.some((a) => a.code === 'SEAT_FLIP_REBILL') ? 1 : 0),
    ttlCliffs: (Number(prev?.ttlCliffs) || 0) + (alerts.some((a) => a.code === 'TTL_CLIFF_RISK') ? 1 : 0),
  };
  writeJsonAtomic(file, next);

  if (alerts.length === 0) return { ok: true, alerts: [], state: next };
  const eventName = String(payload.hook_event_name || payload.event || 'PostToolUse');
  const message = `siso-cache-pin (S19-067): ${alerts.map((a) => `${a.code}: ${a.message}`).join('; ')}.`;
  return { ok: false, alerts, eventName, message, state: next };
}

async function main() {
  const payload = await readPayload();
  const result = evaluateCachePin(payload, process.env);
  if (result && !result.ok && result.message) {
    additionalContext(result.eventName || 'PostToolUse', result.message);
  }
}

const isEntry = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isEntry) {
  main().catch(() => { /* fail-open always */ });
}
