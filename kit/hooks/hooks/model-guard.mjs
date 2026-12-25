#!/usr/bin/env node
// PreToolUse (Agent | Task | T3 delegate_task, create_threads, t3_thread_launch/configure, t3_project_create/update |
// deferred tool_call/call_mcp_tool | Bash acp-mcp-call):
// 1. Every model name goes to siso-os control_plane.route.launch_refusal; legacy Claude <5 and malformed guarded launches
//    fail closed.
// 2. Read-only/scout delegates require a small model at medium/low effort (review stays unrestricted): gemini-helium,
//    claude-haiku-5-5, or claude-sonnet-5-5 on a Google login. That last one has its own weekly allowance: on 23 Dec 2026
//    Gemini was at 0% until the 26th and our Claude plans at 74% and 85%, while it sat at 93% left and this rule refused it.
// 3. Writer cap blocks >1 concurrent writer sharing the same checkout without explicit waiver ([WAIVER:multi-writer...]),
//    while exempting isolated worktrees (isolation:"worktree" / workspaceStrategy.type:"worktree"), remote launches,
//    scout-tier threads, and replacement launches.
// Supports Claude and Antigravity (--agy).
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, readdirSync, readFileSync, realpathSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { stripToolName as strip } from './lib/common.mjs';

const beside = (bin) => { try { return join(dirname(dirname(realpathSync(bin))), 'tools'); } catch { return null; } };
const TOOLS = [process.env.SISO_MODEL_RULE_TOOLS, join(homedir(), '.local', 'share', 'siso-os-live', 'tools'),
  beside(join(homedir(), '.local', 'bin', 'siso-route')), join(homedir(), 'Projects', 'siso-os', 'tools')]
  .find((dir) => dir && existsSync(join(dir, 'control_plane', 'route.py')));
const PYTHON = process.env.SISO_MODEL_GUARD_PYTHON || 'python3';
const MODEL_KEYS = new Set(['model', 'models', 'fallback', 'fallbackmodel', 'fallbackmodels', 'modeloverride']);
const NATIVE = new Set(['Agent', 'Task']);
const LAUNCH = ['delegate_task', 'create_threads', 't3_thread_launch', 't3_thread_configure', 't3_project_create', 't3_project_update'];
const WRITER_TOOLS = new Set(['delegate_task', 'create_threads', 't3_thread_launch']);
const SCOUT_ROLES = new Set(['research', 'scout', 'explore', 'read', 'readonly', 'read-only', 'audit']);
const NON_WRITER_ROLES = new Set([...SCOUT_ROLES, 'review']);
const SCOUT_MODELS = /^(?:gemini-helium|claude-haiku-5-5|haiku)(?:\[\d+[km]\])?$/i;
const PLACEHOLDER_MODELS = new Set(['', 'inherit', 'inherited', 'auto', 'default', 'unknown', 'none', 'null', 'same', 'parent']);
const EFFORT_KEYS = new Set(['thoughtlevel', 'effort', 'reasoningeffort']);
const SCOUT_EFFORTS = new Set(['low', 'medium']);
const SCOUT_CHOICES = 'gemini-helium, claude-haiku-5-5, or claude-sonnet-5-5 on an antigravity login, at medium effort (`siso access plans` shows which has room)';
const GOOGLE_LOGIN = /^antigravity/i;
const SCOUT_TITLE_RE = /^(?:scout|research|audit|review)\b|\b(?:read[- ]?only)\b/i;
const WAIVER_RE = /\[WAIVER:multi-writer\b/i;
const GUARDED = new RegExp(`(^|[^A-Za-z0-9])(${LAUNCH.join('|')})([^A-Za-z0-9_]|$)`);
const LEGACY = /^(?:claude[-_. ]?)?(?:(?:opus|sonnet|haiku)[-_. ]?[1-4](?![0-9])(?:[-_.][0-9]+)*|[1-4](?:[-_.][0-9]+)*[-_. ]?(?:opus|sonnet|haiku))(?:[-_.@].*)?$/i;
const ALLOW_LEGACY = process.env.SISO_MODEL_GUARD_ALLOW_LEGACY === '1';
const isLegacy = (model) => LEGACY.test(String(model).trim()) && /claude|opus|sonnet|haiku/i.test(model);
const FAIL_CLOSED = 'model guard: this launch could not be read, so its model cannot be checked; the guard refuses it rather than let a legacy model through. Retry with a well-formed call naming an approved model (Claude Opus/Sonnet/Haiku 5.5).';
const RULE = `import json, sys
sys.path.insert(0, sys.argv[1])
from control_plane.route import launch_refusal
print(json.dumps([launch_refusal(n, helper=sys.argv[2] == "helper") for n in json.load(sys.stdin)]))`;

function names(value, depth = 0, out = []) {
  if (depth > 6 || value === null || typeof value !== 'object') return out;
  for (const [key, inner] of Object.entries(value)) {
    if (MODEL_KEYS.has(key.replace(/[-_]/g, '').toLowerCase())) {
      for (const v of [inner].flat()) {
        if (typeof v === 'string') out.push(v);
        else names(v, depth + 1, out);
      }
    } else if (inner && typeof inner === 'object') names(inner, depth + 1, out);
  }
  return out;
}

function bashModels(command) {
  const out = [];
  for (const m of command.matchAll(/"([A-Za-z_-]+)"\s*:\s*"([^"]+)"/g)) {
    if (MODEL_KEYS.has(m[1].replace(/[-_]/g, '').toLowerCase())) out.push(m[2]);
  }
  for (const m of command.matchAll(/--model[= ]+["']?([A-Za-z0-9_.@-]+)/g)) out.push(m[1]);
  return out;
}

function parseAcpCall(command) {
  const m = command.match(new RegExp(`\\bacp-mcp-call\\b[^\\n;|&]*\\b(${LAUNCH.join('|')})\\b\\s+(['"])([\\s\\S]*?)\\2`));
  if (!m) return null;
  try {
    const parsed = JSON.parse(m[3]);
    return parsed && typeof parsed === 'object' ? { tool: m[1], input: parsed } : null;
  } catch {
    return null;
  }
}

function refusals(models, helper) {
  if (!TOOLS) return null;
  const r = spawnSync(PYTHON, ['-I', '-c', RULE, TOOLS, helper ? 'helper' : 'launch'], { input: JSON.stringify(models), encoding: 'utf8',
    timeout: Number(process.env.SISO_MODEL_GUARD_TIMEOUT_MS) || 4000, killSignal: 'SIGKILL', maxBuffer: 1 << 20 });
  if (r.error || r.signal || r.status !== 0) return null;
  const out = JSON.parse(r.stdout);
  return Array.isArray(out) && out.length === models.length ? out : null;
}

function efforts(value, depth = 0, out = []) {
  if (depth > 6 || value === null || typeof value !== 'object') return out;
  if (Array.isArray(value)) {
    for (const entry of value) {
      if (entry && typeof entry === 'object' && typeof entry.id === 'string' && EFFORT_KEYS.has(entry.id.replace(/[-_]/g, '').toLowerCase()) && typeof entry.value === 'string') {
        out.push(entry.value);
      } else {
        efforts(entry, depth + 1, out);
      }
    }
    return out;
  }
  for (const [key, inner] of Object.entries(value)) {
    if (EFFORT_KEYS.has(key.replace(/[-_]/g, '').toLowerCase()) && typeof inner === 'string') {
      out.push(inner);
    } else if (inner && typeof inner === 'object') {
      efforts(inner, depth + 1, out);
    }
  }
  return out;
}

function hasWriterWaiver(input, item) {
  if (process.env.SISO_ALLOW_MULTI_WRITER === '1') return true;
  if (input?.allowMultipleWriters === true || item?.allowMultipleWriters === true || input?.writerWaiver || item?.writerWaiver) return true;
  for (const obj of [input, item]) {
    if (!obj || typeof obj !== 'object') continue;
    for (const k of ['task', 'message', 'prompt', 'title']) {
      if (typeof obj[k] === 'string' && WAIVER_RE.test(obj[k])) return true;
    }
  }
  return false;
}

function isIsolatedWorktree(input, item) {
  const iso = String(item?.isolation || input?.isolation || '').trim().toLowerCase();
  if (iso === 'worktree') return true;
  const ws = item?.workspaceStrategy || input?.workspaceStrategy;
  if (ws && typeof ws === 'object' && String(ws.type || '').toLowerCase() === 'worktree') return true;
  return false;
}

function isScoutModel(model, item) {
  const name = String(model).trim();
  const login = item?.target?.providerInstanceId ?? item?.providerInstanceId ?? '';
  return SCOUT_MODELS.test(name) || (/^claude-sonnet-5-5$/i.test(name) && GOOGLE_LOGIN.test(String(login).trim()));
}

function isScoutTierModelOnly(item) {
  const ms = names(item).filter((m) => !PLACEHOLDER_MODELS.has(String(m).trim().toLowerCase()));
  return ms.length > 0 && ms.every((m) => isScoutModel(m, item));
}

function localEnvironmentId() {
  try {
    return readFileSync(join(process.env.T3CODE_HOME || join(homedir(), '.t3'), 'userdata', 'environment-id'), 'utf8').trim() || null;
  } catch {
    return null;
  }
}

function isRemoteLaunch(input, item) {
  const envId = item?.environmentId || item?.target?.environmentId || input?.environmentId || input?.target?.environmentId;
  if (!envId) return false;
  const local = localEnvironmentId();
  return !local || envId !== local;
}

function checkScoutTier(tool, input) {
  const isNative = NATIVE.has(tool);
  const items = tool === 'create_threads' && Array.isArray(input.threads) ? input.threads : [input];
  for (const item of items) {
    if (!item || typeof item !== 'object') continue;
    const roleRaw = isNative ? (item.subagent_type || item.role || '') : (item.role || input.role || '');
    const role = String(roleRaw).trim().toLowerCase();
    const isScout = SCOUT_ROLES.has(role) || item.readOnly === true;
    if (!isScout) continue;
    const label = role || 'readOnly';
    const itemModels = names(item);
    const chosen = itemModels.filter((m) => !PLACEHOLDER_MODELS.has(String(m).trim().toLowerCase()));
    if (!isNative && !chosen.length) {
      return `model guard: read-only/scout delegate (role=${label}) must explicitly use ${SCOUT_CHOICES}.`;
    }
    const badModels = chosen.filter((m) => !isScoutModel(m, item));
    if (badModels.length) {
      return `model guard: read-only/scout delegate (role=${label}) must use ${SCOUT_CHOICES} (got ${badModels.join(', ')}).`;
    }
    const badEfforts = efforts(item).filter((e) => !SCOUT_EFFORTS.has(String(e).trim().toLowerCase()));
    if (badEfforts.length) {
      return `model guard: read-only/scout delegate (role=${label}) must run at medium or low effort (got ${badEfforts.join(', ')}).`;
    }
  }
  return null;
}

function sqlQuote(str) {
  return `'${String(str).replace(/'/g, "''")}'`;
}

// The newest statev<N>.sqlite, whose schema is read below. A T3 from before it (state.sqlite) has no such threads: null.
function threadStore(data) {
  let names;
  try { names = readdirSync(data); } catch { return null; }
  const newest = Math.max(...names.map((name) => Number(/^statev(\d+)\.sqlite$/.exec(name)?.[1] ?? -1)));
  return newest < 0 ? null : join(data, `statev${newest}.sqlite`);
}

function querySqlite(dbPath, sql) {
  if (!dbPath || !existsSync(dbPath)) return null;
  try {
    return execFileSync('sqlite3', ['-readonly', '-separator', '\t', dbPath, sql], {
      encoding: 'utf8',
      stdio: ['ignore', 'pipe', 'ignore'],
      timeout: 1500,
    }).trim();
  } catch {
    return null;
  }
}

function normWorktree(p) {
  const s = String(p || '').trim().replace(/\/+$/, '');
  return s || '__root__';
}

function checkWriterCap(tool, input) {
  if (!WRITER_TOOLS.has(tool)) return null;
  const items = tool === 'create_threads' && Array.isArray(input.threads) ? input.threads : [input];
  const writers = [];
  for (const item of items) {
    if (!item || typeof item !== 'object') continue;
    if (hasWriterWaiver(input, item)) continue;
    if (isIsolatedWorktree(input, item)) continue;
    if (isRemoteLaunch(input, item)) continue;
    const role = String(item.role || input.role || '').trim().toLowerCase();
    if (NON_WRITER_ROLES.has(role) || item.readOnly === true) continue;
    // Scout-tier launches (Helium/Haiku) are never treated as conflicting writers.
    if (!role && isScoutTierModelOnly(item)) continue;
    const projectId = item.projectId || item.target?.projectId || input.projectId || input.target?.projectId || null;
    const ws = item.workspaceStrategy || input.workspaceStrategy;
    const explicitPath = ws?.type === 'existing_worktree' ? ws.worktreePath : null;
    writers.push({ item, projectId, explicitPath });
  }
  if (!writers.length) return null;

  // Same-call batch cap: launching >1 non-worktree writer into the same project/checkout in one create_threads call.
  const seenCheckouts = new Map();
  for (const w of writers) {
    const key = `${w.projectId || '__current__'}::${normWorktree(w.explicitPath)}`;
    seenCheckouts.set(key, (seenCheckouts.get(key) || 0) + 1);
    if (seenCheckouts.get(key) > 1) {
      const label = w.projectId || 'current project';
      return `model guard: writer cap blocks launching >1 concurrent writer sharing the same checkout in ${label}. Use isolation:"worktree" / workspaceStrategy.type:"worktree", or add [WAIVER:multi-writer: <reason>].`;
    }
  }

  // Top-level replacement thread launches (t3_thread_launch) are exempt from the local active-writer DB block so
  // threads rotating at 2,000 items or standing leads can launch cleanly without deadlocking.
  if (tool === 't3_thread_launch') return null;

  const explicitDb = process.env.SISO_T3_DB;
  const callerEnv = process.env.T3CODE_THREAD_ID || '';
  const agyConv = process.env.ANTIGRAVITY_CONVERSATION_ID || '';
  if (!explicitDb && !callerEnv && !agyConv) return null;
  const dbPath = explicitDb || threadStore(join(process.env.T3CODE_HOME || join(homedir(), '.t3'), 'userdata'));
  if (!dbPath || !existsSync(dbPath)) return null;

  let callerId = callerEnv;
  if (!callerId && agyConv && /^[A-Za-z0-9_.:-]+$/.test(agyConv)) {
    callerId = querySqlite(dbPath,
      `SELECT thread_id FROM orchestration_v2_projection_provider_threads WHERE payload_json LIKE ${sqlQuote(`%${agyConv}%`)} LIMIT 1;`) || '';
  }
  let callerProject = null;
  let callerWorktree = '__root__';
  if (callerId) {
    const info = querySqlite(dbPath,
      `SELECT project_id, COALESCE(json_extract(payload_json, '$.worktreePath'), '') FROM orchestration_v2_projection_threads WHERE thread_id = ${sqlQuote(callerId)} LIMIT 1;`);
    if (info) {
      const [p, wt] = info.split('\t');
      callerProject = p || null;
      callerWorktree = normWorktree(wt);
    }
  }

  for (const w of writers) {
    const targetProject = w.projectId || callerProject;
    if (!targetProject) continue;
    const targetWorktree = w.explicitPath ? normWorktree(w.explicitPath) : callerWorktree;
    const rows = querySqlite(dbPath,
      `SELECT DISTINCT t.thread_id, t.title, COALESCE(json_extract(t.payload_json, '$.worktreePath'), ''), `
      + `COALESCE(json_extract(t.payload_json, '$.modelSelection.model'), ''), `
      + `COALESCE(json_extract(t.payload_json, '$.role'), '') `
      + `FROM orchestration_v2_projection_threads t `
      + `JOIN orchestration_v2_projection_runs r ON r.thread_id = t.thread_id `
      + `WHERE t.project_id = ${sqlQuote(targetProject)} `
      + `AND t.deleted_at IS NULL AND t.archived_at IS NULL `
      + `AND json_extract(t.payload_json, '$.settledAt') IS NULL `
      + `AND r.status IN ('running', 'starting', 'preparing', 'queued', 'waiting') `
      + (callerId ? `AND t.thread_id != ${sqlQuote(callerId)} ` : '')
      + `LIMIT 20;`);
    if (!rows) continue;
    const activeWriters = rows.split('\n').filter(Boolean)
      .map((line) => {
        const [id, title, wt, model, role] = line.split('\t');
        return { id, title, wt: normWorktree(wt), model: String(model || ''), role: String(role || '').toLowerCase() };
      })
      .filter((t) => t.wt === targetWorktree)
      .filter((t) => !NON_WRITER_ROLES.has(t.role))
      .filter((t) => !SCOUT_MODELS.test(t.model))
      .filter((t) => !SCOUT_TITLE_RE.test(t.title || ''));
    if (activeWriters.length >= 1) {
      const namesList = activeWriters.slice(0, 3).map((t) => t.title || t.id).join(', ');
      return `model guard: writer cap (>1 active writer sharing this checkout in ${targetProject}: ${namesList}). Use isolation:"worktree", wait for it to finish, or add [WAIVER:multi-writer: <reason>].`;
    }
  }
  return null;
}

function unwrapLaunch(payload) {
  const isAgy = process.argv.includes('--agy') || Boolean(payload?.toolCall);
  const rawName = isAgy ? payload?.toolCall?.name : payload?.tool_name;
  let input = isAgy ? payload?.toolCall?.args : payload?.tool_input;
  let tool = strip(rawName);
  if (tool === 'tool_call' && input && typeof input === 'object' && typeof input.name === 'string') {
    tool = strip(input.name);
    input = input.arguments || input.args;
  } else if ((tool === 'call_mcp_tool' || tool === 'mcp_tool') && input && typeof input === 'object') {
    const inner = strip(input.ToolName || input.toolName);
    const outer = input.Arguments || input.arguments;
    if (inner === 'tool_call' && outer && typeof outer === 'object' && typeof outer.name === 'string') {
      tool = strip(outer.name);
      input = outer.arguments || outer.args;
    } else if (inner) {
      tool = inner;
      input = outer;
    }
  }
  return { isAgy, tool, input };
}

let guarded = false, payload = null, agyMode = process.argv.includes('--agy');
function main() {
  let raw = '';
  try { raw = readFileSync(0, 'utf8'); } catch { raw = ''; }
  guarded = /"(?:tool_name|name)"\s*:\s*"(?:Agent|Task|(?:mcp__)?t3[-_]code__[a-z_]+|mcp_t3-code_[a-z0-9]+_[a-z_]+)"/.test(raw)
    && (/"(Agent|Task)"/.test(raw) || GUARDED.test(raw));
  try { payload = JSON.parse(raw || '{}'); } catch { return guarded ? { deny: FAIL_CLOSED } : null; }
  const unwrapped = unwrapLaunch(payload);
  agyMode = unwrapped.isAgy;
  let { tool, input } = unwrapped;
  const isShell = tool === 'Bash' || tool === 'run_command' || tool === 'exec_command';
  let bashCmd = '';
  guarded = !isShell && (NATIVE.has(tool) || LAUNCH.includes(tool));
  if (isShell) {
    bashCmd = typeof input?.command === 'string' ? input.command : typeof input?.CommandLine === 'string' ? input.CommandLine : '';
    if (!/acp-mcp-call/.test(bashCmd) || !GUARDED.test(bashCmd)) return null;
    guarded = true;
    const acp = parseAcpCall(bashCmd);
    if (acp) {
      tool = acp.tool;
      input = acp.input;
    }
  }
  if (!guarded) return null;
  if (!input || typeof input !== 'object') return { deny: FAIL_CLOSED };
  const parsedStruct = !isShell || tool !== 'Bash' && tool !== 'run_command' && tool !== 'exec_command';
  const models = [...new Set(parsedStruct ? names(input) : bashModels(bashCmd))];
  const provider = !NATIVE.has(tool);
  const legacy = ALLOW_LEGACY ? [] : models.filter(isLegacy);
  if (legacy.length) return { deny: `model guard: ${legacy.join(', ')} is a legacy model and is blocked for agent launches. Use claude-opus-5-5 (or another approved Claude 5.5 model). Only SISO_MODEL_GUARD_ALLOW_LEGACY=1 (a deliberate legacy comparison) lifts this.` };
  if (!models.length) {
    if (parsedStruct) {
      const scoutDeny = checkScoutTier(tool, input);
      if (scoutDeny) return { deny: scoutDeny };
      const writerDeny = checkWriterCap(tool, input);
      if (writerDeny) return { deny: writerDeny };
    }
    return provider && ['delegate_task', 'create_threads', 't3_thread_launch'].includes(tool)
      ? { note: 'model guard: this launch names no model, so the model rule cannot check it; the child runs on its default. Name an approved model, or verify the served model in the return.' }
      : null;
  }
  let found; try { found = refusals(models, !provider); } catch { found = null; }
  if (!found) return { note: `model guard: the model rule (siso-os control_plane.route) could not be read from ${TOOLS || 'any siso-os tools'}, so ${models.join(', ')} went unchecked.` };
  const denied = found.filter((why, i) => why && !(ALLOW_LEGACY && isLegacy(models[i])));
  if (denied.length) return { deny: `model guard: ${denied.join('; ')}. Name an approved model in full: claude-opus-5-6, claude-sonnet-5-6, claude-haiku-5-5, gemini-helium, gemini-4-neon, gpt-6.3-astra. Any Sol is denied. A new family goes in siso-os tools/control_plane/route.py.` };
  if (parsedStruct) {
    const scoutDeny = checkScoutTier(tool, input);
    if (scoutDeny) return { deny: scoutDeny };
    const writerDeny = checkWriterCap(tool, input);
    if (writerDeny) return { deny: writerDeny };
  }
  return null;
}

let result; try { result = main(); } catch { result = guarded ? { deny: FAIL_CLOSED } : null; }
if (agyMode) {
  process.stdout.write(JSON.stringify(result?.deny ? { decision: 'deny', reason: result.deny.slice(0, 600) } : {}));
} else {
  const out = result?.deny ? { permissionDecision: 'deny', permissionDecisionReason: result.deny.slice(0, 600) }
    : result?.note ? { additionalContext: result.note.slice(0, 600) } : null;
  if (out) process.stdout.write(JSON.stringify({ hookSpecificOutput: { hookEventName: 'PreToolUse', ...out } }));
}
process.exitCode = 0;
