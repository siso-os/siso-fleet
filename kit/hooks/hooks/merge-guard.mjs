#!/usr/bin/env node
// PreToolUse (Bash | mcp__t3-code__pull_request_merge): a merge onto a head whose required checks have not passed is
// refused (ADR 34 gate 1, for every repo). A free stand-in for branch protection, which an organisation without Pro/Team cannot
// turn on (403). Fails closed (H29): GitHub unread, a merge it cannot pin to one PR, or a crash denies.
// Doors: `gh pr merge [<n>|<url>|<branch>] [-R o/r]`, `gh api .../pulls/<n>/merge`, and T3's pull_request_merge. The
// command is read as the shell reads it, ssh and `bash -s` text included; a script file or curl is no door it sees. Codex
// seats run no Claude hook: not covered. Every command also meets the walls in lib/safety.mjs here, as this hook runs on
// every seat. That part fails open: a bug in it may not stop every command everywhere, nor loosen the merge check.
// The bare GitHub call that takes a change out of a merge queue (dequeuePullRequest) is refused here: bin/siso-queue-out checks its run first.
// The decision itself is lib/merge-verdict.mjs, proved in proofs/merge-core.
// RULES: a repo listed needs each named check (check run or status) to have passed on the head, and skipped is not passed. A repo with
// `delegate` keeps its own guard for merges into that branch: `guard` is the hook beside this one that runs it. Partners' repos
// are in the private overlay ("merge_rules" in kit-hooks.json). Any other repo: every check and status on the head finished and
// passed (a status counts whoever wrote it: agent-fleet model).
// A repo with `now` lands in batches (omarchy-land tick): a change riding one is refused here, and `now` lands it alone.
// Where GitHub itself holds the branch until its required checks pass (a ruleset: siso-os/siso-ecosystem), `gh pr merge` and
// T3's `auto` only queue the change, so checks that are still running do not refuse them. Until 23 Dec they did, and each
// agent had to sit out the checks: 44 of the 69 times one agent was woken in a night. A failed check, --admin and the API
// endpoint are judged as before. The same holds for a pull request that the command itself opens first (`gh pr create ... &&
// gh pr merge --auto`): there is nothing to read yet, and GitHub holds it. Anywhere else such a merge is refused.
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { resolve } from 'node:path';
import { verdict } from './lib/merge-verdict.mjs';
import { overlay } from './lib/overlay.mjs';
import { normalize } from './lib/shell-normalize.mjs';

const RULES = {
  'sisodias/siso-omarchy': { checks: ['test'], now: 'omarchy-land <n> --now' },
  'sisodias/siso': { checks: ['preflight', 'guard', 'gitleaks'] },
};
const GH = process.env.SISO_MERGE_GUARD_GH || 'gh';
const deadline = Date.now() + (Number(process.env.SISO_MERGE_GUARD_DEADLINE_MS) || 45000);
const PLAIN = 'gh pr merge <n> --repo <owner/repo> --squash';
const OUT = 'merge guard: a change is taken out of a merge queue only when its own run there is red. siso-queue-out <n> checks that and takes it out; it never merges.';
const PRINTS = /^(echo|printf|grep|rg)$/; // they only print or search for the words
const VALUED = ['-R', '--repo', '-t', '--subject', '-b', '--body', '-F', '--body-file', '--match-head-commit', '-A', '--author-email'];

const gh = (args, cwd) => {
  const left = deadline - Date.now();
  if (left <= 0) throw new Error('GitHub did not answer in time');
  return execFileSync(GH, args, { cwd: cwd && existsSync(cwd) ? cwd : undefined, encoding: 'utf8',
    stdio: ['ignore', 'pipe', 'pipe'], timeout: Math.min(10000, left) });
};
const why = (e) => String(e?.stderr || e?.message || e).split('\n')[0].slice(0, 160);

// Each merge a Bash command asks for: { pr, repo, dir } (pr: a number, URL, branch or undefined; dir: where a `cd` before it
// led), with { unpinned } when it names no one PR and { made } when the command opens a pull request first. The command is
// read as the shell reads it (quotes inside a word, brackets, sh -c, eval, code that hands a string to a shell).
// `xargs gh pr merge` cannot be pinned to one PR; text the reader cannot finish is refused when it names a merge.
function bashMerges(command) {
  const found = [], { cmds, broken } = normalize(command);
  let made = null;
  for (const { argv: words, cwd: dir } of cmds) {
    const at = words.findIndex((w) => /(^|\/)(gh|hub)$/.test(w));
    if (at < 0 || PRINTS.test(words[0])) continue;
    const rest = words.slice(at + 1);
    const flag = (...names) => { const i = rest.findIndex((w) => names.includes(w)); return i >= 0 ? rest[i + 1] : rest.find((w) => names.some((n) => w.startsWith(`${n}=`)))?.split('=')[1]; };
    const plain = rest.filter((w, i) => !w.startsWith('-') && !VALUED.includes(rest[i - 1])); // gh takes flags before `pr merge` too
    if (plain[0] === 'pr' && plain[1] === 'create') made = { repo: flag('-R', '--repo'), base: flag('-B', '--base'), dir };
    if (plain[0] === 'pr' && plain[1] === 'merge') {
      if (rest.includes('--disable-auto')) continue;
      if (words.slice(0, at).some((w) => /(^|\/)(xargs|parallel)$/.test(w))) { found.push({ unpinned: 'gh pr merge fed by xargs' }); continue; }
      found.push({ pr: plain[2], repo: flag('-R', '--repo'), queues: !rest.some((w) => /^--admin(=|$)/.test(w)), dir, made });
    } else if (plain[0] === 'api') {
      const path = rest.find((w) => /pulls\/[^/\s]+\/merge\/?$/.test(w));
      const m = path && /repos\/([^/\s]+\/[^/\s]+)\/pulls\/(\d+)\/merge\/?$/.exec(path);
      if (path) found.push(m ? { pr: m[2], repo: m[1] } : { unpinned: path });
    }
  }
  if (broken && !found.length && /\b(gh|hub)\b[^\n;|&]*(\bpr\s+merge\b|pulls\/\S+\/merge\b)/.test(command.replace(/["'\\]/g, ''))) found.push({ unpinned: `unreadable: ${broken}` });
  return found.map((m) => (/[$`]/.test(`${m.pr ?? ''}${m.repo ?? ''}`) ? { ...m, unpinned: `${m.pr ?? ''} ${m.repo ?? ''}`.trim() } : m));
}

// Does the command ask GitHub itself to take a change out of a merge queue? The words may stand in the command, a variable, a heredoc or a file
// that any part of it names (`cat q | gh api graphql --input -`, `< q`).
function takesOut(command, cwd) {
  const { cmds } = normalize(command), asks = ({ argv }) => !PRINTS.test(argv[0]) && argv.some((w) => /(^|\/)(gh|hub|curl|wget|https?)$/.test(w)) && argv.some((w) => /graphql/i.test(w));
  if (!cmds.some(asks)) return false;
  const words = [...cmds.flatMap((c) => c.argv), ...command.split(/[\s"'`<>()|;&]+/)];
  const file = (w) => { try { const at = resolve(cwd, w.replace(/^[^@]*@/, '')); const is = statSync(at); return is.isFile() && is.size < 1e6 ? readFileSync(at, 'utf8') : ''; } catch { return ''; } };
  return words.some((w) => /\bdequeuePullRequest\b/.test(w)) || [...new Set(words)].some((w) => w && /\bdequeuePullRequest\b/.test(file(w)));
}

function checksOn(repo, sha, cwd) {
  const runs = JSON.parse(gh(['api', `repos/${repo}/commits/${sha}/check-runs?per_page=100`], cwd)).check_runs || [];
  const statuses = JSON.parse(gh(['api', `repos/${repo}/commits/${sha}/status?per_page=100`], cwd)).statuses || [];
  const seen = new Map();
  for (const r of runs) {
    const at = String(r.started_at ?? ''), had = seen.get(r.name);
    if (!had || at >= had.at) seen.set(r.name, { at, state: r.status === 'completed' ? r.conclusion : r.status });
  }
  for (const s of statuses) if (!seen.has(s.context)) seen.set(s.context, { at: '', state: s.state });
  return new Map([...seen].map(([k, v]) => [k, v.state]));
}

// A change riding an open batch lands with it. By hand it takes the trunk from under the batch's run. Its checks have passed
// by now, so only that run is at stake: GitHub unread lets it go.
function riding(slug, number, now, cwd) {
  if (!now) return null;
  let open; try { open = JSON.parse(gh(['pr', 'list', '-R', slug, '--limit', '100', '--json', 'number,headRefName,isCrossRepository,body'], cwd)); } catch { return null; }
  const batch = open.find((p) => !p.isCrossRepository && /^(hotfix\/)?train[-/]/.test(p.headRefName) && new RegExp(`^- #${number} `, 'm').test(p.body));
  return batch ? `merge guard: ${slug}#${number} rides train #${batch.number} and lands with it once that is green. A fix that cannot wait: ${now.replace('<n>', number)}` : null;
}

// Does GitHub hold this branch until named checks pass? Unread counts as no, so the merge is refused as before.
function heldByGitHub(slug, branch, cwd) {
  try {
    return JSON.parse(gh(['api', `repos/${slug}/rules/branches/${encodeURIComponent(branch)}`], cwd))
      .some((r) => r.type === 'required_status_checks' && r.parameters?.required_status_checks?.length > 0);
  } catch { return false; }
}

// Does GitHub hold the pull request this command opens before it merges? Only when its repo and branch can be told for sure.
function heldWhenMade({ repo, queues, made }, cwd) {
  if (!queues || !made) return false;
  const from = whereTo(made.dir, cwd);
  try {
    const at = made.repo || (from && JSON.parse(gh(['repo', 'view', '--json', 'nameWithOwner'], from)).nameWithOwner);
    if (!/^[\w.-]+\/[\w.-]+$/.test(at || '') || (repo && repo.toLowerCase() !== at.toLowerCase())) return false;
    const base = made.base || JSON.parse(gh(['api', `repos/${at}`], cwd)).default_branch;
    return /^[\w./-]+$/.test(base || '') && heldByGitHub(at, base, cwd);
  } catch { return false; }
}

// The folder a command runs in, after any `cd` before it; null when that cannot be told or is not there.
function whereTo(dir, cwd) {
  if (/^\?/.test(dir ?? '.')) return null;
  const at = resolve(cwd, (dir ?? '.').replace(/^~(?=\/|$)/, homedir()));
  return existsSync(at) ? at : null;
}

// The PR as { number, url, headRefOid, baseRefName }. gh asks GraphQL, whose hourly limit a busy account uses up; REST has its own.
function readPr(pr, repo, cwd) {
  try { return JSON.parse(gh(['pr', 'view', ...(pr ? [String(pr)] : []), ...(repo ? ['-R', repo] : []), '--json', 'number,url,headRefOid,baseRefName'], cwd)); }
  catch (e) {
    const [, slug, n] = /github\.com\/([^/\s]+\/[^/\s]+)\/pull\/(\d+)/.exec(pr) || (/^[^/\s]+\/[^/\s]+$/.test(repo || '') && /^\d+$/.test(pr) ? [null, repo, pr] : []);
    if (!slug) throw e;
    const p = JSON.parse(gh(['api', `repos/${slug}/pulls/${n}`], cwd));
    return { number: p.number, url: p.html_url, headRefOid: p.head?.sha, baseRefName: p.base?.ref };
  }
}

// null when the merge may go ahead; otherwise one line saying why.
function refusal(merge, seat) {
  const { pr, repo, sha, unpinned, queues } = merge, cwd = whereTo(merge.dir, seat) ?? seat;
  if (unpinned && heldWhenMade(merge, seat)) return null;
  if (unpinned) return `merge guard: this merge cannot be pinned to one PR (${unpinned}). Write it plainly: ${PLAIN}`;
  let view; try { view = readPr(pr, repo, cwd); }
  catch (e) {
    if (!/no pull requests found/i.test(why(e))) return `merge guard: GitHub could not be read, so the merge is refused (${why(e)}). Retry when it answers.`;
    if (heldWhenMade(merge, seat)) return null;
    return `merge guard: ${why(e)}, so there is no check to read and the merge is refused. Open the pull request in a command of its own. In siso-omarchy that is all: it lands by itself. Elsewhere merge it next: ${PLAIN}`;
  }
  const slug = (/github\.com\/([^/]+\/[^/]+)\/pull\//.exec(view.url || '')?.[1] || '').toLowerCase();
  const head = sha && !(sha.length >= 7 && view.headRefOid?.startsWith(sha)) ? sha : view.headRefOid;
  if (slug && sha && !/^[0-9a-f]{40}$/.test(head)) return `merge guard: ${sha} is not the head of ${slug}#${view.number}, which is ${view.headRefOid}. Merge that commit if it is the one you checked.`;
  if (!slug || !/^[0-9a-f]{40}$/.test(head || '')) return `merge guard: GitHub named no repo or head for this PR. Write it plainly: ${PLAIN}`;
  const rule = { ...RULES, ...overlay('kit-hooks').merge_rules }[slug] || {}; // an overlay that cannot be read throws, and main refuses
  const label = `${slug}#${view.number} head ${head.slice(0, 10)}`;
  if (rule.delegate && view.baseRefName === rule.delegate) {
    let said; try { said = execFileSync(process.execPath, [resolve(import.meta.dirname, rule.guard), '--pr', String(view.number)], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'], timeout: Math.max(1000, deadline - Date.now()) }); }
    catch (e) { return `merge guard: ${label}: ${why(e)}`; }
    return said.startsWith('green: ') ? riding(slug, view.number, rule.now, cwd) : `merge guard: ${label}: the repo's own guard gave no verdict, so the merge is refused.`;
  }
  let checks; try { checks = checksOn(slug, head, cwd); } catch (e) { return `merge guard: GitHub could not be read for ${label}, so the merge is refused (${why(e)}).`; }
  const { word, failed, missing } = verdict(checks, rule.checks, () => Boolean(queues) && heldByGitHub(slug, view.baseRefName, cwd));
  if (word === 'failed') return `merge guard: ${label} has failed check(s) on exact head (${failed.map(([name, state]) => `${name} ${state}`).join(', ')}). Fix the failure before merging — local status cannot override a red check.`;
  if (word === 'go') return riding(slug, view.number, rule.now, cwd);
  if (word === 'queue') return null;
  const what = missing.map((s) => (Array.isArray(s) ? s : [s]).map((n) => `${n} ${checks.get(n) ?? 'never ran'}`).join(' | ')).join(', ');
  return `merge guard: ${label} has not passed its required checks (${what}). ${!queues && heldByGitHub(slug, view.baseRefName, cwd)
    ? 'Queue it instead, and GitHub lands it once they pass: gh pr merge <n> --repo <owner/repo> --squash --auto. No need to wait for it.'
    : slug === 'sisodias/siso-omarchy' ? 'Leave it: it lands by itself once they pass. No need to wait for it.' : 'Wait for them to pass, then merge.'}`;
}

let payload = null;
function main() {
  try { payload = JSON.parse(readFileSync(0, 'utf8') || '{}'); } catch { return null; }
  const input = payload?.tool_input || {};
  const cwd = payload?.cwd || process.cwd();
  let wanted = [];
  if (payload?.tool_name === 'Bash' && typeof input.command === 'string') {
    if (takesOut(input.command, cwd)) return OUT;
    wanted = bashMerges(input.command);
  }
  else if (/(^|__)pull_request_merge$/.test(payload?.tool_name || '')) {
    wanted = input.stack ? [{ unpinned: 'a stack merge; merge each layer on its own' }]
      : [{ pr: input.number, repo: input.repository, sha: input.expectedHeadSha, queues: input.auto === true }];
  }
  for (const merge of wanted) { const no = refusal(merge, cwd); if (no) return no; }
  return null;
}

let reason; try { reason = main(); } catch (e) { reason = `merge guard: it failed while checking (${why(e)}), so the merge is refused. ${PLAIN}`; }
if (!reason) try { reason = await (await import('./lib/safety.mjs')).commandWall(payload); } catch { /* open: see the top */ }
if (reason) process.stdout.write(JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: reason } }));
process.exitCode = 0;
