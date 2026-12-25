#!/usr/bin/env node
// PreToolUse: tells a long Claude chat once, at each of siso-session-guard's two context lines, to hand over at the next seam.
// Reading the end of the transcript is all most calls cost. The rule and its words stay in siso-session-guard, asked only when a
// line is first crossed. Advice only: it never denies, and anything missing, slow or broken says nothing. SISO_SESSION_GUARD=0 turns it off.
import { execFileSync } from 'node:child_process';
import { readFileSync, realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { additionalContext, readPayload, safeId, stateRoot, writeJsonAtomic } from './lib/common.mjs';
import { readLatestUsage } from './token-budget.mjs';

export const LINES = [100_000, 120_000];   // HIGH_CTX and VERY_HIGH_CTX in tools/control_plane/session_guard.py; the test holds them equal

export function advise(input, env = process.env) {
  if (env.SISO_SESSION_GUARD === '0' || !input?.transcript_path || !input.session_id || input.agent_id) return null;
  const used = readLatestUsage(input.transcript_path)?.used ?? 0;
  const level = LINES.filter((line) => used >= line).length;
  const file = join(stateRoot(), 'session-guard', `${safeId(input.session_id)}.json`);
  let told = 0;
  try { told = JSON.parse(readFileSync(file, 'utf8')).level; } catch { /* nothing said yet */ }
  if (level === told) return null;
  if (level < told) {   // compacted or cleared: the lines count again
    writeJsonAtomic(file, { level });
    return null;
  }
  writeJsonAtomic(file, { level });   // before asking, so a guard that is missing or slow is asked once and not on every call
  const guard = env.SISO_SESSION_GUARD_BIN || join(homedir(), '.local/bin/siso-session-guard');
  let said;
  try {
    said = execFileSync(guard, ['decide', '--ctx', String(used), '--turns', '0', '--json'],
      { encoding: 'utf8', timeout: 2000, stdio: ['ignore', 'pipe', 'ignore'] });
  } catch (error) {
    said = error.stdout;   // its exit code is the decision: 1 at the next seam, 2 now
  }
  const { action, command } = JSON.parse(said);
  if (!command) return null;
  return `siso-session-guard: this chat carries ${Math.round(used / 1000)}k tokens, and every call reads them all again. `
    + `${action === 'relay_now' ? 'Finish the step you are on' : 'At the next natural break'}, then hand over to a fresh session with \`${command} --goal "<the goal>"\`. Advice only.`;
}

const isEntry = process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
if (isEntry) {
  try {
    const message = advise(await readPayload());
    if (message) additionalContext('PreToolUse', message);
  } catch { /* fail open: silence */ }
}
