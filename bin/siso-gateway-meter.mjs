#!/usr/bin/env node
// siso-gateway-meter: what failed at the MCP gateway, by backend, tool and error kind. Kinds and numbers only: no
// message, argument or reply text ever reaches the meter.
import { createReadStream } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { parseArgs } from 'node:util';

// Clients that speak MCP 2026-07-28 open with server/discover. A session-era server refuses it and the client carries
// on with initialize, so that refusal is the protocol working, not a failed call.
// https://modelcontextprotocol.io/specification/2026-07-28/basic/versioning
export const PROBE_KIND = 'probe_unsupported';
const PROBE_METHOD = 'server/discover';

const RPC_KINDS = new Map([
  [-32700, 'parse_error'],
  [-32600, 'invalid_request'],
  [-32601, 'method_not_found'],
  [-32602, 'invalid_params'],
  [-32603, 'internal_error'],
]);

// The kind of failure in one call, or null when it worked. `err` is what StdioBackend.send threw; `reply` is what came back.
export function errorKind({ method = null, reply = null, err = null } = {}) {
  if (err) {
    if (err.code === 'BACKEND_UNAVAILABLE') return 'backend_unavailable';
    const message = String(err.message ?? err);
    if (/request timeout \(/u.test(message)) return 'timeout';
    if (/ exited \(code=/u.test(message)) return 'backend_exit';
    if (/ spawn error: /u.test(message)) return 'spawn_error';
    if (/stdin not writable|EPIPE/u.test(message)) return 'backend_pipe';
    if (/reaped while idle|gateway shutting down/u.test(message)) return 'backend_stopped';
    return 'transport_error';
  }
  if (!reply) return 'empty_reply';
  if (reply.error !== undefined) {
    const code = reply.error?.code;
    if (method === PROBE_METHOD && code === -32601) return PROBE_KIND;
    return RPC_KINDS.get(code) ?? (Number.isInteger(code) ? `rpc_${code}` : 'rpc_error');
  }
  return reply.result?.isError === true ? 'tool_error' : null;
}

// A release unpacked at .../versions/<commit>/ names its own commit. git there would answer for whatever repository
// happens to enclose the folder.
export function releaseHead(entry) {
  return /\/versions\/([0-9a-f]{40})\//u.exec(entry)?.[1] ?? null;
}

// Rows written before the meter kept kinds are counted as `unrecorded`, except a refused probe, which its method gives away.
function rowKind(row) {
  if (row.ok) return null;
  if (row.errorKind) return row.errorKind;
  return row.method === PROBE_METHOD && row.outBytes > 0 ? PROBE_KIND : 'unrecorded';
}

const pct = (part, whole) => (whole ? Math.round((part / whole) * 10_000) / 100 : 0);

export function createSummary() {
  const total = { rows: 0, failedRows: 0, probes: 0, requests: 0, errors: 0, toolCalls: 0, toolErrors: 0, unnamed: 0 };
  const backends = {};
  return {
    add(row) {
      const kind = rowKind(row);
      const b = (backends[row.backend] ??= { requests: 0, errors: 0, probes: 0, kinds: {}, tools: {} });
      total.rows++;
      if (kind) total.failedRows++;
      if (kind === PROBE_KIND) {
        total.probes++;
        b.probes++;
        return;
      }
      total.requests++;
      b.requests++;
      if (!row.method) total.unnamed++;
      if (kind) {
        total.errors++;
        b.errors++;
        b.kinds[kind] = (b.kinds[kind] ?? 0) + 1;
      }
      if (row.method !== 'tools/call') return;
      const tool = (b.tools[row.tool ?? '(unnamed)'] ??= { calls: 0, errors: 0, kinds: {} });
      total.toolCalls++;
      tool.calls++;
      if (!kind) return;
      total.toolErrors++;
      tool.errors++;
      tool.kinds[kind] = (tool.kinds[kind] ?? 0) + 1;
    },
    done() {
      return {
        ...total,
        rawErrorPct: pct(total.failedRows, total.rows),
        errorPct: pct(total.errors, total.requests),
        toolErrorPct: pct(total.toolErrors, total.toolCalls),
        backends,
      };
    },
  };
}

export async function summarizeMeter(file, sinceMs = 0) {
  const summary = createSummary();
  for await (const line of createInterface({ input: createReadStream(file, 'utf8'), crlfDelay: Infinity })) {
    let row;
    try {
      row = JSON.parse(line);
    } catch {
      continue; // a line still being written
    }
    if (row?.ts >= sinceMs) summary.add(row);
  }
  return summary.done();
}

function render(s) {
  const kinds = (k) => Object.entries(k).sort((a, b) => b[1] - a[1]).map(([name, n]) => `${name} ${n}`).join(', ');
  const out = [
    `requests ${s.requests}, failed ${s.errors} (${s.errorPct}%) | tool calls ${s.toolCalls}, failed ${s.toolErrors} (${s.toolErrorPct}%)`,
    `left out: ${s.probes} refused ${PROBE_METHOD} probes (with them, ${s.rawErrorPct}% of ${s.rows} rows)`,
  ];
  if (s.unnamed) out.push(`${s.unnamed} requests are from before the meter kept the method: their probes still count as failures here`);
  for (const [name, b] of Object.entries(s.backends).sort((x, y) => y[1].requests - x[1].requests)) {
    out.push(`${name}: ${b.requests} requests, ${b.errors} failed${b.errors ? ` (${kinds(b.kinds)})` : ''}`);
    for (const [tool, t] of Object.entries(b.tools).sort((x, y) => y[1].calls - x[1].calls)) {
      out.push(`  ${tool}: ${t.calls} calls, ${t.errors} failed${t.errors ? ` (${kinds(t.kinds)})` : ''}`);
    }
  }
  return `${out.join('\n')}\n`;
}

if (import.meta.main) {
  const { values } = parseArgs({
    options: {
      hours: { type: 'string', default: '24' },
      since: { type: 'string' },
      'max-error-pct': { type: 'string' },
      file: { type: 'string' },
      json: { type: 'boolean' },
      help: { type: 'boolean' },
    },
  });
  if (values.help) {
    process.stdout.write('usage: siso-gateway-meter.mjs [--hours 24 | --since ISO] [--max-error-pct N] [--json] [--file meter.jsonl]\n--max-error-pct: exit 1 when more than N% of requests failed, or when there were none\n');
    process.exit(0);
  }
  const since = values.since ? Date.parse(values.since) : Date.now() - Number(values.hours) * 3_600_000;
  const max = values['max-error-pct'] === undefined ? null : Number(values['max-error-pct']);
  if (!Number.isFinite(since) || (max !== null && !Number.isFinite(max))) {
    process.stderr.write('siso-gateway-meter: --hours, --since or --max-error-pct is not a number or date\n');
    process.exit(2);
  }
  const stateDir = process.env.SISO_GATEWAY_STATE_DIR || join(homedir(), '.local', 'state', 'siso-gateway');
  const s = await summarizeMeter(values.file ?? join(stateDir, 'meter.jsonl'), since);
  process.stdout.write(values.json ? `${JSON.stringify(s, null, 2)}\n` : render(s));
  if (max !== null && (s.requests === 0 || s.errorPct > max)) process.exitCode = 1;
}
