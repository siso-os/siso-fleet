// A change may go only when nothing failed and every required check passed. proofs/merge-core holds that rule in Rattle, proved for every set of
// checks; here lib/merge-verdict.mjs and the proved program answer the same questions. The proof runs with siso-ecosystem's prove-core.sh.
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { mark, verdict } from '../hooks/lib/merge-verdict.mjs';

/** sha256 of the proved program's answers. Where it runs (Linux x64) it is asked again; elsewhere the code is held to this. */
const PROVED = 'feca319fb7f35a389b4cb629308c0146eb4a48ab193c4927f7f420dc984c1483';
const KEPT = fileURLToPath(new URL('../../../proofs/merge-core/merge-linux-x64', import.meta.url));
/** prove-core.sh puts programs with a planted mistake here: this file must then be red. */
const PROGRAM = process.env.PROGRAM ?? (process.platform === 'linux' && process.arch === 'x64' ? KEPT : null);
const WORDS = ['go', 'failed', 'queue', 'wait'], STATES = [undefined, 'in_progress', 'success', 'skipped', 'neutral', 'cancelled', 'a new word'];
const REQUIRED = [undefined, [], ['a'], ['d'], ['a', 'b'], [['a', 'b']], ['a', ['b', 'c']], [['a', 'd'], 'c'], ['a', 'b', 'c']];

const asked = STATES.flatMap((a) => STATES.flatMap((b) => STATES.flatMap((c) => {
  const checks = new Map([['a', a], ['b', b], ['c', c]].filter(([, state]) => state));
  return REQUIRED.flatMap((required) => [false, true].map((mayQueue) => ({ checks, required, mayQueue })));
})));

/** The question in bytes, as main.rt reads it. */
function bytes({ checks, required, mayQueue }) {
  const all = [...checks.values()].map(mark), needs = (required ?? [...checks.keys()]).map((need) => [need].flat());
  const answers = needs.flatMap((names, k) => names.map(() => k)), marks = needs.flat().map((name) => mark(checks.get(name)));
  return [all.length, ...all, answers.length, ...answers, ...marks, needs.length, required ? 1 : 0, mayQueue ? 1 : 0];
}

test('the merge guard decides as the proved rule does', () => {
  const said = asked.map(({ checks, required, mayQueue }) => WORDS.indexOf(verdict(checks, required, () => mayQueue).word));
  if (PROGRAM) {
    const { status, stdout } = spawnSync(PROGRAM, { input: Buffer.from(asked.flatMap(bytes)), timeout: 20_000 });
    assert.equal(status, 0);
    assert.deepEqual([...stdout].map((word) => WORDS[word]), said.map((word) => WORDS[word]));
  }
  assert.equal(createHash('sha256').update(Buffer.from(said)).digest('hex'), PROVED);
});

test('what GitHub calls a state gets its mark, and an unknown word is no pass', () => {
  const marks = { success: 1, SUCCESS: 1, skipped: 2, neutral: 2, failure: 3, FAILURE: 3, timed_out: 3, cancelled: 3, action_required: 3, error: 3, startup_failure: 3,
    in_progress: 0, queued: 0, pending: 0, stale: 0, '': 0, passed: 0 };
  for (const [word, want] of Object.entries(marks)) assert.equal(mark(word), want, word);
  assert.deepEqual([mark(null), mark(undefined)], [0, 0]);
});
