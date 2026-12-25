#!/usr/bin/env node
// siso-mcp-gateway: single loopback-only Streamable HTTP gateway multiplexing N agent sessions onto 1 backend per MCP server.
// Supports 8 lazy backends (codegraph, control, token-factory, library, ui-bank, ui-hub, spells, social), a <250-token 2-tool /mcp/siso facade
// (siso_ask + siso_act) for eager-loading seats, backward-compatible /mcp/<backend> routes, automatic >2 KB CAS spill, and
// numbers-only IDEA-034 metering.
import { execFileSync, spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import { appendFileSync, existsSync, mkdirSync, readFileSync, realpathSync, renameSync, writeFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { parseArgs } from 'node:util';
import { errorKind, releaseHead } from './siso-gateway-meter.mjs';

const DEFAULT_HOST = '127.0.0.1';
const DEFAULT_PORT = 18440;
const REQUEST_TIMEOUT_MS = 30_000;
const DEFAULT_IDLE_TIMEOUT_MS = Number(process.env.SISO_GATEWAY_IDLE_MS ?? 15 * 60_000);
const MAX_BODY_BYTES = 4 * 1024 * 1024;
export const SPILL_THRESHOLD_BYTES = 2_000;
export const SPILL_MAX_SUMMARY_BYTES = 1_600;
export const FACADE_SCHEMA_MAX_BYTES = 1_000;
export const CANONICAL_BACKENDS = Object.freeze([
  'codegraph',
  'control',
  'token-factory',
  'library',
  'ui-bank',
  'ui-hub',
  'spells',
  'social',
]);

// Tools known to mutate state, claim leases, write logs, or trigger compute/fanout; siso_ask directs callers to siso_act.
const ACT_ONLY_TOOLS = new Set([
  'lease_claim',
  'lease_release',
  'friction_report',
  'siso_bets_claim',
  'codegraph_reindex',
  'ui_bank_log_gap',
  'bookmark_item',
  'add_library',
  'spell_exec',
  'demand_echo',
  'tf_ask',
  'tf_log_order',
  'tf_bench_software',
  'tf_fanout',
  'tf_verify_findings',
  'tf_team_create',
  'tf_team_post',
  'tf_team_run_round',
  'tf_gpu',
  'tf_queue_backfill',
  'social_profile_stage',
  'social_draft_create',
  'social_stage_receipt',
  'social_audience_enrich',
  'social_sync',
  'add_work',
  'take_work',
  'next_work',
  'heartbeat_work',
  'release_work',
  'checkpoint_work',
  'split_work',
  'finish_work',
  'block_work',
  'triage_work',
  'data_put',
]);

function isPlainObject(v) {
  return Boolean(v && typeof v === 'object' && !Array.isArray(v));
}

function defaultStateDir(home = homedir()) {
  return process.env.SISO_GATEWAY_STATE_DIR || join(home, '.local', 'state', 'siso-gateway');
}

function resolveCommandSpec(candidates, nodeBin = process.execPath) {
  for (const cand of candidates) {
    if (cand.kind === 'bin' && existsSync(cand.path)) {
      return { command: cand.path, args: cand.args ?? [] };
    }
    if (cand.kind === 'node' && existsSync(cand.path)) {
      return { command: nodeBin, args: ['--no-warnings=ExperimentalWarning', cand.path, ...(cand.args ?? [])] };
    }
  }
  // Fall back to primary canonical candidate; StdioBackend.isAvailable() handles missing binaries cleanly at call/health time.
  const primary = candidates[0];
  if (primary.kind === 'node') {
    return { command: nodeBin, args: ['--no-warnings=ExperimentalWarning', primary.path, ...(primary.args ?? [])] };
  }
  return { command: primary.path, args: primary.args ?? [] };
}

export function defaultBackends(home = homedir()) {
  const localBin = join(home, '.local', 'bin');
  const projects = join(home, 'Projects');
  const worktrees = join(home, 'SISO_Workspace', '_data', 'worktrees');
  const nodeBin = process.execPath;
  const sisoLive = join(worktrees, 'siso', 'live');
  const homebrewPy = '/opt/homebrew/bin/python3';

  return {
    codegraph: {
      ...resolveCommandSpec([
        { kind: 'bin', path: join(localBin, 'siso-codegraph-mcp') },
        { kind: 'bin', path: join(worktrees, 'siso-omarchy', 'main', 'bin', 'siso-codegraph-mcp') },
        { kind: 'bin', path: join(projects, 'siso-os', 'bin', 'siso-codegraph-mcp') },
      ], nodeBin),
      env: { SISO_CODEGRAPH_DB: join(home, '.cache', 'siso-codegraph', 'index.sqlite') },
      timeoutMs: 120_000,
    },
    control: {
      ...resolveCommandSpec([
        { kind: 'bin', path: join(localBin, 'siso-control-mcp') },
        { kind: 'bin', path: join(worktrees, 'siso-omarchy', 'main', 'bin', 'siso-control-mcp') },
        { kind: 'bin', path: join(projects, 'siso-os', 'bin', 'siso-control-mcp') },
      ], nodeBin),
      timeoutMs: 30_000,
    },
    'token-factory': {
      ...resolveCommandSpec([
        { kind: 'node', path: join(home, '.local', 'share', 'siso', 'token-factory', 'current', 'bin', 'tf-mcp.ts') },
        { kind: 'node', path: join(projects, 'siso-token-factory', 'bin', 'tf-mcp.ts') },
        { kind: 'node', path: join(worktrees, 'siso-token-factory', 'main', 'bin', 'tf-mcp.ts') },
      ], nodeBin),
      env: {
        SISO_GPU_BUS_URL: 'http://127.0.0.1:18432',
        TF_REV: '0.6.0',
        TZ: 'UTC',
        ...(existsSync(sisoLive) ? { SISO_AGENCY_REPO: sisoLive } : {}),
      },
      timeoutMs: 120_000,
    },
    library: {
      ...resolveCommandSpec([
        { kind: 'node', path: join(projects, 'siso-world-graph', 'bin', 'wg-mcp.ts') },
        { kind: 'node', path: join(worktrees, 'siso-world-graph', 'main', 'bin', 'wg-mcp.ts') },
      ], nodeBin),
      env: existsSync(homebrewPy) ? { WG_PEOPLE_PYTHON: homebrewPy } : {},
      timeoutMs: 60_000,
    },
    'ui-bank': {
      ...resolveCommandSpec([
        { kind: 'node', path: join(projects, 'siso-ui-bank', 'bin', 'siso-ui-bank-mcp.ts') },
        { kind: 'node', path: join(worktrees, 'siso-ui-bank', 'main', 'bin', 'siso-ui-bank-mcp.ts') },
      ], nodeBin),
      timeoutMs: 30_000,
    },
    // The component catalogue and the owner's picks. Its marks go to one machine-wide file, so siso/live stays clean.
    'ui-hub': {
      ...resolveCommandSpec([
        { kind: 'bin', path: join(sisoLive, 'packages', 'ui', 'bin', 'uihub-mcp') },
      ], nodeBin),
      timeoutMs: 30_000,
    },
    // library, ui-bank and spells spawn the checkout's script itself (never a ~/.local/bin wrapper around it), so
    // StdioBackend.checkoutHead sees the checkout and a fast-forward recycles the child.
    spells: {
      ...resolveCommandSpec([
        { kind: 'node', path: join(projects, 'siso-agent-stack', 'bin', 'siso-spells-mcp.ts') },
        { kind: 'node', path: join(worktrees, 'siso-agent-stack', 'main', 'bin', 'siso-spells-mcp.ts') },
      ], nodeBin),
      env: {
        SISO_CORPUS_DIR: join(projects, 'siso-corpus'),
        SISO_GQ_ATLAS_DIR: join(home, 'SISO_Workspace', 'notes', 'spells-and-god-questions-2026-12-14', 'engine'),
        SISO_IDEAS_LOUNGE_DIR: join(home, 'SISO_Workspace', '_data', 'ideas-lounge'),
        SISO_SPELL_ROOTS: `${join(projects, 'siso-agent-stack')}:${join(projects, 'siso-ui-bank')}`,
        SISO_WORLD_SPELLBOOK_DIR: join(home, 'SISO_Workspace', '_data', 'world-spellbook'),
      },
      timeoutMs: 60_000,
    },
    social: {
      ...resolveCommandSpec([
        { kind: 'node', path: join(projects, 'siso-social', 'bin', 'siso-social-mcp.ts') },
        { kind: 'node', path: join(worktrees, 'siso-social', 'main', 'bin', 'siso-social-mcp.ts') },
      ], nodeBin),
      env: {
        SISO_SOCIAL_URL: 'http://127.0.0.1:5470',
      },
      timeoutMs: 60_000,
    },
  };
}

export function mergeBackendConfigs(defaults, overrides) {
  const out = { ...defaults };
  for (const [name, spec] of Object.entries(overrides ?? {})) {
    if (!spec) {
      delete out[name];
      continue;
    }
    const base = defaults[name] ?? {};
    out[name] = {
      ...base,
      ...spec,
      env: { ...(base.env ?? {}), ...(spec.env ?? {}) },
    };
  }
  return out;
}

export function buildFacadeTools(backendNames = CANONICAL_BACKENDS) {
  const names = [...backendNames];
  const makeTools = (includeEnum) => {
    const backendProp = includeEnum ? { type: 'string', enum: ['*', ...names] } : { type: 'string' };
    return [
      {
        name: 'siso_ask',
        description: 'Read-only query/discovery/batch on SISO backends. Omit backend or "*" to list backends; omit tool to list tools; describe:true for schema; calls:[...] to batch.',
        inputSchema: {
          type: 'object',
          properties: {
            backend: backendProp,
            tool: { type: 'string' },
            args: { type: 'object' },
            describe: { type: 'boolean' },
            calls: { type: 'array', items: { type: 'object' } },
          },
        },
      },
      {
        name: 'siso_act',
        description: 'Run action/lease/validation tool on a SISO backend.',
        inputSchema: {
          type: 'object',
          properties: {
            backend: includeEnum ? { type: 'string', enum: names } : { type: 'string' },
            tool: { type: 'string' },
            args: { type: 'object' },
          },
          required: ['backend', 'tool'],
        },
      },
    ];
  };
  if (names.length === 0) return makeTools(false);
  const withEnum = makeTools(true);
  // Guarantee even custom large backend pools never breach the 1,000-byte facade budget.
  if (Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: withEnum } }), 'utf8') <= FACADE_SCHEMA_MAX_BYTES) {
    return withEnum;
  }
  return makeTools(false);
}

export const FACADE_TOOLS = Object.freeze(buildFacadeTools(CANONICAL_BACKENDS));

export function truncateUtf8(str, maxBytes) {
  if (maxBytes <= 0) return '';
  if (Buffer.byteLength(str, 'utf8') <= maxBytes) return str;
  const buf = Buffer.from(str, 'utf8');
  let end = maxBytes;
  while (end > 0 && (buf[end] & 0xc0) === 0x80) end--;
  return buf.subarray(0, end).toString('utf8');
}

function isLoopbackHostHeader(hostHeader) {
  if (!hostHeader) return true;
  const host = hostHeader.trim().toLowerCase().replace(/^\[|\]$/g, '').split(':')[0];
  return host === '127.0.0.1' || host === 'localhost' || host === '::1';
}

function isNodeCommand(cmd) {
  if (!cmd) return false;
  if (cmd === process.execPath) return true;
  const base = basename(cmd).toLowerCase();
  return base === 'node' || base === 'node.exe';
}

function extractScriptPath(spec) {
  if (!isNodeCommand(spec.command)) return null;
  for (const arg of spec.args ?? []) {
    if (typeof arg === 'string' && !arg.startsWith('-')) {
      return arg;
    }
  }
  return null;
}

export class StdioBackend {
  constructor(name, spec, defaultIdleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS) {
    this.name = name;
    this.spec = spec;
    this.child = null;
    this.buf = '';
    this.seq = 0;
    this.pending = new Map();
    this.requests = 0;
    this.handshakeRequests = 0;
    this.discoveryRequests = 0;
    this.cachedHits = 0;
    this.toolCalls = 0;
    this.toolWrites = 0;
    this.toolErrors = 0;
    this.restarts = 0;
    this.idleReaps = 0;
    this.lastError = null;
    this.lastActivityAt = 0;
    this.idleTimeoutMs = spec.idleTimeoutMs ?? defaultIdleTimeoutMs;
    this.initResult = null;
    this.toolsListResult = null;
    this.initializedSent = false;
    this.reaping = false;
    this.spawnHead = null;
    this.headSeen = { at: -Infinity, head: null };
  }

  // The commit of the release or checkout holding the entry script, read at most once a minute; null outside both.
  checkoutHead(now = Date.now(), fresh = false) {
    if (!fresh && now - this.headSeen.at < 60_000) return this.headSeen.head;
    let head = null;
    try {
      const entry = realpathSync(extractScriptPath(this.spec) ?? this.spec.command);
      head = releaseHead(entry) ?? execFileSync('git', ['-C', dirname(entry), 'rev-parse', 'HEAD'],
        { encoding: 'utf8', timeout: 2_000, stdio: ['ignore', 'pipe', 'ignore'] }).trim();
    } catch {}
    this.headSeen = { at: now, head };
    return head;
  }

  missingBinary() {
    if (!this.spec?.command) return '(empty command)';
    if ((this.spec.command.includes('/') || this.spec.command.includes('\\')) && !existsSync(this.spec.command)) {
      return this.spec.command;
    }
    const script = extractScriptPath(this.spec);
    if (script && (script.includes('/') || script.includes('\\')) && !existsSync(script)) {
      return script;
    }
    return null;
  }

  isAvailable() {
    return this.missingBinary() === null;
  }

  ensureStarted() {
    if (this.child && this.child.exitCode === null && !this.child.killed) return;
    const missing = this.missingBinary();
    if (missing) {
      this.lastError = `missing binary: ${missing}`;
      const err = new Error(`backend ${this.name} unavailable: missing ${missing}`);
      err.code = 'BACKEND_UNAVAILABLE';
      throw err;
    }
    this.buf = '';
    this.reaping = false; // a recycled child still exiting is no longer this.child: its exit is ignored
    const child = spawn(this.spec.command, this.spec.args ?? [], {
      cwd: this.spec.cwd ?? process.cwd(),
      env: { ...process.env, ...(this.spec.env ?? {}) },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    this.child = child;
    this.spawnHead = this.checkoutHead(Date.now(), true);
    // A write to a child that just died raises EPIPE here; unhandled, it would end the whole gateway. Its exit
    // handler already fails the pending requests.
    child.stdin.on('error', (err) => { this.lastError = err.message; });
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => this.#onStdout(chunk));
    child.stderr.setEncoding('utf8');
    child.stderr.on('data', (chunk) => {
      const trimmed = chunk.trim();
      if (trimmed) this.lastError = trimmed.slice(-300);
    });
    child.on('error', (err) => {
      this.lastError = err.message;
      this.#failAll(new Error(`backend ${this.name} spawn error: ${err.message}`));
    });
    child.on('exit', (code, signal) => {
      if (this.child === child) {
        this.child = null;
        this.initResult = null;
        this.toolsListResult = null;
        this.initializedSent = false;
        if (this.reaping) {
          this.reaping = false;
          this.idleReaps++;
          this.#failAll(new Error(`backend ${this.name} reaped while idle`));
        } else {
          this.restarts++;
          this.#failAll(new Error(`backend ${this.name} exited (code=${code}, signal=${signal})`));
        }
      }
    });
  }

  #onStdout(chunk) {
    this.buf += chunk;
    let idx = this.buf.indexOf('\n');
    while (idx !== -1) {
      const line = this.buf.slice(0, idx).trim();
      this.buf = this.buf.slice(idx + 1);
      if (line) this.#handleLine(line);
      idx = this.buf.indexOf('\n');
    }
  }

  #handleLine(line) {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch {
      return;
    }
    if (!msg || typeof msg !== 'object' || msg.id === undefined) return;
    const entry = this.pending.get(msg.id);
    if (!entry) return;
    this.pending.delete(msg.id);
    clearTimeout(entry.timer);
    entry.resolve({ ...msg, id: entry.origId });
  }

  #failAll(err) {
    for (const [id, entry] of this.pending) {
      clearTimeout(entry.timer);
      this.pending.delete(id);
      entry.reject(err);
    }
  }

  async send(rpc, timeoutMs = REQUEST_TIMEOUT_MS) {
    const effectiveTimeout = this.spec.timeoutMs ?? timeoutMs;
    this.lastActivityAt = Date.now();
    // Cache initialize & unparameterized tools/list per child lifecycle so N concurrent agents share one backend cleanly.
    const childAlive = Boolean(this.child && this.child.exitCode === null);
    const emptyParams = !rpc.params || (typeof rpc.params === 'object' && Object.keys(rpc.params).length === 0);
    if (rpc.method === 'initialize' && this.initResult && childAlive) {
      this.requests++;
      this.handshakeRequests++;
      this.cachedHits++;
      return { jsonrpc: '2.0', id: rpc.id, result: this.initResult };
    }
    if (rpc.method === 'tools/list' && emptyParams && this.toolsListResult && childAlive) {
      this.requests++;
      this.discoveryRequests++;
      this.cachedHits++;
      return { jsonrpc: '2.0', id: rpc.id, result: this.toolsListResult };
    }
    if (this.initResult && childAlive) {
      const caps = this.initResult.capabilities || {};
      if (rpc.method === 'resources/list' && !caps.resources) {
        this.requests++;
        this.discoveryRequests++;
        this.cachedHits++;
        return { jsonrpc: '2.0', id: rpc.id, result: { resources: [] } };
      }
      if (rpc.method === 'resources/templates/list' && !caps.resources) {
        this.requests++;
        this.discoveryRequests++;
        this.cachedHits++;
        return { jsonrpc: '2.0', id: rpc.id, result: { resourceTemplates: [] } };
      }
      if (rpc.method === 'prompts/list' && !caps.prompts) {
        this.requests++;
        this.discoveryRequests++;
        this.cachedHits++;
        return { jsonrpc: '2.0', id: rpc.id, result: { prompts: [] } };
      }
    }
    if (rpc.method === 'notifications/initialized' && this.initializedSent && childAlive) {
      this.requests++;
      this.handshakeRequests++;
      this.cachedHits++;
      return null;
    }
    this.ensureStarted();
    this.requests++;
    if (rpc.method === 'initialize' || rpc.method === 'notifications/initialized' || rpc.method === 'ping') {
      this.handshakeRequests++;
    } else if (rpc.method === 'tools/list' || rpc.method === 'resources/list' || rpc.method === 'resources/templates/list' || rpc.method === 'prompts/list') {
      this.discoveryRequests++;
    } else if (rpc.method === 'tools/call') {
      this.toolCalls++;
      if (ACT_ONLY_TOOLS.has(rpc.params?.name)) this.toolWrites++;
    }
    if (!this.child || !this.child.stdin.writable) {
      throw new Error(`backend ${this.name} stdin not writable`);
    }
    if (rpc.id === undefined || rpc.id === null) {
      if (rpc.method === 'notifications/initialized') this.initializedSent = true;
      try {
        this.child.stdin.write(`${JSON.stringify(rpc)}\n`, (err) => {
          if (err) this.lastError = err.message;
        });
      } catch (err) {
        this.lastError = err.message;
      }
      return null;
    }
    const seqId = ++this.seq;
    const origId = rpc.id;
    const wire = { ...rpc, id: seqId };
    const reply = await new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(seqId);
        reject(new Error(`backend ${this.name} request timeout (${effectiveTimeout}ms)`));
      }, effectiveTimeout);
      this.pending.set(seqId, { origId, resolve, reject, timer });
      try {
        this.child.stdin.write(`${JSON.stringify(wire)}\n`, (err) => {
          if (err) {
            clearTimeout(timer);
            this.pending.delete(seqId);
            reject(err);
          }
        });
      } catch (err) {
        clearTimeout(timer);
        this.pending.delete(seqId);
        reject(err);
      }
    });
    this.lastActivityAt = Date.now();
    if (rpc.method === 'tools/call' && (reply?.error || reply?.result?.isError)) {
      this.toolErrors++;
    }
    if (rpc.method === 'initialize' && reply && reply.result && !reply.error) {
      this.initResult = reply.result;
    }
    if (rpc.method === 'tools/list' && emptyParams && reply && reply.result && !reply.error) {
      this.toolsListResult = reply.result;
    }
    return reply;
  }

  // Recycle a child with nothing in flight once it has idled out or its checkout moved to a new HEAD (a fast-forward).
  reapIfIdle(now = Date.now()) {
    if (!this.child || this.child.exitCode !== null) return false;
    if (this.pending.size > 0) return false;
    const idle = this.idleTimeoutMs > 0 && now - this.lastActivityAt >= this.idleTimeoutMs;
    const head = idle ? null : this.checkoutHead(now);
    if (!idle && !this.spawnHead) this.spawnHead = head;  // a failed read at spawn (git timed out) never disables recycling
    if (!idle && !(head && head !== this.spawnHead)) return false;
    this.reaping = true;
    this.initResult = null;
    this.toolsListResult = null;
    this.initializedSent = false;
    this.child.kill('SIGTERM');
    return true;
  }

  status() {
    const missing = this.missingBinary();
    return {
      available: missing === null,
      missing,
      running: Boolean(this.child && this.child.exitCode === null),
      pid: this.child?.pid ?? null,
      inflight: this.pending.size,
      requests: this.requests,
      handshakeRequests: this.handshakeRequests,
      discoveryRequests: this.discoveryRequests,
      cachedHits: this.cachedHits,
      toolCalls: this.toolCalls,
      toolWrites: this.toolWrites,
      toolErrors: this.toolErrors,
      restarts: this.restarts,
      idleReaps: this.idleReaps,
      head: this.spawnHead?.slice(0, 12) ?? null,
      lastError: this.lastError,
    };
  }

  close() {
    this.#failAll(new Error(`gateway shutting down (${this.name})`));
    if (this.child && this.child.exitCode === null) {
      this.child.kill('SIGTERM');
    }
    this.child = null;
    this.initResult = null;
    this.toolsListResult = null;
    this.initializedSent = false;
  }
}

// Our own checkout fast-forwarded: once nothing is in flight, stop(75) so launchd KeepAlive or systemd's
// Restart=on-failure starts the new code, instead of a supervisor killing the gateway mid-call.
export function exitWhenMoved(gw, entry, stop, everyMs = 60_000) {
  const self = new StdioBackend('self', { command: entry });
  let head = self.checkoutHead(0, true);
  return setInterval(() => {
    const now = self.checkoutHead(Date.now(), true);
    head ||= now;  // a failed first read only delays the baseline, never disables the restart
    if (now && now !== head && [...gw.pool.values()].every((b) => !b.pending.size)) stop(75);
  }, everyMs).unref();
}

function appendMeter(stateDir, entry) {
  try {
    mkdirSync(stateDir, { recursive: true, mode: 0o700 });
    appendFileSync(join(stateDir, 'meter.jsonl'), `${JSON.stringify(entry)}\n`, { encoding: 'utf8', mode: 0o600 });
  } catch {
    // Metering must never fail a tool call.
  }
}

function writeCasSpill(stateDir, payloadJson) {
  const buf = Buffer.from(payloadJson, 'utf8');
  const sha256 = createHash('sha256').update(buf).digest('hex');
  const spillsDir = join(stateDir, 'spills');
  mkdirSync(spillsDir, { recursive: true, mode: 0o700 });
  const spillPath = join(spillsDir, `${sha256}.json`);
  if (!existsSync(spillPath)) {
    const tmp = `${spillPath}.${process.pid}.${Date.now()}.tmp`;
    writeFileSync(tmp, buf, { mode: 0o600 });
    renameSync(tmp, spillPath);
  }
  return { spillPath, sha256, bytes: buf.length };
}

function extractPreviewSource(result) {
  if (isPlainObject(result) && Array.isArray(result.content)) {
    const texts = result.content
      .filter((c) => isPlainObject(c) && typeof c.text === 'string')
      .map((c) => c.text);
    if (texts.length > 0) return texts.join('\n');
  }
  return typeof result === 'string' ? result : JSON.stringify(result);
}

function buildSpilledReply({ id, result, spillPath, sha256, rawBytes, maxSummaryBytes, asMcpContent }) {
  const isError = isPlainObject(result) && result.isError === true;
  const header = `[spilled ${rawBytes}B -> ${spillPath} (sha256:${sha256.slice(0, 12)})]`;
  const previewSource = extractPreviewSource(result).replace(/\s+/g, ' ').trim();
  const buildEnvelope = (previewStr) => {
    const text = previewStr ? `${header}\n${previewStr}` : header;
    if (asMcpContent) {
      const res = {
        content: [{ type: 'text', text }],
        spill: { path: spillPath, sha256, bytes: rawBytes },
      };
      if (isError) res.isError = true;
      return {
        jsonrpc: '2.0',
        id,
        result: res,
      };
    }
    const res = {
      spilled: true,
      path: spillPath,
      sha256,
      bytes: rawBytes,
      summary: text,
    };
    if (isError) res.isError = true;
    return {
      jsonrpc: '2.0',
      id,
      result: res,
    };
  };

  const baseBytes = Buffer.byteLength(JSON.stringify(buildEnvelope('')), 'utf8');
  let budget = Math.max(0, maxSummaryBytes - baseBytes - 4);
  let candidate = previewSource ? truncateUtf8(previewSource, budget) : '';
  let envelope = buildEnvelope(candidate);
  // JSON escaping (\n, \", unicode) can expand bytes slightly; trim until guaranteed <= maxSummaryBytes.
  while (candidate.length > 0 && Buffer.byteLength(JSON.stringify(envelope), 'utf8') > maxSummaryBytes) {
    const over = Buffer.byteLength(JSON.stringify(envelope), 'utf8') - maxSummaryBytes;
    budget = Math.max(0, Buffer.byteLength(candidate, 'utf8') - Math.max(over, 16));
    candidate = truncateUtf8(candidate, budget);
    envelope = buildEnvelope(candidate);
  }
  return envelope;
}

function applySpillGuard({ reply, id, stateDir, thresholdBytes, maxSummaryBytes, forceMcpContent = false }) {
  if (!reply || !isPlainObject(reply) || reply.error !== undefined || reply.result === undefined) {
    const returnedBytes = reply ? Buffer.byteLength(JSON.stringify(reply), 'utf8') : 0;
    return { reply, outBytes: returnedBytes, returnedBytes, spilled: false };
  }
  const serializedReply = JSON.stringify(reply);
  const outBytes = Buffer.byteLength(serializedReply, 'utf8');
  if (outBytes <= thresholdBytes) {
    return { reply, outBytes, returnedBytes: outBytes, spilled: false };
  }
  const fullOutputJson = JSON.stringify(reply.result, null, 2);
  const { spillPath, sha256, bytes } = writeCasSpill(stateDir, fullOutputJson);
  const asMcpContent = forceMcpContent || (isPlainObject(reply.result) && Array.isArray(reply.result.content));
  const spilledReply = buildSpilledReply({
    id: id ?? reply.id ?? null,
    result: reply.result,
    spillPath,
    sha256,
    rawBytes: Math.max(outBytes, bytes),
    maxSummaryBytes,
    asMcpContent,
  });
  const returnedBytes = Buffer.byteLength(JSON.stringify(spilledReply), 'utf8');
  return { reply: spilledReply, outBytes, returnedBytes, spilled: true };
}

function normalizeToMcpResult(rawResult) {
  if (isPlainObject(rawResult) && Array.isArray(rawResult.content)) {
    return rawResult;
  }
  const text = typeof rawResult === 'string' ? rawResult : JSON.stringify(rawResult);
  return { content: [{ type: 'text', text }] };
}

function mcpToolError(id, message) {
  return {
    jsonrpc: '2.0',
    id,
    result: {
      isError: true,
      content: [{ type: 'text', text: message }],
    },
  };
}

export function createGateway({
  backends = defaultBackends(),
  host = DEFAULT_HOST,
  port = DEFAULT_PORT,
  timeoutMs = REQUEST_TIMEOUT_MS,
  idleTimeoutMs = DEFAULT_IDLE_TIMEOUT_MS,
  stateDir = defaultStateDir(),
  spillThresholdBytes = SPILL_THRESHOLD_BYTES,
  spillMaxSummaryBytes = SPILL_MAX_SUMMARY_BYTES,
} = {}) {
  if (host !== '127.0.0.1' && host !== '::1' && host !== 'localhost') {
    throw new Error(`refusing non-loopback bind host "${host}"`);
  }
  const pool = new Map();
  for (const [name, spec] of Object.entries(backends)) {
    if (name === 'siso') {
      throw new Error('backend name "siso" is reserved for the /mcp/siso facade');
    }
    pool.set(name, new StdioBackend(name, spec, idleTimeoutMs));
  }
  const sweepIntervalMs = idleTimeoutMs > 0 ? Math.max(50, Math.min(60_000, Math.floor(idleTimeoutMs / 2))) : 0;
  const idleSweepTimer = sweepIntervalMs > 0
    ? setInterval(() => {
        const now = Date.now();
        for (const b of pool.values()) b.reapIfIdle(now);
      }, sweepIntervalMs)
    : null;
  if (idleSweepTimer && typeof idleSweepTimer.unref === 'function') idleSweepTimer.unref();
  // Preserve direct routes and /health for diagnosis. Advertise only installed backends not marked `facade: false`.
  const installed = [...pool]
    .filter(([, backend]) => backend.isAvailable() && backend.spec?.facade !== false)
    .map(([name]) => name);
  const facadeTools = buildFacadeTools(installed);
  const facadeSchemaBytes = Buffer.byteLength(
    JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: facadeTools } }),
    'utf8',
  );
  const startedAt = Date.now();
  const spillStats = { spills: 0, savedBytes: 0 };

  const recordMeter = ({ route, backend, method = null, tool = null, inBytes, outBytes, returnedBytes, spilled, durationMs, kind }) => {
    const savedBytes = Math.max(0, outBytes - returnedBytes);
    if (spilled) {
      spillStats.spills++;
      spillStats.savedBytes += savedBytes;
    }
    appendMeter(stateDir, {
      ts: Date.now(),
      route,
      backend,
      ...(method ? { method } : {}),
      ...(tool ? { tool } : {}),
      inBytes,
      outBytes,
      returnedBytes,
      savedBytes,
      spilled: Boolean(spilled),
      durationMs,
      ok: !kind,
      ...(kind ? { errorKind: kind } : {}),
    });
  };

  async function handleDirectRpc(backendName, backend, rpc) {
    const t0 = Date.now();
    const inBytes = Buffer.byteLength(JSON.stringify(rpc), 'utf8');
    const rpcMethod = typeof rpc?.method === 'string' ? rpc.method : null;
    const rpcTool = rpcMethod === 'tools/call' && typeof rpc?.params?.name === 'string' ? rpc.params.name : null;
    let rawReply;
    try {
      rawReply = await backend.send(rpc, timeoutMs);
    } catch (err) {
      recordMeter({
        route: 'backend',
        backend: backendName,
        method: rpcMethod,
        tool: rpcTool,
        inBytes,
        outBytes: 0,
        returnedBytes: 0,
        spilled: false,
        durationMs: Date.now() - t0,
        kind: errorKind({ err }),
      });
      throw err;
    }
    if (rawReply === null) {
      return null;
    }
    // Preserve initialize/tools/list/ping schemas intact for Claude deferred ToolSearch; spill large tools/call replies.
    if (rpc.method === 'tools/call') {
      const guarded = applySpillGuard({
        reply: rawReply,
        id: rpc.id,
        stateDir,
        thresholdBytes: spillThresholdBytes,
        maxSummaryBytes: spillMaxSummaryBytes,
        forceMcpContent: false,
      });
      recordMeter({
        route: 'backend',
        backend: backendName,
        method: rpcMethod,
        tool: rpcTool,
        inBytes,
        outBytes: guarded.outBytes,
        returnedBytes: guarded.returnedBytes,
        spilled: guarded.spilled,
        durationMs: Date.now() - t0,
        kind: errorKind({ method: rpcMethod, reply: rawReply }),
      });
      return guarded.reply;
    }
    const outBytes = Buffer.byteLength(JSON.stringify(rawReply), 'utf8');
    recordMeter({
      route: 'backend',
      backend: backendName,
      method: rpcMethod,
      tool: rpcTool,
      inBytes,
      outBytes,
      returnedBytes: outBytes,
      spilled: false,
      durationMs: Date.now() - t0,
      kind: errorKind({ method: rpcMethod, reply: rawReply }),
    });
    return rawReply;
  }

  async function handleFacadeCall(id, name, rawArgs, inBytes) {
    if (name !== 'siso_ask' && name !== 'siso_act') {
      return { jsonrpc: '2.0', id, error: { code: -32602, message: `Unknown tool: ${name}` } };
    }
    const args = isPlainObject(rawArgs) ? rawArgs : {};
    const backendName = typeof args.backend === 'string' ? args.backend.trim() : '';
    const toolName = typeof args.tool === 'string' ? args.tool.trim() : '';
    // A call turned away here never reaches a backend, so the meter hears of it from here.
    const refuse = (kind, message) => {
      recordMeter({
        route: 'siso',
        backend: pool.has(backendName) ? backendName : 'siso',
        method: 'tools/call',
        tool: toolName,
        inBytes,
        outBytes: 0,
        returnedBytes: 0,
        spilled: false,
        durationMs: 0,
        kind,
      });
      return mcpToolError(id, message);
    };

    // Multi-call read-only batch fanout in 1 LLM turn (max 8 calls)
    if (name === 'siso_ask' && Array.isArray(args.calls) && args.calls.length > 0) {
      if (args.calls.length > 8) {
        return refuse('batch_too_big', 'siso_ask calls batch supports at most 8 calls per turn');
      }
      const batchResults = await Promise.all(
        args.calls.map(async (item, idx) => {
          if (!isPlainObject(item)) return { index: idx, ok: false, error: 'invalid call object' };
          const sub = await handleFacadeCall(`${id}:${idx}`, 'siso_ask', {
            backend: item.backend,
            tool: item.tool,
            args: item.args,
            describe: item.describe,
          }, 0);
          return { index: idx, backend: item.backend, tool: item.tool, result: sub.result ?? sub.error };
        })
      );
      const wrappedBatch = { jsonrpc: '2.0', id, result: normalizeToMcpResult({ batch: batchResults }) };
      return applySpillGuard({
        reply: wrappedBatch,
        id,
        stateDir,
        thresholdBytes: spillThresholdBytes,
        maxSummaryBytes: spillMaxSummaryBytes,
        forceMcpContent: true,
      }).reply;
    }

    const toolArgs = isPlainObject(args.args) ? args.args : {};
    const wantDescribe = args.describe === true;

    // Discovery shortcut: siso_ask with no backend (or "*") lists all facade-visible backends and availability.
    if (name === 'siso_ask' && (!backendName || backendName === '*')) {
      const list = {};
      for (const [bName, b] of pool) {
        if (b.spec?.facade === false) continue;
        list[bName] = { available: b.isAvailable(), running: Boolean(b.child && b.child.exitCode === null) };
      }
      return { jsonrpc: '2.0', id, result: normalizeToMcpResult(list) };
    }

    const backend = pool.get(backendName);
    if (!backend) {
      return refuse('unknown_backend', `unknown backend "${backendName}"; available: ${installed.join(', ')}`);
    }
    if (backend.spec?.facade === false) {
      return refuse('direct_only', `backend "${backendName}" is direct-only (facade disabled); connect to /mcp/${backendName}`);
    }
    if (!backend.isAvailable()) {
      return refuse('backend_unavailable', `backend "${backendName}" unavailable on this host (missing binary)`);
    }

    if (name === 'siso_act' && !toolName) {
      return refuse('missing_tool', 'siso_act requires "tool"');
    }

    if (name === 'siso_ask' && toolName && !wantDescribe && ACT_ONLY_TOOLS.has(toolName)) {
      return refuse('needs_siso_act', `tool "${toolName}" is mutating; call siso_act instead`);
    }

    const isDiscovery = name === 'siso_ask' && (!toolName || toolName === 'list' || toolName === 'tools/list' || wantDescribe);
    const backendRpc = isDiscovery
      ? { jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} }
      : { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: toolName, arguments: toolArgs } };

    const meterCall = { route: 'siso', backend: backendName, method: backendRpc.method, tool: isDiscovery ? null : toolName, inBytes };
    const t0 = Date.now();
    let backendReply;
    try {
      backendReply = await backend.send(backendRpc, timeoutMs);
    } catch (err) {
      recordMeter({
        ...meterCall,
        outBytes: 0,
        returnedBytes: 0,
        spilled: false,
        durationMs: Date.now() - t0,
        kind: errorKind({ err }),
      });
      return mcpToolError(id, err instanceof Error ? err.message : String(err));
    }

    if (!backendReply || backendReply.error) {
      const msg = backendReply?.error?.message ?? `backend ${backendName} returned empty reply`;
      const errResp = mcpToolError(id, msg);
      const errBytes = Buffer.byteLength(JSON.stringify(errResp), 'utf8');
      recordMeter({
        ...meterCall,
        outBytes: errBytes,
        returnedBytes: errBytes,
        spilled: false,
        durationMs: Date.now() - t0,
        kind: errorKind({ reply: backendReply }),
      });
      return errResp;
    }

    let resultPayload;
    if (isDiscovery) {
      const rawTools = Array.isArray(backendReply.result?.tools) ? backendReply.result.tools : [];
      if (wantDescribe && toolName && toolName !== 'list' && toolName !== 'tools/list') {
        const match = rawTools.find((t) => t.name === toolName);
        if (!match) return refuse('unknown_tool', `tool "${toolName}" not found on backend "${backendName}"`);
        resultPayload = normalizeToMcpResult({ backend: backendName, tool: match });
      } else {
        const tools = rawTools.map((t) => ({
          name: t.name,
          desc: typeof t.description === 'string' ? t.description.slice(0, 120) : '',
          required: Array.isArray(t.inputSchema?.required) ? t.inputSchema.required : [],
        }));
        resultPayload = normalizeToMcpResult({ backend: backendName, tools });
      }
    } else {
      resultPayload = normalizeToMcpResult(backendReply.result);
    }

    const wrapped = { jsonrpc: '2.0', id, result: resultPayload };
    const guarded = applySpillGuard({
      reply: wrapped,
      id,
      stateDir,
      thresholdBytes: spillThresholdBytes,
      maxSummaryBytes: spillMaxSummaryBytes,
      forceMcpContent: true,
    });
    recordMeter({
      ...meterCall,
      outBytes: guarded.outBytes,
      returnedBytes: guarded.returnedBytes,
      spilled: guarded.spilled,
      durationMs: Date.now() - t0,
      kind: errorKind({ reply: backendReply }),
    });
    return guarded.reply;
  }

  async function handleFacadeRpc(rpc) {
    if (!isPlainObject(rpc)) {
      return { jsonrpc: '2.0', id: null, error: { code: -32600, message: 'Invalid Request' } };
    }
    const isNotification = rpc.id === undefined || rpc.id === null;
    const id = rpc.id ?? null;
    const method = rpc.method;
    const params = isPlainObject(rpc.params) ? rpc.params : {};

    if (isNotification && typeof method === 'string' && method.startsWith('notifications/')) {
      return null;
    }
    if (method === 'initialize') {
      return {
        jsonrpc: '2.0',
        id,
        result: {
          protocolVersion: typeof params.protocolVersion === 'string' ? params.protocolVersion : '2024-11-05',
          capabilities: { tools: {} },
          serverInfo: { name: 'siso-mcp-gateway', version: '2.0.0' },
        },
      };
    }
    if (method === 'ping') {
      return { jsonrpc: '2.0', id, result: {} };
    }
    if (method === 'tools/list') {
      return { jsonrpc: '2.0', id, result: { tools: facadeTools } };
    }
    if (method === 'resources/list') {
      return { jsonrpc: '2.0', id, result: { resources: [] } };
    }
    if (method === 'prompts/list') {
      return { jsonrpc: '2.0', id, result: { prompts: [] } };
    }
    if (method === 'tools/call') {
      const inBytes = Buffer.byteLength(JSON.stringify(rpc), 'utf8');
      return handleFacadeCall(id, params.name, params.arguments, inBytes);
    }
    if (isNotification) {
      return null;
    }
    return { jsonrpc: '2.0', id, error: { code: -32601, message: `Method not found: ${String(method)}` } };
  }

  const readBody = (req) => new Promise((resolve, reject) => {
    const chunks = [];
    let bytes = 0;
    req.on('data', (chunk) => {
      bytes += chunk.length;
      if (bytes > MAX_BODY_BYTES) {
        reject(new Error('payload too large'));
        req.destroy();
        return;
      }
      chunks.push(chunk);
    });
    req.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
    req.on('error', reject);
  });

  const server = createServer(async (req, res) => {
    if (!isLoopbackHostHeader(req.headers.host)) {
      res.writeHead(403, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'forbidden non-loopback Host header' }));
      return;
    }
    const url = new URL(req.url ?? '/', `http://${host}:${port}`);
    if (req.method === 'GET' && url.pathname === '/health') {
      const mem = process.memoryUsage();
      const summary = {};
      for (const [name, b] of pool) summary[name] = b.status();
      res.writeHead(200, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        ok: true,
        schema: 'siso.mcp-gateway.health/1',
        pid: process.pid,
        uptimeMs: Date.now() - startedAt,
        rssBytes: mem.rss,
        facade: {
          route: '/mcp/siso',
          tools: facadeTools.length,
          schemaBytes: facadeSchemaBytes,
        },
        spill: {
          thresholdBytes: spillThresholdBytes,
          maxSummaryBytes: spillMaxSummaryBytes,
          spills: spillStats.spills,
          savedBytes: spillStats.savedBytes,
        },
        backends: summary,
      }));
      return;
    }
    const match = /^\/mcp\/([a-z0-9_-]+)$/u.exec(url.pathname);
    if (!match) {
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'unknown route; expected /health, /mcp/siso, or /mcp/<backend>' }));
      return;
    }
    const routeName = match[1];
    const isFacade = routeName === 'siso';
    const backend = isFacade ? null : pool.get(routeName);
    if (!isFacade && !backend) {
      res.writeHead(404, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: `unknown backend "${routeName}"` }));
      return;
    }
    if (req.method === 'DELETE') {
      res.writeHead(204);
      res.end();
      return;
    }
    if (req.method !== 'POST') {
      res.writeHead(405, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: 'method not allowed' }));
      return;
    }
    let bodyText;
    try {
      bodyText = await readBody(req);
    } catch (err) {
      res.writeHead(413, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ error: err instanceof Error ? err.message : String(err) }));
      return;
    }
    let payload;
    try {
      payload = JSON.parse(bodyText);
    } catch {
      res.writeHead(400, { 'content-type': 'application/json' });
      res.end(JSON.stringify({ jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error' } }));
      return;
    }
    try {
      const dispatch = isFacade
        ? (item) => handleFacadeRpc(item)
        : (item) => handleDirectRpc(routeName, backend, item);
      if (Array.isArray(payload)) {
        const results = (await Promise.all(payload.map(dispatch))).filter((x) => x !== null);
        if (results.length === 0) {
          res.writeHead(202);
          res.end();
        } else {
          res.writeHead(200, { 'content-type': 'application/json' });
          res.end(JSON.stringify(results));
        }
        return;
      }
      const reply = await dispatch(payload);
      if (reply === null) {
        res.writeHead(202);
        res.end();
      } else {
        res.writeHead(200, { 'content-type': 'application/json' });
        res.end(JSON.stringify(reply));
      }
    } catch (err) {
      const status = err && typeof err === 'object' && err.code === 'BACKEND_UNAVAILABLE' ? 503 : 502;
      res.writeHead(status, { 'content-type': 'application/json' });
      res.end(JSON.stringify({
        jsonrpc: '2.0',
        id: payload && typeof payload === 'object' && !Array.isArray(payload) ? (payload.id ?? null) : null,
        error: { code: -32000, message: err instanceof Error ? err.message : String(err) },
      }));
    }
  });

  return {
    pool,
    server,
    facadeTools,
    facadeSchemaBytes,
    async listen() {
      await new Promise((resolve, reject) => {
        server.once('error', reject);
        server.listen(port, host, () => resolve());
      });
      const addr = server.address();
      return typeof addr === 'object' && addr ? addr.port : port;
    },
    async close() {
      if (idleSweepTimer) clearInterval(idleSweepTimer);
      for (const b of pool.values()) b.close();
      await new Promise((resolve) => server.close(() => resolve()));
    },
  };
}

if (import.meta.main) {
  const parsed = parseArgs({
    args: process.argv.slice(2),
    options: {
      port: { type: 'string' },
      host: { type: 'string' },
      config: { type: 'string' },
      'state-dir': { type: 'string' },
      help: { type: 'boolean' },
    },
  }).values;
  if (parsed.help) {
    process.stdout.write('usage: siso-mcp-gateway [--port 18440] [--host 127.0.0.1] [--config FILE] [--state-dir DIR]\n');
    process.exit(0);
  }
  const port = Number(parsed.port ?? process.env.SISO_MCP_GATEWAY_PORT ?? DEFAULT_PORT);
  const host = parsed.host ?? DEFAULT_HOST;
  const stateDir = parsed['state-dir'] ?? defaultStateDir();
  let backends = defaultBackends();
  if (parsed.config) {
    if (!existsSync(parsed.config)) {
      process.stderr.write(`siso-mcp-gateway: config not found: ${parsed.config}\n`);
      process.exit(2);
    }
    backends = mergeBackendConfigs(backends, JSON.parse(readFileSync(parsed.config, 'utf8')));
  }
  const gw = createGateway({ backends, host, port, stateDir });
  const boundPort = await gw.listen();
  const avail = [...gw.pool.entries()].map(([k, b]) => `${k}${b.isAvailable() ? '' : '(absent)'}`).join(', ');
  process.stdout.write(`siso-mcp-gateway listening on http://${host}:${boundPort} (/mcp/siso [${gw.facadeSchemaBytes}B]; backends: ${avail})\n`);
  const stop = async (code = 0) => {
    await gw.close();
    process.exit(code);
  };
  process.on('SIGTERM', () => stop());
  process.on('SIGINT', () => stop());
  exitWhenMoved(gw, process.argv[1], stop);
}
