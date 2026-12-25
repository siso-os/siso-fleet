// May this change be merged? The rule of merge-guard, without GitHub. proofs/merge-core holds the same rule in Rattle, proved for every set
// of checks: 'go' only when nothing failed and every required check passed. A name nobody knows has not passed.
const PASSED = new Set(['success']), LEFT_OUT = new Set(['skipped', 'neutral']);
const FAILED = new Set(['failure', 'timed_out', 'cancelled', 'action_required', 'error', 'startup_failure']);
/** 0 not finished, never ran or unknown; 1 passed; 2 skipped or neutral; 3 failed */
export const mark = (state) => { const s = String(state ?? '').toLowerCase(); return PASSED.has(s) ? 1 : LEFT_OUT.has(s) ? 2 : FAILED.has(s) ? 3 : 0; };

/** checks: a Map of name to state. required: the names a repo asks for (a list in the list: any one of them); without it every check on the
 *  head counts, and one that was skipped has nothing to say. A required check that was skipped did not run, so it has not passed (24 Dec 2026).
 *  mayQueue: may it be left with GitHub, which lands it once its checks pass? */
export function verdict(checks, required, mayQueue = () => false) {
  const failed = [...checks].filter(([, state]) => mark(state) === 3);
  if (failed.length) return { word: 'failed', failed, missing: [] };
  const counts = (name) => { const m = mark(checks.get(name)); return m === 1 || (m === 2 && !required); };
  const missing = (required ?? [...checks.keys()]).filter((need) => ![need].flat().some(counts));
  return { word: !missing.length ? 'go' : mayQueue() ? 'queue' : 'wait', failed, missing };
}
