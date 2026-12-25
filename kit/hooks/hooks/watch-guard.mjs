#!/usr/bin/env node
// PreToolUse (watch_pull_request | deferred tool_call/call_mcp_tool | Bash/run_command gh watch):
// Hard-deny passive PR watching on auto-landed repos (siso-omarchy, siso, siso-ecosystem, and "auto_landed" in the private
// overlay's kit-hooks.json). A repo belongs here only once something lands its pull requests by itself.
// Uses shell-normalize.mjs for Bash commands so quoting, -R before subcommand, --watch=false, and non-gh
// commands (rg, git commit messages) are handled accurately. Fails open on malformed input or external repos; an overlay that cannot be read refuses the watch.
import { execFileSync } from 'node:child_process';
import { existsSync, readFileSync } from 'node:fs';
import { normalize } from './lib/shell-normalize.mjs';
import { stripToolName as strip } from './lib/common.mjs';
import { overlay } from './lib/overlay.mjs';

const LANDS_ITSELF = {
  'sisodias/siso-omarchy': 'leave it open and go on, omarchy-land lands it once green',
  'siso-os/siso-ecosystem': 'queue auto-merge (gh pr merge <n> --repo siso-os/siso-ecosystem --auto --squash) — GitHub holds it until required checks pass',
  'sisodias/siso': 'use bin/land --prove && bin/land instead of watching checks (never use gh pr merge --auto on siso: no required checks enforced)',
};

const PR_URL_RE = /github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/pull\/\d+/i;
const GH_VALUED = new Set(['-R', '--repo', '-i', '--interval', '-q', '--jq', '-t', '--template']);
const PRINTS = /^(echo|printf|grep|rg)$/;

function normalizeRepo(raw) {
  if (typeof raw !== 'string') return null;
  const cleaned = raw.trim()
    .replace(/^https?:\/\//i, '')
    .replace(/^github\.com[:/]/i, '')
    .replace(/\.git$/i, '')
    .replace(/\/+$/, '');
  if (!cleaned) return null;
  const m = cleaned.match(/^([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)(?:\/.*)?$/);
  if (m) return m[1].toLowerCase();
  if (/^[A-Za-z0-9_.-]+$/.test(cleaned)) return cleaned.toLowerCase();
  return null;
}

// How a repo's pull requests land without anybody watching, by owner/name or by its bare name; null when they do not.
function landing(repo) {
  if (!repo) return null;
  let table;
  try { table = { ...LANDS_ITSELF, ...overlay('kit-hooks').auto_landed }; } catch (e) { return `leave it: ${e.message}, so nobody can say which repos land by themselves`; }
  const name = repo.toLowerCase();
  return Object.entries(table).find(([slug]) => slug === name || slug.split('/')[1] === name)?.[1] ?? null;
}

function detectGitHubRepo(cwd) {
  if (!cwd || !existsSync(cwd)) return null;
  try {
    const url = execFileSync('git', ['-C', cwd, 'remote', 'get-url', 'origin'], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 800,
    }).trim();
    const m = url.match(/github\.com[:/]([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+?)(?:\.git)?$/i);
    return m ? m[1].toLowerCase() : null;
  } catch {
    return null;
  }
}

function extractRepoFromArgs(args) {
  if (!args || typeof args !== 'object') return null;
  for (const key of ['url', 'pullRequestUrl', 'prUrl']) {
    if (typeof args[key] === 'string') {
      const m = args[key].match(PR_URL_RE);
      if (m) return m[1].toLowerCase();
    }
  }
  for (const key of ['repository', 'repo']) {
    const r = normalizeRepo(args[key]);
    if (r) return r;
  }
  return null;
}

function flagValue(words, ...names) {
  for (let i = 0; i < words.length; i += 1) {
    const w = words[i];
    if (names.includes(w) && words[i + 1]) return words[i + 1];
    for (const n of names) {
      if (w.startsWith(`${n}=`)) return w.slice(n.length + 1);
    }
  }
  return null;
}

function hasWatchFlag(words) {
  for (const w of words) {
    if (w === '--watch' || w === '-w' || /^--watch=(?:true|1)$/i.test(w)) return true;
    if (/^-[a-zA-Z]*w[a-zA-Z]*$/.test(w) && !w.startsWith('--')) return true;
  }
  return false;
}

function inspectShell(command, cwd) {
  if (!/\b(watch_pull_request|gh|hub)\b/.test(command)) return null;
  const { cmds } = normalize(command);
  for (const c of cmds) {
    const words = c.argv || [];
    if (!words.length || PRINTS.test(c.name || '')) continue;

    // 1. acp-mcp-call ... watch_pull_request ...
    const acpAt = words.findIndex((w) => /(^|\/)acp-mcp-call$/.test(w));
    if (acpAt >= 0) {
      const rest = words.slice(acpAt + 1);
      if (rest.includes('watch_pull_request')) {
        let explicit = null;
        for (const w of rest) {
          if (w.startsWith('{')) {
            try { explicit = extractRepoFromArgs(JSON.parse(w)); } catch { /* ignore */ }
            if (!explicit) {
              const um = w.match(PR_URL_RE);
              if (um) explicit = um[1].toLowerCase();
            }
          }
        }
        const repo = explicit ?? detectGitHubRepo(cwd);
        if (landing(repo)) return { repo, via: 'watch_pull_request' };
      }
      continue;
    }

    // 2. gh pr checks --watch / gh run watch (with -R/--repo anywhere in argv)
    const ghAt = words.findIndex((w) => /(^|\/)(gh|hub)$/.test(w));
    if (ghAt < 0) continue;
    const rest = words.slice(ghAt + 1);
    const plain = rest.filter((w, i) => !w.startsWith('-') && !GH_VALUED.has(rest[i - 1]));
    const isPrWatch = plain[0] === 'pr' && plain[1] === 'checks' && hasWatchFlag(rest);
    const isRunWatch = plain[0] === 'run' && plain[1] === 'watch';
    if (!isPrWatch && !isRunWatch) continue;

    const repoFlag = flagValue(rest, '-R', '--repo');
    const urlWord = rest.find((w) => PR_URL_RE.test(w));
    const explicit = normalizeRepo(repoFlag) ?? (urlWord ? urlWord.match(PR_URL_RE)?.[1]?.toLowerCase() : null);
    const segCwd = c.cwd && c.cwd !== '.' ? c.cwd : cwd;
    const repo = explicit ?? detectGitHubRepo(segCwd) ?? detectGitHubRepo(cwd);
    if (landing(repo)) return { repo, via: 'gh watch' };
  }
  return null;
}

function inspectWatch(payload) {
  const isAgy = process.argv.includes('--agy') || Boolean(payload?.toolCall);
  const rawName = isAgy ? payload?.toolCall?.name : payload?.tool_name;
  const input = (isAgy ? payload?.toolCall?.args : payload?.tool_input) || {};
  const cwd = payload?.cwd || process.cwd();
  const name = strip(rawName);

  if (name === 'watch_pull_request') {
    const repo = extractRepoFromArgs(input) ?? detectGitHubRepo(cwd);
    return { isAgy, matched: true, repo, via: 'watch_pull_request' };
  }

  if (name === 'tool_call') {
    const inner = strip(input?.name);
    if (inner === 'watch_pull_request') {
      const repo = extractRepoFromArgs(input?.arguments || input?.args) ?? detectGitHubRepo(cwd);
      return { isAgy, matched: true, repo, via: 'watch_pull_request' };
    }
  }
  if (name === 'call_mcp_tool' || name === 'mcp_tool') {
    const mcpTool = strip(input?.ToolName || input?.toolName);
    const outerArgs = input?.Arguments || input?.arguments || {};
    if (mcpTool === 'watch_pull_request') {
      const repo = extractRepoFromArgs(outerArgs) ?? detectGitHubRepo(cwd);
      return { isAgy, matched: true, repo, via: 'watch_pull_request' };
    }
    if (mcpTool === 'tool_call' && strip(outerArgs?.name) === 'watch_pull_request') {
      const repo = extractRepoFromArgs(outerArgs?.arguments || outerArgs?.args) ?? detectGitHubRepo(cwd);
      return { isAgy, matched: true, repo, via: 'watch_pull_request' };
    }
  }

  if (name === 'Bash' || name === 'run_command' || name === 'exec_command') {
    const cmd = typeof input?.command === 'string'
      ? input.command
      : typeof input?.CommandLine === 'string'
        ? input.CommandLine
        : typeof input?.cmd === 'string'
          ? input.cmd
          : '';
    if (!cmd) return { isAgy, matched: false, repo: null, via: null };
    const hit = inspectShell(cmd, cwd);
    return hit ? { isAgy, matched: true, repo: hit.repo, via: hit.via } : { isAgy, matched: false, repo: null, via: null };
  }

  return { isAgy, matched: false, repo: null, via: null };
}

try {
  const payload = JSON.parse(readFileSync(0, 'utf8'));
  const { isAgy, matched, repo, via } = inspectWatch(payload);
  const advice = matched && landing(repo);
  if (advice) {
    const reason = `watch guard: ${via} is blocked on auto-landed repo ${repo}. Do not sit watching checks: ${advice}.`;
    process.stdout.write(JSON.stringify(isAgy
      ? { decision: 'deny', reason }
      : { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: reason } }));
  } else if (isAgy) {
    process.stdout.write('{}');
  }
} catch {
  // Malformed input fails open.
}
process.exitCode = 0;
