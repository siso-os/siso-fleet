#!/usr/bin/env node
// DEPRECATED: replaced by siso-os/siso-ecosystem packages/compound/stop-gate.ts (siso-compound stop-check --hook).
// continue-until-accept: opt-in, fail-open Stop hook (Claude Code / Codex). State, not prose, decides.
// Blocks a stop only when <dir>/<session_id>.json holds an open ACCEPT ({"accept": "...", "green": false}) and the
// last reply has no ⛔ pause. A `?` is no escape hatch; wording is never read beyond the ⛔ mark. On the 3rd hit it
// appends a BLOCKED event to <dir>/events.jsonl and allows the stop, so it never loops forever.
// Opt in: write the state file (dir: $SISO_ACCEPT_DIR or ~/.siso/accept); set "green": true when ACCEPT passes.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

export const LOOP_CAP = 3;
const PAUSE = '⛔';

function lastReply(p) {
  if (typeof p.last_assistant_message === 'string') return p.last_assistant_message;
  if (typeof p.transcript_path !== 'string') return '';
  const lines = fs.readFileSync(p.transcript_path, 'utf8').trim().split('\n').reverse();
  for (const l of lines) {
    let o; try { o = JSON.parse(l); } catch { continue; }
    const m = o?.type === 'assistant' ? o.message?.content : o?.payload?.role === 'assistant' && o.payload.content;
    const t = Array.isArray(m) ? m.filter((c) => typeof c?.text === 'string').map((c) => c.text).join('\n') : '';
    if (t) return t;
  }
  return '';
}

export function decide(payload, dir = process.env.SISO_ACCEPT_DIR || path.join(os.homedir(), '.siso', 'accept')) {
  const sid = String(payload?.session_id || '');
  if (!/^[\w.-]{1,128}$/.test(sid)) return null;
  const file = path.join(dir, `${sid}.json`);
  if (!fs.existsSync(file)) return null;
  const st = JSON.parse(fs.readFileSync(file, 'utf8'));
  if (!st || typeof st.accept !== 'string' || !st.accept.trim() || st.green === true) return null;
  if (lastReply(payload).includes(PAUSE)) return null;
  st.loops = (Number(st.loops) || 0) + 1;
  fs.writeFileSync(file, JSON.stringify(st));
  if (st.loops >= LOOP_CAP) {
    fs.appendFileSync(path.join(dir, 'events.jsonl'), JSON.stringify(
      { event: 'BLOCKED', session_id: sid, loops: st.loops, at: new Date().toISOString() }) + '\n');
    return null;
  }
  return { decision: 'block', reason: `ACCEPT still open (${st.loops}/${LOOP_CAP}): ${st.accept.slice(0, 300)}. `
    + 'Keep going until it is green, or end with a ⛔ pause if a pause gate applies.' };
}

if (import.meta.main) {
  process.stderr.write('DEPRECATED: continue-until-accept is replaced by siso-os/siso-ecosystem packages/compound/stop-gate.ts (siso-compound stop-check --hook).\n');
  try {
    const out = decide(JSON.parse(fs.readFileSync(0, 'utf8') || '{}'));
    if (out) process.stdout.write(JSON.stringify(out));
  } catch { /* fail open: any error allows the stop */ }
  process.exitCode = 0;
}
