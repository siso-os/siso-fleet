// DEPRECATED: replaced by siso-os/siso-ecosystem packages/compound/stop-gate.ts (siso-compound stop-check --hook).
// Install only in the selected seat's Stop command. No config writes.
// Review each block by setting false_block to true or false in a copy of the log.
import { readFileSync, appendFileSync } from 'node:fs';
import { join } from 'node:path';
import { decide } from './continue-until-accept.mjs';

export function analyze(text) {
  let stops = 0,
    blocks = 0,
    reviewed = 0,
    falseBlocks = 0;
  for (const line of text.split('\n')) {
    if (!line.trim()) continue;
    const row = JSON.parse(line);
    if (!['block', 'allow'].includes(row.decision)) throw Error('invalid stop decision');
    stops++;
    if (row.decision === 'block') {
      blocks++;
      if (typeof row.false_block === 'boolean') {
        reviewed++;
        if (row.false_block) falseBlocks++;
      }
    }
  }
  const rate = reviewed ? falseBlocks / reviewed : null;
  return {
    stops,
    blocks,
    reviewed,
    falseBlocks,
    rate,
    belowFivePercent: reviewed && reviewed === blocks ? rate < 0.05 : null,
  };
}
export function pilot(payload, seat, dir) {
  if (!seat || !dir || payload?.session_id == null) return null;
  const result = decide(payload, dir);
  const event = { at: new Date().toISOString(), decision: result ? 'block' : 'allow', false_block: null };
  appendFileSync(join(dir, 'pilot.jsonl'), JSON.stringify(event) + '\n', { mode: 0o600 });
  return result;
}
if (import.meta.main) {
  process.stderr.write('DEPRECATED: pilot-stop-hook is replaced by siso-os/siso-ecosystem packages/compound/stop-gate.ts (siso-compound stop-check --hook).\n');
  const [mode, name] = process.argv.slice(2);
  if (mode === '--analyze' && name) console.log(JSON.stringify(analyze(readFileSync(name, 'utf8'))));
  else if (mode === '--enable-seat') {
    try {
      if (name && name === process.env.SISO_PILOT_SEAT) {
        const result = pilot(JSON.parse(readFileSync(0, 'utf8')), name, process.env.SISO_ACCEPT_DIR);
        if (result) console.log(JSON.stringify(result));
      }
    } catch {
      /* Fail open like the underlying Stop hook. */
    }
  } else
    console.error(
      'Use --analyze reviewed.jsonl or --enable-seat NAME with SISO_PILOT_SEAT and SISO_ACCEPT_DIR',
    );
}
