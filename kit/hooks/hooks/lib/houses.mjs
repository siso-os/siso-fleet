// The houses that share a machine, for safety.mjs and lead-memory.mjs: which house a seat belongs to (by its config folder),
// what each house fences off from the others' seats, and where each keeps its objectives. The table names partners, so it is
// private: "houses" in the overlay's kit-hooks.json (overlay.mjs). Without one no house is known and no fence stands.
// `open` on a fence names the houses that may pass it. Every pattern ignores case.
import { overlay } from './overlay.mjs';

const re = (source) => {
  if (typeof source !== 'string' || !source) throw new Error('a house pattern is missing');
  return new RegExp(source, 'i');
};
const pairs = (rows = []) => rows.map(([a, b]) => [re(a), b]);

function table() {
  const { seats = {}, fences = [], wallNote = '', objectives = {} } = overlay('kit-hooks').houses ?? {};
  return {
    seats: { fallback: seats.fallback ?? 'siso', houses: (seats.houses ?? []).map(([house, pattern]) => [house, re(pattern)]) },
    fences: fences.map((fence) => ({ ...fence, pattern: re(fence.pattern) })),
    wallNote,
    objectives: { byPath: pairs(objectives.byPath), byHouse: pairs(objectives.byHouse) }
  };
}

let known;
try { known = table(); } catch (e) {
  // Nobody can say what is fenced, so everything is, for every house, until the table can be read again.
  known = { seats: { fallback: 'siso', houses: [] }, objectives: { byPath: [], byHouse: [] },
    fences: [{ house: '(unknown)', pattern: /(?:)/, what: `anything while the house table cannot be read: ${e.message}` }],
    wallNote: 'Mend that file with the edit tool, or have a person run `siso-seats rollback` in a terminal.' };
}
export const { seats, fences, wallNote, objectives } = known;
