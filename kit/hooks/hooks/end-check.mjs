// End of a Codex or Antigravity turn: the repo's own check runs, as it already does for Claude. The check is the one the
// engine's kit puts in a repo (.agents/hooks/stop-verify.sh: `npm run check:fast` on a tree with changes, silent when it
// passes). This file finds it and gives its answer in each host's words. It is one hook per machine and not one per repo,
// because Codex skips a repo's own hook until a person has trusted that repo and that hook, and says nothing about it.
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { overlay, OverlayError } from './lib/overlay.mjs';

const agy = process.argv.includes('--agy');
const CODE = /\.(?:[cm]?[jt]sx?|py|json)$/i;
// The check is the repo's own code, so it runs only for a clone of ours: our organisations, and "orgs" in the private overlay's
// kit-hooks.json. A clone's remote is set by whoever cloned it.
const REMOTE = /^(?:git@github\.com:|ssh:\/\/git@github\.com\/|https:\/\/(?:[^@/]+@)?github\.com\/)([\w.-]+)\//i;
const ours = (remote) => ['sisodias', 'siso-os', ...(overlay('kit-hooks').orgs ?? [])].includes(REMOTE.exec(remote)?.[1].toLowerCase());
const budget = Number(process.env.SISO_STOP_VERIFY_TIMEOUT_MS) || 240_000;

const git = (cwd, ...args) => {
  const r = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8', timeout: 10_000, maxBuffer: 16 * 1024 * 1024 });
  return r.status === 0 ? r.stdout : '';
};

/** The failure text to hand back to the agent, or '' to let the turn end. */
function problem(payload) {
  if (payload.stop_hook_active || payload.continuationActive || payload.executionNum > 0) return '';
  if (agy && (payload.fullyIdle === false || !['NO_TOOL_CALL', undefined].includes(payload.terminationReason))) return '';
  const cwd = payload.cwd || payload.workspacePaths?.[0];
  if (!cwd) return '';
  const root = git(cwd, 'rev-parse', '--show-toplevel').trim();
  if (!root) return '';
  const script = join(root, '.agents/hooks/stop-verify.sh');
  if (!existsSync(script) || !ours(git(root, 'remote', 'get-url', 'origin').trim())) return '';
  const changed = git(root, 'status', '--porcelain', '-z', '--untracked-files=all').split('\0');
  if (!changed.some((path) => CODE.test(path))) return '';
  const r = spawnSync('sh', [script], {
    cwd: root, encoding: 'utf8', timeout: budget + 10_000, maxBuffer: 16 * 1024 * 1024,
    input: JSON.stringify({ hook_event_name: 'Stop', stop_hook_active: false, cwd: root }),
    env: { ...process.env, CLAUDE_PROJECT_DIR: root, SISO_STOP_VERIFY_TIMEOUT_MS: String(budget) }
  });
  return r.status === 2 ? r.stderr.trim() : '';
}

let reason = '';
try { reason = problem(JSON.parse(readFileSync(0, 'utf8')) ?? {}); } catch (e) {
  if (e instanceof OverlayError) reason = `The repo's own check did not run: ${e.message}.`; // unreadable input ends the turn as usual
}
if (reason) console.log(JSON.stringify({ decision: agy ? 'continue' : 'block', reason }));
else if (agy) console.log('{}');
