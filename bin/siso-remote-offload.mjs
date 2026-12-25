#!/usr/bin/env node
// Explicit wrapper only. Send a tracked Git delta to a healthy remote fleet host, never a home or .git.
import { execFileSync, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { parseArgs } from 'node:util';

// This script's private values: NAME.json in SISO_OVERLAY (a folder or a checkout; 0, none or off: use none), or in this
// checkout's factory/overlay. {} when there is no such file, an error when it cannot be read.
const ROOT = join(dirname(realpathSync(fileURLToPath(import.meta.url))), '..');
function overlay(name) {
  const place = (process.env.SISO_OVERLAY ?? ROOT).trim();
  if (['', '0', 'none', 'off', 'false', '/dev/null'].includes(place.toLowerCase())) return {};
  const home = place.replace(/^~(?=\/|$)/, homedir());
  const file = [home, join(home, 'factory/overlay')].map(d => join(d, `${name}.json`)).find(f => existsSync(f));
  if (!file) return {};
  try { return JSON.parse(readFileSync(file, 'utf8')); } catch (e) { throw new Error(`${file} is not valid JSON: ${e.message}`); }
}

const SHELL_META_RE = /[|&;<>`$\n\r()#\\]/;
const HEAVY_WRAPPERS = new Set([
  'heavy', 'quiet-pass', 'siso-run', 'siso-cert-remote', 'mini-test', 'rtk', 'rtk-oss',
  'sudo', 'su', 'doas', 'env', 'time', 'timeout', 'nohup', 'watch', 'xargs', 'exec',
]);
const HEAVY_BLOCKED = new Set([
  'git', 'rm', 'rmdir', 'mv', 'cp', 'chmod', 'chown', 'dd', 'mkfs', 'ssh', 'scp', 'rsync',
  'systemctl', 'service', 'docker', 'podman', 'kubectl', 'helm', 'terraform', 'vercel',
  'wrangler', 'fly', 'flyctl', 'gh', 'curl', 'wget', 'deploy',
]);
const HEAVY_SKIP_FLAGS = new Set([
  '--watch', '-w', '--watchAll', '--ui', '--serve', '--interactive', '-i', '--inspect',
  '--inspect-brk', '--pdb', '--debug', '--help', '-h', '--version', '-v', '-V',
]);
const HEAVY_MUTATING_SUBS = new Set([
  'deploy', 'publish', 'release', 'install', 'uninstall', 'install-deps', 'add', 'remove',
  'rm', 'upgrade', 'update', 'login', 'logout', 'init', 'create', 'codegen', 'open',
  'show-report', 'dev', 'serve', 'start',
]);
const JS_PKG_MANAGERS = new Set(['npm', 'pnpm', 'yarn', 'bun']);
const JS_EXEC_WRAPPERS = new Set(['npx', 'bunx']);
const HEAVY_NPM_SCRIPTS = new Set(['build', 'typecheck', 'type-check', 'test']);
const HEAVY_CARGO_SUBS = new Set(['build', 'test', 'check', 'clippy']);
const PYTHON_RE = /^python(?:3(?:\.\d+)?)?$/;

function tokenizeSimpleCommand(raw) {
  if (typeof raw !== 'string') return null;
  const trimmed = raw.trim();
  if (!trimmed || SHELL_META_RE.test(trimmed)) return null;
  const tokens = [];
  let cur = '', quote = null, inToken = false;
  for (let i = 0; i < trimmed.length; i++) {
    const ch = trimmed[i];
    if (quote) {
      if (ch === quote) quote = null;
      else cur += ch;
      continue;
    }
    if (ch === "'" || ch === '"') { quote = ch; inToken = true; continue; }
    if (ch === ' ' || ch === '\t') {
      if (inToken) { tokens.push(cur); cur = ''; inToken = false; }
      continue;
    }
    cur += ch;
    inToken = true;
  }
  if (quote !== null) return null;
  if (inToken) tokens.push(cur);
  return tokens.length > 0 ? tokens : null;
}

function isSafeHeavyScript(script) {
  if (!script || typeof script !== 'string') return false;
  const lower = script.toLowerCase();
  if (HEAVY_MUTATING_SUBS.has(lower) || lower.includes('deploy') || lower.includes('publish') ||
      lower.includes('release') || lower.includes('push')) return false;
  return HEAVY_NPM_SCRIPTS.has(lower.split(':', 1)[0]);
}

function matchHeavySubcommand(argv) {
  if (!Array.isArray(argv) || argv.length === 0) return false;
  const [head, ...rest] = argv;
  if (!head || head.includes('/') || head.includes('=')) return false;
  if (HEAVY_WRAPPERS.has(head) || HEAVY_BLOCKED.has(head)) return false;
  for (const arg of rest) if (HEAVY_SKIP_FLAGS.has(arg)) return false;
  const firstPos = rest.find(a => !a.startsWith('-'));
  if (firstPos && HEAVY_MUTATING_SUBS.has(firstPos)) return false;
  if (head === 'tsc' || head === 'tsgo' || head === 'pytest' || head === 'py.test') return true;
  if (PYTHON_RE.test(head)) return rest.length >= 2 && rest[0] === '-m' && rest[1] === 'pytest';
  if (head === 'next') return rest.length >= 1 && rest[0] === 'build';
  if (head === 'playwright') return rest.length === 0 || rest[0] === 'test';
  if (head === 'cargo') return rest.length >= 1 && HEAVY_CARGO_SUBS.has(rest[0]);
  if (JS_EXEC_WRAPPERS.has(head)) {
    const inner = rest.filter(a => a !== '--no-install' && a !== '--yes' && a !== '-y');
    return inner.length > 0 && ['next', 'tsc', 'tsgo', 'playwright'].includes(inner[0]) && matchHeavySubcommand(inner);
  }
  if (JS_PKG_MANAGERS.has(head)) {
    if (rest.length === 0) return false;
    const sub = rest[0];
    if (sub === 'run' && rest.length >= 2) return isSafeHeavyScript(rest[1]);
    if (sub === 'exec' && rest.length >= 2 && head === 'pnpm') {
      const inner = rest.slice(1);
      return ['next', 'tsc', 'tsgo', 'playwright'].includes(inner[0]) && matchHeavySubcommand(inner);
    }
    if (head === 'npm') return sub === 'test';
    if (head === 'pnpm' || head === 'yarn') {
      if (isSafeHeavyScript(sub)) return true;
      if (['next', 'tsc', 'tsgo', 'playwright'].includes(sub)) return matchHeavySubcommand(rest);
      return false;
    }
    if (head === 'bun') return sub === 'test';
  }
  return false;
}

export function isHeavyCommand(rawCommand) {
  const argv = tokenizeSimpleCommand(rawCommand);
  if (!argv) return false;
  if (HEAVY_WRAPPERS.has(basename(argv[0])) || HEAVY_BLOCKED.has(basename(argv[0]))) return false;
  return matchHeavySubcommand(argv);
}

const HOST_RE = /^[a-zA-Z0-9][a-zA-Z0-9.-]*$/;
// `hosts` in the private overlay, best first, else generic names.
const defaultHosts = () => overlay('bin-siso-remote-offload').hosts ?? ['mac-mini', 'worker-host'];
const PROBE_TTL_MS = 15_000;
const quote = s => "'" + s.replaceAll("'", "'\\''") + "'";

export function parseCandidates(env = process.env) {
  const raw = env.SISO_HEAVY_HOSTS;
  if (!raw || !raw.trim()) return defaultHosts();
  const list = raw.split(',').map(s => s.trim()).filter(s => HOST_RE.test(s));
  return list.length ? list : defaultHosts();
}

export function parseProbeOutput(stdout) {
  const lines = String(stdout || '').trim().split(/\r?\n/).map(s => s.trim()).filter(Boolean);
  if (lines.length < 3) return { ok: false };
  const freeGiB = Number.parseFloat(lines[0]);
  const loadMatch = lines[1].match(/([0-9]+(?:\.[0-9]+)?)/);
  const load1 = loadMatch ? Number.parseFloat(loadMatch[1]) : NaN;
  const cores = Number.parseInt(lines[2], 10);
  const hasRepo = lines[3] ? lines[3] === 'HAS_REPO' : true;
  if (!Number.isFinite(freeGiB) || !Number.isFinite(load1) || !Number.isFinite(cores) || cores < 1) {
    return { ok: false };
  }
  return { ok: true, freeGiB, load1, cores, hasRepo };
}

export function selectHost(candidates, probes, minFreeGiB = 25) {
  const skipped = [];
  const eligible = [];
  candidates.forEach((h, idx) => {
    const p = probes?.[h];
    if (!p || !p.ok) { skipped.push({ host: h, reason: 'unreachable' }); return; }
    if (p.hasRepo === false) { skipped.push({ host: h, reason: 'missing-repo' }); return; }
    if (p.freeGiB < minFreeGiB) { skipped.push({ host: h, reason: `low-disk(${p.freeGiB.toFixed(1)}GiB<${minFreeGiB}GiB)` }); return; }
    if (p.load1 >= p.cores * 1.5) { skipped.push({ host: h, reason: `overloaded(${p.load1.toFixed(1)}/${p.cores})` }); return; }
    const cpuHeadroom = Math.max(0, (p.cores - p.load1) / p.cores);
    const diskBonus = Math.min(1, p.freeGiB / 100) * 0.25;
    const orderBonus = idx === 0 ? 0.15 : 0;
    eligible.push({ host: h, score: cpuHeadroom + diskBonus + orderBonus, probe: p });
  });
  eligible.sort((a, b) => b.score - a.score);
  if (!eligible.length) {
    return { host: null, reason: skipped.map(s => `${s.host}:${s.reason}`).join(', ') || 'no remote hosts', skipped };
  }
  return { host: eligible[0].host, probe: eligible[0].probe, skipped };
}

const NONINTERACTIVE_ENV = { ...process.env, GIT_PAGER: 'cat', PAGER: 'cat', LESS: '-FRX' };

function probeOneHost(host, project) {
  return new Promise(resolve => {
    const repoCheck = project ? `test -d "$HOME/Projects/${project}" && echo HAS_REPO || echo NO_REPO` : 'echo HAS_REPO';
    const cmd = `export GIT_PAGER=cat PAGER=cat LESS=-FRX; df -Pk "$HOME" | awk 'NR==2{printf "%.1f\\n", $4/1048576}'; (sysctl -n vm.loadavg 2>/dev/null || cat /proc/loadavg); (sysctl -n hw.ncpu 2>/dev/null || nproc); ${repoCheck}`;
    const child = spawn('ssh', ['-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
      '-o', 'ConnectTimeout=2', host, 'sh -c ' + quote(cmd)], { stdio: ['ignore', 'pipe', 'ignore'], env: NONINTERACTIVE_ENV });
    let out = '';
    const timer = setTimeout(() => { try { child.kill('SIGKILL'); } catch {} resolve({ ok: false }); }, 3000);
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', d => { out += d; });
    child.on('error', () => { clearTimeout(timer); resolve({ ok: false }); });
    child.on('close', code => {
      clearTimeout(timer);
      resolve(code === 0 ? parseProbeOutput(out) : { ok: false });
    });
  });
}

async function probeFleet(candidates, project) {
  if (process.env.SISO_HEAVY_PROBE_JSON) {
    try { return JSON.parse(process.env.SISO_HEAVY_PROBE_JSON); } catch { return {}; }
  }
  const cacheDir = join(homedir(), '.cache', 'siso-remote-offload');
  const cacheFile = join(cacheDir, `fleet-${project || 'any'}.json`);
  try {
    const cached = JSON.parse(readFileSync(cacheFile, 'utf8'));
    if (Date.now() - cached.at < PROBE_TTL_MS && JSON.stringify(cached.candidates) === JSON.stringify(candidates)) {
      return cached.probes;
    }
  } catch {}
  const entries = await Promise.all(candidates.map(async h => [h, await probeOneHost(h, project)]));
  const probes = Object.fromEntries(entries);
  try {
    mkdirSync(cacheDir, { recursive: true });
    writeFileSync(cacheFile, JSON.stringify({ at: Date.now(), candidates, probes }));
  } catch {}
  return probes;
}

function heavy(argv) {
  if (argv.some(a => /^(?:--(?:watch\w*|ui|interactive|inspect\S*|pdb|debug|help|version)|-[wi])(?:=|$)/i.test(a))) return false;
  if (argv.some(a => /[\r\n]|(?:password|secret|token|api-key)(?:=|$)/i.test(a))) return false;
  if (['jest', 'pytest', 'vitest'].includes(argv[0])) {
    return argv.slice(1).every(a => a.startsWith('-') || a === 'run') && (argv[0] !== 'vitest' || argv.includes('run'));
  }
  if (argv[0] === 'node') return argv[1] === '--test' && argv.length === 2;
  return isHeavyCommand(argv.map(quote).join(' '));
}

function workspace() {
  const raw = (...args) => execFileSync('git', args, { timeout: 5000, killSignal: 'SIGKILL',
    maxBuffer: 16 * 1024 * 1024, stdio: ['ignore', 'pipe', 'pipe'], env: NONINTERACTIVE_ENV });
  const git = (...args) => raw(...args).toString();
  const root = git('rev-parse', '--show-toplevel').trimEnd();
  const prefix = git('rev-parse', '--show-prefix').trimEnd();
  const head = git('rev-parse', '--verify', 'HEAD').trim();
  const origin = git('remote', 'get-url', 'origin').trim();
  const project = basename(origin, '.git');
  const { never_send: fence } = overlay('bin-siso-remote-offload');  // checkouts whose source must stay on this machine
  if (!/^[\w-][\w.-]*$/.test(project) || (fence && new RegExp(fence, 'i').test(root + '/' + origin))) return null;
  const diff = ['diff', '--no-relative', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-color'];
  const paths = git(...diff, '--name-only', '-z', head, '--', ':/').split('\0');
  // Untracked source would silently change the build. Ignored files never enter the patch.
  if (git('ls-files', '-z', '--others', '--exclude-standard', '--', ':/')
    || paths.some(p => /(^|\/)(\.env(?:\.|$)|\.credentials|\.ssh|\.npmrc|secrets?\b|.*\.(?:pem|key|p12)$)/i.test(p))) return null;
  const patch = raw(...diff, '--binary', head, '--', ':/');
  return { project, prefix, head, patch };
}

function local(argv, reason) {
  // Runs in the caller's own scope on purpose: that keeps the agent's per-scope memory domain and its low CPU/IO weight.
  // A shared batch slice would pool every agent's fallback into one small no-swap memory budget.
  if (reason) console.error('siso-remote-offload: ' + reason + ', running locally');
  const child = spawn(argv[0], argv.slice(1), { stdio: 'inherit', env: NONINTERACTIVE_ENV });
  child.on('error', () => { process.exitCode = 127; });
  child.on('close', code => { process.exitCode = code ?? process.exitCode ?? 1; });
}

function remote(host, argv, { project, prefix, head, patch }) {
  // The start marker is a commit point. After it, even SSH exit 255 must not replay the command.
  const marker = 'siso-start-' + randomUUID();
  const script = `set -eu
export GIT_PAGER=cat PAGER=cat LESS=-FRX
export PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:/opt/homebrew/bin:$PATH"
repo="$HOME/Projects/${project}"
git -C "$repo" cat-file -e ${head}^{commit}
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir "$tmp/tree"
GIT_INDEX_FILE="$tmp/index" git -C "$repo" read-tree ${head}
GIT_INDEX_FILE="$tmp/index" git -C "$repo" checkout-index --all --prefix="$tmp/tree/"
cd "$tmp/tree"
${patch.length ? 'git apply --binary -' : 'cat >/dev/null'}
if [ -d "$repo/node_modules" ] && [ ! -e node_modules ]; then ln -s "$repo/node_modules" node_modules; fi
cd ${quote('./' + prefix)}
command -v ${quote(argv[0])} >/dev/null
echo ${marker} >&2
nice -n 10 ${argv.map(quote).join(' ')}`;
  // Preserves stdin: binary patch delta is piped into the remote tree.
  const child = spawn('ssh', ['-T', '-o', 'BatchMode=yes', '-o', 'StrictHostKeyChecking=yes',
    '-o', 'ConnectTimeout=4', '-o', 'ServerAliveInterval=10', '-o', 'ServerAliveCountMax=2',
    host, 'sh -c ' + quote(script)], { stdio: ['pipe', 'inherit', 'pipe'], env: NONINTERACTIVE_ENV });
  let started = false, pending = '';
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', data => {
    if (started) return process.stderr.write(data);
    pending += data;
    const at = pending.indexOf(marker + '\n');
    if (at < 0) { pending = pending.slice(-marker.length); return; }
    started = true;
    process.stderr.write(pending.slice(at + marker.length + 1));
  });
  child.stdin.on('error', () => {}); // SSH may refuse before reading the delta.
  child.stdin.end(patch);
  child.on('error', () => {}); // 'close' also follows a failed spawn.
  child.on('close', code => {
    if (!started) local(argv, `${host} unavailable or checkout incompatible`);
    else process.exitCode = code ?? 1;
  });
}

async function main() {
  const { values, positionals: argv } = parseArgs({ allowPositionals: true, options: {
    host: { type: 'string', default: 'auto' },
    'min-free-gib': { type: 'string' },
    probe: { type: 'boolean' },
    'dry-run': { type: 'boolean' },
    json: { type: 'boolean' },
    help: { type: 'boolean' },
  } });
  if (values.help) {
    return console.log(`siso-remote-offload [--host ${['auto', ...defaultHosts()].join('|')}] [--min-free-gib 25] [--dry-run] [--probe] -- COMMAND [ARG ...]`);
  }
  const hostArg = values.host;
  if (!argv.length || (hostArg !== 'auto' && !HOST_RE.test(hostArg))) {
    throw Error('expected a host name (or auto) and -- COMMAND');
  }
  const minFreeGiB = Number.parseFloat(values['min-free-gib'] || process.env.SISO_HEAVY_MIN_FREE_GIB || '25');
  const candidates = parseCandidates();
  const eligible = heavy(argv) && process.env.SISO_REMOTE_HEAVY !== '0';

  if (values['dry-run']) {
    if (eligible && hostArg === 'auto' && (values.probe || process.env.SISO_HEAVY_PROBE_JSON)) {
      let project = null;
      try { project = workspace()?.project ?? null; } catch {}
      const probes = await probeFleet(candidates, project);
      const picked = selectHost(candidates, probes, minFreeGiB);
      return console.log(JSON.stringify({
        host: picked.host, candidates, skipped: picked.skipped,
        heavy: eligible, route: picked.host ? 'remote' : 'local', dryRun: true,
      }));
    }
    return console.log(JSON.stringify({
      host: hostArg === 'auto' ? candidates[0] : hostArg,
      candidates: hostArg === 'auto' ? candidates : [hostArg],
      heavy: eligible, route: eligible ? 'remote' : 'local', dryRun: true,
    }));
  }

  if (!eligible) return local(argv);
  let snapshot;
  try { snapshot = workspace(); } catch { return local(argv, 'no compatible Git workspace'); }
  if (!snapshot) return local(argv, 'workspace excluded or incomplete');

  let targetHost = hostArg;
  if (hostArg === 'auto') {
    const probes = await probeFleet(candidates, snapshot.project);
    const picked = selectHost(candidates, probes, minFreeGiB);
    if (!picked.host) return local(argv, `no healthy remote host (${picked.reason})`);
    targetHost = picked.host;
  }
  remote(targetHost, argv, snapshot);
}

if (import.meta.main) {
  main().catch(e => { console.error(e.message); process.exitCode = 2; });
}
