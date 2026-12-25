// FF-1. Read {at: ISO timestamp, command: string} JSONL from stdin.
// Group by executable and first plain subcommand. Never emit names or arguments.
import { createInterface } from 'node:readline';
export async function observe(lines, now = Date.now()) {
  const counts = new Map();
  let scanned = 0;
  for await (const line of lines) {
    let row;
    try {
      row = JSON.parse(line);
    } catch {
      continue;
    }
    if (typeof row?.at !== 'string' || typeof row.command !== 'string') continue;
    const age = now - Date.parse(row.at);
    if (!(age >= 0 && age < 14 * 86400000)) continue;
    const [exe, sub] = row.command.trim().split(/\s+/, 2);
    if (!exe) continue;
    const key = exe + ' ' + (/^[a-z][\w-]*$/i.test(sub ?? '') ? sub : '');
    counts.set(key, (counts.get(key) ?? 0) + 1);
    scanned++;
  }
  const repeats = [...counts.values()].filter((n) => n >= 2).sort((a, b) => b - a);
  return { scanned, candidates: repeats.length, repeats };
}
if (import.meta.main) console.log(JSON.stringify(await observe(createInterface({ input: process.stdin }))));
