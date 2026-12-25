#!/usr/bin/env node
// PreToolUse (Claude Bash|Read|Grep, Codex Bash --no-spill, Antigravity run_command|read_file --agy) & PreInvocation
// (Antigravity --agy-drain): runs siso-diet-hook and passes on only what is safe. Fails open, always: a missing,
// crashing, slow or misbehaving diet hook means no-op and exit 0. Never exits non-zero or passes deny/ask/block.
import { accessSync, constants, readFileSync, statSync, unlinkSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { basename, delimiter, isAbsolute, join } from 'node:path';

const AGY_DRAIN = process.argv.includes('--agy-drain');
const agyHintPath = (raw) => typeof raw?.conversationId === 'string' && /^[a-zA-Z0-9_-]{4,80}$/.test(raw.conversationId)
  ? join(tmpdir(), `siso-diet-agy-${raw.conversationId}.txt`) : null;
function drainAgyHint(raw) {
  const file = agyHintPath(raw);
  if (!file) return {};
  try {
    const hint = readFileSync(file, 'utf8').trim();
    try { unlinkSync(file); } catch {}
    return hint ? { injectSteps: [{ systemMessage: { systemMessage: hint } }] } : {};
  } catch { return {}; }
}

if (AGY_DRAIN) {
  let out = '{}';
  try {
    const raw = JSON.parse(readFileSync(0, 'utf8') || '{}');
    out = JSON.stringify(drainAgyHint(raw));
  } catch {}
  process.stdout.write(out);
  process.exitCode = 0;
} else {
const TIMEOUT_MS = Number(process.env.SISO_DIET_ROUTER_TIMEOUT_MS) || 3000;
const AGY_FLAG = process.argv.includes('--agy');
const NO_SPILL = process.argv.includes('--no-spill');
const runnable = (path) => { try { return statSync(path).isFile() && (accessSync(path, constants.X_OK), true); } catch { return false; } };

function dietHook() {
  if (process.env.SISO_DIET_HOOK) return runnable(process.env.SISO_DIET_HOOK) ? process.env.SISO_DIET_HOOK : null;
  const candidates = [];
  if (process.env.SISO_NATIVE_DISABLE !== '1') {
    const nativeDir = process.env.SISO_NATIVE_BIN_DIR || join(homedir(), '.siso', 'native', 'bin');
    candidates.push(join(nativeDir, 'siso-diet-hook'));
  }
  candidates.push(
    join(homedir(), '.local', 'bin', 'siso-diet-hook'),
    ...(process.env.PATH || '').split(delimiter).filter(Boolean).map((dir) => join(dir, 'siso-diet-hook')),
  );
  return candidates.find(runnable) || null;
}

// A Bash rewrite is passed on in two shapes only, every other input key unchanged: optional leading `(` + `cd <dir> &&`
// + allowlisted inert env prefixes before `<abs>/quiet-pass -- <cmd>` (optional `)` matching `(`) or `<abs>/siso-spill
// run --label <word> --sh <sh-quoted cmd>`. Everything else (metacharacters, `;`, `$(`, backticks, unapproved env/wrapper) drops.
const CD_DIR = `(?:[A-Za-z0-9_./~@%+:,-]+|\\$[A-Za-z_][A-Za-z0-9_]*(?:\\/[A-Za-z0-9_./@%+:,-]*)?|'[^'\\n\\r;$\`()|&<>\\\\]+'|"[^"\\n\\r;$\`()|&<>\\\\]+")`;
const CD_AND_PREFIX = new RegExp(`^cd[ \\t]+${CD_DIR}[ \\t]*&&[ \\t]+`);
const CD_SPILL_PREFIX = new RegExp(`^cd[ \\t]+${CD_DIR}[ \\t]*(?:&&|;|\\n)[ \\t]*`);
const SAFE_ENV = /^(?:TZ|LANG|LC_ALL|CI|NODE_ENV|FORCE_COLOR|NO_COLOR|GOFLAGS|PYTHONDONTWRITEBYTECODE|PYTHONUNBUFFERED|PYTHONHASHSEED|RUST_BACKTRACE|CARGO_TERM_COLOR)=[A-Za-z0-9_./:+,-]*[ \t]+/;
const QP_UNSAFE = /[|&;<>()`\n\r\\#]|\$\(|\$\{/;
const SHAPES = [['quiet-pass', /^(\S+) -- ([\s\S]*)$/], ['siso-spill', /^(\S+) run --label [\w.-]+ --sh ([\s\S]+)$/]];
const IDENTIFIER = /^[A-Za-z_$][A-Za-z0-9_$]{3,60}$/;
const COMMON_WORDS = new Set('todo fixme note error warning true false null none test main name type path file line data json text http https'.split(' '));
const SECRET_PATH = /(?:^|\/)(?:\.env[^/]*|\.credentials|\.ssh|\.gnupg|\.aws|secrets?|credentials?|id_[a-z0-9]+)(?:\/|$)|\.(?:pem|key|p12|pfx|keystore)$|secret|credential|token|passw/i;
const FAST_NOOP_BINS = new Set(['mkdir', 'rmdir', 'rm', 'mv', 'cp', 'touch', 'chmod', 'chown', 'ln',
  'ssh', 'scp', 'rsync', 'kill', 'pkill', 'launchctl', 'systemctl', 'docker', 'tar', 'gzip', 'zstd',
  'unzip', 'brew', 'export', 'unset', 'printf']);
const FAST_NOOP_GIT = new Set(['add', 'commit', 'push', 'pull', 'fetch', 'checkout', 'switch', 'branch',
  'merge', 'rebase', 'cherry-pick', 'worktree', 'stash', 'tag', 'reset', 'revert', 'remote', 'init',
  'clone', 'mv', 'rm', 'config']);
const CHAIN_OR_SUB = /[|&;<>()`\n\r]|\$\(|\$\{/;
function fastGrep(payload) {
  if (process.env.SISO_DIET_RAW === '1') return null;
  const ti = payload?.tool_input;
  const pat = ti?.pattern;
  if (typeof pat !== 'string' || !IDENTIFIER.test(pat) || COMMON_WORDS.has(pat.toLowerCase())) return null;
  const p = ti?.path ?? '';
  if (typeof p !== 'string' || SECRET_PATH.test(p)) return null;
  return { hookSpecificOutput: { hookEventName: 'PreToolUse',
    additionalContext: `siso-diet: symbol lookup for '${pat}' — prefer siso-codegraph find ${pat} (or codegraph_find / codegraph_slice) to get exact definitions/callers with far fewer tokens.` } };
}
function isFastNoopBash(cmd) {
  if (typeof cmd !== 'string') return true;
  const trimmed = cmd.trim();
  if (!trimmed) return true;
  if (/\bgh\b/.test(trimmed)) return false;
  if (process.env.SISO_DIET_RAW === '1' || trimmed.includes('SISO_DIET_RAW=1')) return true;
  if (/\b(?:sleep|playwright|puppeteer)\b/i.test(trimmed)) return false;
  let rest = trimmed;
  const cd = rest.match(CD_AND_PREFIX);
  if (cd) rest = rest.slice(cd[0].length);
  for (let env; (env = rest.match(SAFE_ENV)); ) rest = rest.slice(env[0].length);
  if (CHAIN_OR_SUB.test(rest)) return false;
  const parts = rest.split(/[ \t]+/);
  const head = parts[0];
  if (!head || head.includes('/') || head.includes('=')) return false;
  if (FAST_NOOP_BINS.has(head)) return true;
  if (head === 'git') {
    let i = 1;
    while (i < parts.length && parts[i].startsWith('-')) {
      if (parts[i] === '-C' && i + 1 < parts.length) i += 2;
      else if (parts[i] === '--no-pager') i += 1;
      else return false;
    }
    return i < parts.length && FAST_NOOP_GIT.has(parts[i]);
  }
  return false;
}
const unquote = (word) => { // one POSIX sh word of '...' parts, "'" and bare safe characters; null for anything else
  const parts = word.match(/'[^']*'|"'"|[\w@%+=:,./-]+|[\s\S]/g) || [];
  return parts.every((p) => p === `"'"` || /^'[^']*'$|^[\w@%+=:,./-]+$/.test(p))
    ? parts.map((p) => (p === `"'"` ? "'" : p.startsWith("'") ? p.slice(1, -1) : p)).join('') : null;
};
function checkedRewrite(payload, updated) {
  const original = payload?.tool_input;
  if (payload?.tool_name !== 'Bash' || typeof original?.command !== 'string' || typeof updated?.command !== 'string') return null;
  for (const key of new Set([...Object.keys(original), ...Object.keys(updated)]))
    if (key !== 'command' && JSON.stringify(original[key]) !== JSON.stringify(updated[key])) return null;
  let orig = original.command.trim(), rest = updated.command;
  const subshell = rest.startsWith('(') && rest.endsWith(')');
  if (subshell) {
    if (!orig.startsWith('(') || !orig.endsWith(')')) return null;
    orig = orig.slice(1, -1).trim(); rest = rest.slice(1, -1).trim();
  }
  let prefix = '';
  const cdAnd = rest.match(CD_AND_PREFIX);
  const cdSpill = subshell ? null : rest.match(CD_SPILL_PREFIX);
  const cd = cdAnd || cdSpill;
  const cdIsAnd = Boolean(cdAnd);
  if (cd) { prefix += cd[0]; rest = rest.slice(cd[0].length); }
  else if (subshell) return null;
  for (let env; (env = rest.match(SAFE_ENV)); ) { prefix += env[0]; rest = rest.slice(env[0].length); }
  const shaped = SHAPES.some(([name, shape], spill) => {
    if (spill && subshell) return false;
    if (!spill && cd && !cdIsAnd) return false;
    const m = rest.match(shape);
    if (!m || basename(m[1]) !== name || !isAbsolute(m[1]) || !runnable(m[1])) return false;
    const core = spill ? unquote(m[2]) : m[2].trim();
    if (core === null || (!spill && (!core || QP_UNSAFE.test(core)))) return false;
    return prefix + core === orig || (!spill && prefix + core === orig.replace(/[ \t]+2>&1$/, ''));
  });
  return shaped ? updated : null;
}
function sanitize(payload, output) {
  const specific = output && typeof output === 'object' ? output.hookSpecificOutput : null;
  if (!specific || typeof specific !== 'object' || specific.hookEventName !== 'PreToolUse') return null;
  const kept = { hookEventName: 'PreToolUse' };
  if (typeof specific.additionalContext === 'string' && specific.additionalContext) kept.additionalContext = specific.additionalContext.slice(0, 2000);
  if (specific.permissionDecision === 'allow' && specific.updatedInput) {
    const rewrite = checkedRewrite(payload, specific.updatedInput);
    if (rewrite) Object.assign(kept, { permissionDecision: 'allow', updatedInput: rewrite,
      permissionDecisionReason: String(specific.permissionDecisionReason || 'siso-diet').slice(0, 300) });
  }
  return Object.keys(kept).length > 1 ? { hookSpecificOutput: kept } : null;
}
function normalize(raw, isAgy) {
  if (!isAgy) return raw?.tool_name === 'exec_command' && typeof raw?.tool_input?.command === 'string'
    ? { ...raw, tool_name: 'Bash' } : raw;
  const name = raw?.toolCall?.name, args = raw?.toolCall?.args;
  if (!args || typeof args !== 'object') return null;
  if (name === 'run_command') {
    if (args.IsDaemon === true || typeof args.CommandLine !== 'string') return null;
    return { tool_name: 'Bash', tool_input: { command: args.CommandLine } };
  }
  if (name === 'read_file' || name === 'view_file') {
    const fp = args.Path ?? args.AbsolutePath;
    if (args.StartLine != null || args.EndLine != null || typeof fp !== 'string') return null;
    return { tool_name: 'Read', tool_input: { file_path: fp } };
  }
  return null;
}
function stashAgyHint(raw, hint) {
  const file = agyHintPath(raw);
  if (!file) return;
  try {
    let prev = '';
    try { prev = readFileSync(file, 'utf8'); } catch {}
    const merged = prev && !prev.includes(hint) ? `${prev}\n${hint}`.slice(0, 2000) : hint.slice(0, 2000);
    writeFileSync(file, merged, { mode: 0o600 });
  } catch {}
}
function formatAgy(kept, raw) {
  const h = kept?.hookSpecificOutput;
  if (h?.permissionDecision === 'allow' && typeof h.updatedInput?.command === 'string') {
    return { decision: 'allow', overwrite: { CommandLine: h.updatedInput.command }, reason: h.permissionDecisionReason || 'siso-diet' };
  }
  if (typeof h?.additionalContext === 'string' && h.additionalContext) {
    stashAgyHint(raw, h.additionalContext);
    return { decision: 'allow', reason: h.additionalContext };
  }
  return {};
}
let wrote = false;
const emit = (obj) => { wrote = true; process.stdout.write(JSON.stringify(obj)); };
async function main() {
  const input = readFileSync(0, 'utf8');
  const raw = JSON.parse(input || '{}');
  const isAgy = AGY_FLAG || Boolean(raw?.toolCall);
  const payload = normalize(raw, isAgy);
  if (!payload) return isAgy ? emit({}) : undefined;
  if (!process.env.SISO_DIET_HOOK) {
    if (payload?.tool_name === 'Read') {
      const fp = payload?.tool_input?.file_path;
      if (payload?.tool_input?.limit || payload?.tool_input?.offset) return isAgy ? emit({}) : undefined;
      if (typeof fp === 'string') { try { if (statSync(fp).size <= 8192) return isAgy ? emit({}) : undefined; } catch {} }
    } else if (payload?.tool_name === 'Grep') {
      const kept = fastGrep(payload);
      if (isAgy) emit(formatAgy(kept, raw));
      else if (kept) emit(kept);
      return;
    } else if (payload?.tool_name === 'Bash' && isFastNoopBash(payload?.tool_input?.command)) {
      return isAgy ? emit({}) : undefined;
    }
  }
  const binary = dietHook();
  if (!binary) return isAgy ? emit({}) : undefined;
  const { spawnSync } = await import('node:child_process');
  const childInput = payload === raw ? input : JSON.stringify(payload);
  const childEnv = NO_SPILL ? { ...process.env, SISO_DIET_SPILL: '0' } : process.env;
  const result = spawnSync(binary, [], { input: childInput, env: childEnv, encoding: 'utf8', timeout: TIMEOUT_MS,
    killSignal: 'SIGKILL', maxBuffer: 1024 * 1024, stdio: ['pipe', 'pipe', 'ignore'] });
  if (result.error || result.signal || result.status !== 0) return isAgy ? emit({}) : undefined;
  const kept = sanitize(payload, JSON.parse(result.stdout || '{}'));
  if (isAgy) emit(formatAgy(kept, raw));
  else if (kept) emit(kept);
}
try { await main(); } catch { if (AGY_FLAG && !wrote) emit({}); }
process.exitCode = 0;
}
