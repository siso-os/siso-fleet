// What a hook must know about one owner's machines, partners and people stands in a private overlay, never in the hook, so
// that the hooks can be published. `overlay('kit-hooks')` is the object in kit-hooks.json, or {} where there is no overlay.
// A file that is there and cannot be read throws OverlayError: a hook that guards something refuses then, and none carries on
// as if it had no private rules.
// Looked for in: SISO_OVERLAY (a folder; 0, none, off, false or empty: no overlay at all), the kit release these hooks stand in
// (siso-seats puts the files there), this repo's factory/overlay, ~/.config/siso/overlay, ~/Projects/siso-os/factory/overlay.
import { readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';

export class OverlayError extends Error {}

const OFF = new Set(['', '0', 'false', 'none', 'off', '/dev/null']);
const KIT = fileURLToPath(new URL('../../../', import.meta.url)); // kit/ in the repo, the release folder on a machine

function folders() {
  const set = process.env.SISO_OVERLAY?.trim();
  if (set === undefined) return [join(KIT, 'overlay'), join(KIT, '../factory/overlay'), join(homedir(), '.config/siso/overlay'), join(homedir(), 'Projects/siso-os/factory/overlay')];
  if (OFF.has(set.toLowerCase())) return [];
  const at = set.replace(/^~(?=\/|$)/, homedir());
  return [join(at, 'factory/overlay'), at];
}

export function overlay(name) {
  for (const folder of folders()) {
    const file = join(folder, `${name}.json`);
    let text;
    try { text = readFileSync(file, 'utf8'); } catch (e) {
      if (e.code === 'ENOENT' || e.code === 'ENOTDIR') continue;
      throw new OverlayError(`the private overlay ${file} cannot be read (${e.code})`);
    }
    let data;
    try { data = JSON.parse(text); } catch { /* told below */ }
    if (!data || typeof data !== 'object' || Array.isArray(data)) throw new OverlayError(`the private overlay ${file} is not a JSON object`);
    return data;
  }
  return {};
}
