import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, test } from 'node:test';
import {
  CANONICAL_BACKENDS,
  FACADE_SCHEMA_MAX_BYTES,
  FACADE_TOOLS,
  SPILL_MAX_SUMMARY_BYTES,
  SPILL_THRESHOLD_BYTES,
  StdioBackend,
  createGateway,
  defaultBackends,
  exitWhenMoved,
  mergeBackendConfigs,
} from '../siso-mcp-gateway.mjs';

function makeMockMcp(dir, name = 'mock-mcp.mjs') {
  const file = join(dir, name);
  writeFileSync(file, `
import { createInterface } from 'node:readline';
const rl = createInterface({ input: process.stdin });
rl.on('line', (line) => {
  const msg = JSON.parse(line);
  if (msg.id === undefined) return;
  if (msg.method === 'crash') process.exit(1);
  if (msg.method === 'tools/list') {
    const count = Number(msg.params?.count ?? 2);
    const tools = [
      { name: 'mock_find', description: 'Find symbols in repo', inputSchema: { type: 'object', properties: { q: { type: 'string' } } } },
      { name: 'lease_claim', description: 'Claim an edit lease', inputSchema: { type: 'object', properties: { path: { type: 'string' } } } },
    ];
    for (let i = 2; i < count; i++) {
      tools.push({ name: 'tool_' + i, description: 'Synthetic tool description '.repeat(4) + i, inputSchema: { type: 'object' } });
    }
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools } }) + '\\n');
    return;
  }
  const delay = Number(msg.params?.delayMs ?? 0);
  setTimeout(() => {
    const toolName = msg.params?.name;
    const toolArgs = msg.params?.arguments ?? {};
    if (msg.method === 'tools/call' && toolName === 'mock_big') {
      const repeat = Number(toolArgs.repeat ?? 120);
      const body = ('PAYLOAD_CANARY_98765 — café 日本語 line=' + 'X'.repeat(40) + '\\n').repeat(repeat);
      process.stdout.write(JSON.stringify({
        jsonrpc: '2.0',
        id: msg.id,
        result: { content: [{ type: 'text', text: body }] },
      }) + '\\n');
      return;
    }
    if (msg.method === 'tools/call' && toolName) {
      process.stdout.write(JSON.stringify({
        jsonrpc: '2.0',
        id: msg.id,
        result: {
          content: [{ type: 'text', text: JSON.stringify({ pid: process.pid, tool: toolName, args: toolArgs }) }],
        },
      }) + '\\n');
      return;
    }
    process.stdout.write(JSON.stringify({
      jsonrpc: '2.0',
      id: msg.id,
      result: { pid: process.pid, echo: msg.params?.tag ?? null, method: msg.method },
    }) + '\\n');
  }, delay);
});
`);
  return file;
}

function postRaw(port, path, body, headers = {}) {
  return new Promise((resolve, reject) => {
    const req = request({ hostname: '127.0.0.1', port, path, method: 'POST', headers: { 'content-type': 'application/json', ...headers } }, (res) => {
      const chunks = [];
      res.on('data', (c) => chunks.push(c));
      res.on('end', () => resolve({ status: res.statusCode, text: Buffer.concat(chunks).toString('utf8') }));
    });
    req.on('error', reject);
    req.end(body);
  });
}

describe('siso-mcp-gateway Streamable HTTP multiplexer', () => {
  test('multiplexes 12 concurrent sessions with identical client IDs onto 1 backend PID with zero cross-talk', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const mock = makeMockMcp(dir);
    const gw = createGateway({
      backends: { alpha: { command: process.execPath, args: [mock] } },
      port: 0,
      stateDir: join(dir, 'state'),
    });
    const port = await gw.listen();
    t.after(() => gw.close());

    // All 12 concurrent clients intentionally reuse id: 1 with reversed delays so replies arrive out of order.
    const calls = Array.from({ length: 12 }, (_, idx) =>
      postRaw(port, '/mcp/alpha', JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        method: 'tools/call',
        params: { tag: `session-${idx}`, delayMs: (12 - idx) * 4 },
      }))
    );
    const responses = await Promise.all(calls);
    const pids = new Set();
    for (const [idx, res] of responses.entries()) {
      assert.equal(res.status, 200);
      const doc = JSON.parse(res.text);
      assert.equal(doc.id, 1);
      assert.equal(doc.result.echo, `session-${idx}`);
      pids.add(doc.result.pid);
    }
    assert.equal(pids.size, 1, 'all 12 sessions must share exactly 1 backend process');

    const health = await (await fetch(`http://127.0.0.1:${port}/health`)).json();
    assert.equal(health.ok, true);
    assert.equal(health.backends.alpha.requests, 12);
    assert.equal(health.backends.alpha.inflight, 0);
  });

  test('blocks non-loopback bind and DNS-rebinding Host headers, handles notifications, and recovers from backend crash', async (t) => {
    assert.throws(() => createGateway({ backends: {}, host: '0.0.0.0', port: 0 }), /non-loopback/);

    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const mock = makeMockMcp(dir);
    const gw = createGateway({
      backends: { beta: { command: process.execPath, args: [mock] } },
      port: 0,
      stateDir: join(dir, 'state'),
    });
    const port = await gw.listen();
    t.after(() => gw.close());

    const rebind = await postRaw(port, '/mcp/beta', '{}', { Host: 'evil.example:18440' });
    assert.equal(rebind.status, 403);

    const notif = await postRaw(port, '/mcp/beta', JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }));
    assert.equal(notif.status, 202);

    const before = JSON.parse((await postRaw(port, '/mcp/beta', JSON.stringify({ jsonrpc: '2.0', id: 'a', method: 'ping', params: { tag: 'before' } }))).text);
    const crashed = await postRaw(port, '/mcp/beta', JSON.stringify({ jsonrpc: '2.0', id: 'b', method: 'crash' }));
    assert.equal(crashed.status, 502);

    const after = JSON.parse((await postRaw(port, '/mcp/beta', JSON.stringify({ jsonrpc: '2.0', id: 'c', method: 'ping', params: { tag: 'after' } }))).text);
    assert.equal(after.id, 'c');
    assert.equal(after.result.echo, 'after');
    assert.notEqual(after.result.pid, before.result.pid, 'crashed backend must auto-restart with a fresh PID');
  });

  test('defaultBackends registers all 8 lazy backends and degrades gracefully when a backend binary is absent', async (t) => {
    const fakeHome = mkdtempSync(join(tmpdir(), 'siso-mcp-home-'));
    t.after(() => rmSync(fakeHome, { recursive: true, force: true }));

    // Create only 2 of the 6 binaries/scripts so we exercise both present and absent resolution.
    mkdirSync(join(fakeHome, '.local', 'bin'), { recursive: true });
    writeFileSync(join(fakeHome, '.local', 'bin', 'siso-codegraph-mcp'), '#!/bin/sh\nexit 0\n', { mode: 0o755 });
    writeFileSync(join(fakeHome, '.local', 'bin', 'siso-ui-bank-mcp'), '#!/bin/sh\nexit 0\n', { mode: 0o755 }); // a wrapper is ignored
    mkdirSync(join(fakeHome, 'Projects', 'siso-ui-bank', 'bin'), { recursive: true });
    writeFileSync(join(fakeHome, 'Projects', 'siso-ui-bank', 'bin', 'siso-ui-bank-mcp.ts'), '// stub\n');

    const backends = defaultBackends(fakeHome);
    assert.deepEqual(Object.keys(backends), [...CANONICAL_BACKENDS]);
    assert.equal(backends.codegraph.command, join(fakeHome, '.local', 'bin', 'siso-codegraph-mcp'));
    assert.equal(backends['ui-hub'].command, join(fakeHome, 'SISO_Workspace', '_data', 'worktrees', 'siso', 'live', 'packages', 'ui', 'bin', 'uihub-mcp'));
    assert.equal(backends['ui-bank'].command, process.execPath);
    assert.ok(backends['ui-bank'].args.includes(join(fakeHome, 'Projects', 'siso-ui-bank', 'bin', 'siso-ui-bank-mcp.ts')));

    const gw = createGateway({ backends, port: 0, stateDir: join(fakeHome, 'state') });
    const port = await gw.listen();
    t.after(() => gw.close());

    const health = await (await fetch(`http://127.0.0.1:${port}/health`)).json();
    assert.equal(health.ok, true);
    assert.equal(health.backends.codegraph.available, true);
    assert.equal(health.backends['ui-bank'].available, true);
    assert.equal(health.backends.library.available, false);
    const advertised = gw.facadeTools[0].inputSchema.properties.backend.enum;
    assert(!advertised.includes('library'));
    assert(!advertised.includes('social'));
    assert(advertised.includes('ui-bank'));
    assert.equal(health.backends.spells.available, false);
    assert.equal(health.backends.library.running, false, 'backends must stay lazy and never spawn on startup');

    // Direct call to absent backend returns clean 503 JSON-RPC error instead of crashing.
    const absentDirect = await postRaw(port, '/mcp/library', JSON.stringify({ jsonrpc: '2.0', id: 7, method: 'tools/list' }));
    assert.equal(absentDirect.status, 503);
    assert.match(JSON.parse(absentDirect.text).error.message, /unavailable/i);

    // Facade call to absent backend returns clean MCP isError tool result.
    const absentFacade = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 8,
      method: 'tools/call',
      params: { name: 'siso_ask', arguments: { backend: 'library', tool: 'wg_query' } },
    }));
    assert.equal(absentFacade.status, 200);
    const absentDoc = JSON.parse(absentFacade.text);
    assert.equal(absentDoc.result.isError, true);
    assert.match(absentDoc.result.content[0].text, /unavailable/i);
  });

  test('/mcp/siso exposes 2-tool facade (siso_ask + siso_act) strictly <= 1,000 bytes (<= 250 tokens) and routes cleanly', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-facade-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const mock = makeMockMcp(dir);

    // Register all 6 canonical backend names backed by the mock server to test real canonical schema byte budget.
    const backends = Object.fromEntries(
      CANONICAL_BACKENDS.map((name) => [name, { command: process.execPath, args: [mock] }])
    );
    const gw = createGateway({ backends, port: 0, stateDir: join(dir, 'state') });
    const port = await gw.listen();
    t.after(() => gw.close());

    // 1) Lifecycle: initialize + notifications/initialized + ping
    const initRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 1,
      method: 'initialize',
      params: { protocolVersion: '2024-11-05' },
    }));
    assert.equal(initRes.status, 200);
    assert.equal(JSON.parse(initRes.text).result.serverInfo.name, 'siso-mcp-gateway');

    const notifRes = await postRaw(port, '/mcp/siso', JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' }));
    assert.equal(notifRes.status, 202);

    // 2) tools/list budget: <= 1,000 bytes (<= 250 tokens) across both result and full JSON-RPC envelope
    const listRes = await postRaw(port, '/mcp/siso', JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list' }));
    assert.equal(listRes.status, 200);
    const fullBytes = Buffer.byteLength(listRes.text, 'utf8');
    const listDoc = JSON.parse(listRes.text);
    const schemaBytes = Buffer.byteLength(JSON.stringify(listDoc.result), 'utf8');
    assert.deepEqual(listDoc.result.tools.map((x) => x.name), ['siso_ask', 'siso_act']);
    assert.ok(schemaBytes <= FACADE_SCHEMA_MAX_BYTES, `facade result schema ${schemaBytes}B exceeds ${FACADE_SCHEMA_MAX_BYTES}B`);
    assert.ok(fullBytes <= FACADE_SCHEMA_MAX_BYTES, `facade full JSON-RPC tools/list ${fullBytes}B exceeds ${FACADE_SCHEMA_MAX_BYTES}B`);
    assert.ok(Math.ceil(fullBytes / 4) <= 250, `facade tokens ${Math.ceil(fullBytes / 4)} exceeds 250`);
    assert.ok(Buffer.byteLength(JSON.stringify(FACADE_TOOLS), 'utf8') <= FACADE_SCHEMA_MAX_BYTES);

    // 3) siso_ask with no backend lists all 6 backends without spawning any child process
    const backendsListRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 3,
      method: 'tools/call',
      params: { name: 'siso_ask', arguments: {} },
    }));
    assert.equal(backendsListRes.status, 200);
    const listed = JSON.parse(JSON.parse(backendsListRes.text).result.content[0].text);
    assert.deepEqual(Object.keys(listed), [...CANONICAL_BACKENDS]);
    assert.equal(listed.codegraph.running, false);

    // 4) siso_ask discovery (omit tool) calls tools/list on the target backend
    const discoverRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 4,
      method: 'tools/call',
      params: { name: 'siso_ask', arguments: { backend: 'codegraph' } },
    }));
    assert.equal(discoverRes.status, 200);
    const discBody = JSON.parse(JSON.parse(discoverRes.text).result.content[0].text);
    assert.equal(discBody.backend, 'codegraph');
    assert.deepEqual(discBody.tools.map((x) => x.name), ['mock_find', 'lease_claim']);

    // 5) siso_ask forwards read-only tool call
    const askRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 5,
      method: 'tools/call',
      params: { name: 'siso_ask', arguments: { backend: 'library', tool: 'mock_find', args: { q: 'atlas' } } },
    }));
    assert.equal(askRes.status, 200);
    const askPayload = JSON.parse(JSON.parse(askRes.text).result.content[0].text);
    assert.equal(askPayload.tool, 'mock_find');
    assert.deepEqual(askPayload.args, { q: 'atlas' });

    // 6) siso_ask blocks mutating tools and directs caller to siso_act
    const blockedRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 6,
      method: 'tools/call',
      params: { name: 'siso_ask', arguments: { backend: 'control', tool: 'lease_claim', args: { path: 'a.ts' } } },
    }));
    assert.equal(blockedRes.status, 200);
    const blockedDoc = JSON.parse(blockedRes.text);
    assert.equal(blockedDoc.result.isError, true);
    assert.match(blockedDoc.result.content[0].text, /siso_act/);

    // 7) siso_act executes mutating/action tools cleanly
    const actRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 7,
      method: 'tools/call',
      params: { name: 'siso_act', arguments: { backend: 'control', tool: 'lease_claim', args: { path: 'a.ts' } } },
    }));
    assert.equal(actRes.status, 200);
    const actPayload = JSON.parse(JSON.parse(actRes.text).result.content[0].text);
    assert.equal(actPayload.tool, 'lease_claim');
    assert.deepEqual(actPayload.args, { path: 'a.ts' });
  });

  test('auto-spills replies > 2,000 B to CAS handle with <= 1,600 B summary, logs IDEA-034 numbers-only meter, and keeps /mcp/<backend> tools/list intact', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-spill-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const stateDir = join(dir, 'state');
    const mock = makeMockMcp(dir);
    const gw = createGateway({
      backends: { codegraph: { command: process.execPath, args: [mock] } },
      port: 0,
      stateDir,
    });
    const port = await gw.listen();
    t.after(() => gw.close());

    // 1) Large facade reply (> 2,000 B) spills to <stateDir>/spills/<sha256>.json and returns <= 1,600 B summary + handle.
    const promptCanary = 'SECRET_PROMPT_CANARY_XYZ_12345';
    const spillRes = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 10,
      method: 'tools/call',
      params: {
        name: 'siso_ask',
        arguments: { backend: 'codegraph', tool: 'mock_big', args: { repeat: 80, secretPrompt: promptCanary } },
      },
    }));
    assert.equal(spillRes.status, 200);
    const returnedBytes = Buffer.byteLength(spillRes.text, 'utf8');
    assert.ok(returnedBytes <= SPILL_MAX_SUMMARY_BYTES, `spilled reply ${returnedBytes}B exceeds ${SPILL_MAX_SUMMARY_BYTES}B`);
    const spillDoc = JSON.parse(spillRes.text);
    const spillMeta = spillDoc.result.spill;
    assert.ok(spillMeta, 'expected spill metadata on spilled reply');
    assert.ok(spillMeta.bytes > SPILL_THRESHOLD_BYTES);
    assert.ok(spillMeta.path.startsWith(join(stateDir, 'spills')));
    assert.ok(spillMeta.path.endsWith(`${spillMeta.sha256}.json`));
    assert.ok(existsSync(spillMeta.path), 'spill CAS file must exist on disk');
    assert.ok(spillDoc.result.content[0].text.includes(spillMeta.path), 'summary text must include exact spill handle path');

    // Verify CAS hash matches full spilled file content and preserves full output.
    const spillRaw = readFileSync(spillMeta.path, 'utf8');
    const actualSha = createHash('sha256').update(Buffer.from(spillRaw, 'utf8')).digest('hex');
    assert.equal(actualSha, spillMeta.sha256);
    const spillParsed = JSON.parse(spillRaw);
    assert.ok(spillParsed.content[0].text.includes('PAYLOAD_CANARY_98765'));
    assert.ok(Buffer.byteLength(spillRaw, 'utf8') > 4_000);

    // 2) Identical second call deduplicates to the exact same CAS spill handle.
    const spillRes2 = await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0',
      id: 11,
      method: 'tools/call',
      params: {
        name: 'siso_ask',
        arguments: { backend: 'codegraph', tool: 'mock_big', args: { repeat: 80 } },
      },
    }));
    assert.equal(JSON.parse(spillRes2.text).result.spill.path, spillMeta.path);

    // 3) Direct /mcp/<backend> backward compatibility:
    //    - Large tools/list (> 2,000 B) is NOT spilled (preserves Claude deferred ToolSearch).
    const directList = await postRaw(port, '/mcp/codegraph', JSON.stringify({
      jsonrpc: '2.0',
      id: 12,
      method: 'tools/list',
      params: { count: 35 },
    }));
    assert.equal(directList.status, 200);
    assert.ok(Buffer.byteLength(directList.text, 'utf8') > SPILL_THRESHOLD_BYTES);
    const directListDoc = JSON.parse(directList.text);
    assert.equal(directListDoc.result.tools.length, 35, '/mcp/<backend> tools/list must never be spilled');

    //    - Large tools/call (> 2,000 B) on /mcp/<backend> IS spilled cleanly.
    const directBig = await postRaw(port, '/mcp/codegraph', JSON.stringify({
      jsonrpc: '2.0',
      id: 13,
      method: 'tools/call',
      params: { name: 'mock_big', arguments: { repeat: 80 } },
    }));
    assert.equal(directBig.status, 200);
    assert.ok(Buffer.byteLength(directBig.text, 'utf8') <= SPILL_MAX_SUMMARY_BYTES);
    assert.equal(JSON.parse(directBig.text).result.spill.path, spillMeta.path);

    // 4) IDEA-034 meter.jsonl: numbers-only stats, zero prompt/payload/path text leakage.
    const meterPath = join(stateDir, 'meter.jsonl');
    assert.ok(existsSync(meterPath), 'meter.jsonl must be written');
    const meterText = readFileSync(meterPath, 'utf8');
    assert.ok(!meterText.includes(promptCanary), 'meter.jsonl must never log prompt/argument text');
    assert.ok(!meterText.includes('PAYLOAD_CANARY_98765'), 'meter.jsonl must never log payload text');
    assert.ok(!meterText.includes(spillMeta.path), 'meter.jsonl must never log spill paths');
    const rows = meterText.trim().split('\n').map((l) => JSON.parse(l));
    assert.equal(rows.length, 4);
    for (const row of rows) {
      assert.equal(typeof row.ts, 'number');
      assert.equal(typeof row.inBytes, 'number');
      assert.equal(typeof row.outBytes, 'number');
      assert.equal(typeof row.returnedBytes, 'number');
      assert.equal(typeof row.savedBytes, 'number');
      assert.equal(typeof row.durationMs, 'number');
      assert.equal(typeof row.spilled, 'boolean');
      assert.equal(typeof row.ok, 'boolean');
      assert.ok(row.route === 'siso' || row.route === 'backend');
      assert.equal(row.backend, 'codegraph');
    }
    assert.equal(rows[0].spilled, true);
    assert.ok(rows[0].savedBytes > 2_000);
    assert.equal(rows[2].spilled, false);
    assert.equal(rows[3].spilled, true);
  });

  test('caches initialize across sessions, merges backend configs with env, and reaps idle children', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-idle-'));
    const script = join(dir, 'init-count-mcp.mjs');
    writeFileSync(script, `
import { createInterface } from 'node:readline';
let initCount = 0;
const rl = createInterface({ input: process.stdin });
rl.on('line', (line) => {
  const msg = JSON.parse(line);
  if (msg.id === undefined) return;
  if (msg.method === 'initialize') {
    initCount++;
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', initCount, pid: process.pid } }) + '\\n');
    return;
  }
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { pid: process.pid, envVal: process.env.TEST_MERGED_ENV ?? null } }) + '\\n');
});
`);

    const merged = mergeBackendConfigs(
      { demo: { command: process.execPath, args: [script], env: { TEST_MERGED_ENV: 'from-default' }, timeoutMs: 5_000 } },
      { demo: { env: { EXTRA: '1' } } },
    );
    assert.equal(merged.demo.env.TEST_MERGED_ENV, 'from-default');
    assert.equal(merged.demo.env.EXTRA, '1');
    assert.equal(merged.demo.timeoutMs, 5_000);

    const gw = createGateway({
      backends: merged,
      port: 0,
      idleTimeoutMs: 180,
      stateDir: join(dir, 'state'),
    });
    const port = await gw.listen();
    t.after(async () => {
      await gw.close();
      rmSync(dir, { recursive: true, force: true });
    });

    const i1 = JSON.parse((await postRaw(port, '/mcp/demo', JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} }))).text);
    const i2 = JSON.parse((await postRaw(port, '/mcp/demo', JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'initialize', params: {} }))).text);
    assert.equal(i1.result.initCount, 1);
    assert.equal(i2.result.initCount, 1, 'second initialize must be served from cache');
    assert.equal(i2.id, 2);

    const p1 = JSON.parse((await postRaw(port, '/mcp/demo', JSON.stringify({ jsonrpc: '2.0', id: 3, method: 'ping' }))).text);
    assert.equal(p1.result.envVal, 'from-default');

    // Wait for idle reaper to terminate child without counting as crash restart.
    const health = () => new Promise((resolve, reject) => {
      const req = request({ hostname: '127.0.0.1', port, path: '/health', method: 'GET' }, (res) => {
        const chunks = [];
        res.on('data', (c) => chunks.push(c));
        res.on('end', () => resolve(JSON.parse(Buffer.concat(chunks).toString('utf8'))));
      });
      req.on('error', reject);
      req.end();
    });
    let h = await health();
    for (const end = Date.now() + 30_000; h.backends.demo.running && Date.now() < end; h = await health()) {
      await new Promise((r) => setTimeout(r, 50));
    }
    assert.equal(h.backends.demo.running, false, 'idle child should be reaped');
    assert.equal(h.backends.demo.idleReaps, 1);
    assert.equal(h.backends.demo.restarts, 0, 'idle reap must not count as crash restart');
  });

  test('a backend that dies under a write fails that request, never the gateway', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-epipe-'));
    const script = join(dir, 'dies.mjs');
    writeFileSync(script, 'process.stdin.destroy(); setTimeout(() => process.exit(3), 100);\n');
    const b = new StdioBackend('dies', { command: process.execPath, args: [script], timeoutMs: 5_000 }, 0);
    t.after(() => { b.close(); rmSync(dir, { recursive: true, force: true }); });
    b.ensureStarted();
    await new Promise((resolve) => setTimeout(resolve, 50));
    const big = { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { pad: 'x'.repeat(1 << 20) } };
    await assert.rejects(b.send(big));
  });

  test('a synchronous stdin write throw (EPIPE/ERR_STREAM_DESTROYED) rejects cleanly and leaves no pending entry', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-sync-epipe-'));
    const script = join(dir, 'idle.mjs');
    writeFileSync(script, 'setTimeout(() => {}, 5000);\n');
    const b = new StdioBackend('sync-epipe', { command: process.execPath, args: [script], timeoutMs: 5_000 }, 0);
    t.after(() => { b.close(); rmSync(dir, { recursive: true, force: true }); });
    b.ensureStarted();
    const epipe = Object.assign(new Error('write EPIPE'), { code: 'EPIPE' });
    b.child.stdin.write = () => { throw epipe; };
    await assert.rejects(() => b.send({ jsonrpc: '2.0', id: 1, method: 'ping' }), /write EPIPE/);
    assert.equal(b.pending.size, 0, 'pending map must be cleared on sync write throw');
    assert.equal(await b.send({ jsonrpc: '2.0', method: 'notifications/initialized' }), null);
    assert.equal(b.lastError, 'write EPIPE');
  });

  test('recycles a backend whose checkout moved to a new HEAD, never failing an in-flight request', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-head-'));
    const git = (...a) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { encoding: 'utf8' }).trim();
    const script = join(dir, 'pid-mcp.mjs');
    writeFileSync(script, `
import { createInterface } from 'node:readline';
createInterface({ input: process.stdin }).on('line', (line) => {
  const msg = JSON.parse(line);
  setTimeout(() => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { pid: process.pid } }) + '\\n'),
    Number(msg.params?.delayMs ?? 0));
});
`);
    git('init', '-q');
    git('add', '.');
    git('commit', '-q', '-m', 'one');
    const b = new StdioBackend('demo', { command: process.execPath, args: [script], timeoutMs: 5_000 }, 3_600_000);
    t.after(() => { b.close(); rmSync(dir, { recursive: true, force: true }); });
    const call = (id, params) => b.send({ jsonrpc: '2.0', id, method: 'tools/call', params });
    const before = (await b.send({ jsonrpc: '2.0', id: 1, method: 'initialize' })).result.pid;
    const t0 = Date.now();
    assert.equal(b.reapIfIdle(t0), false, 'same HEAD: keep it');
    writeFileSync(join(dir, 'next.txt'), 'x');
    git('add', '.');
    git('commit', '-q', '-m', 'two');
    assert.equal(b.reapIfIdle(t0 + 30_000), false, 'HEAD is read at most once a minute');
    const inflight = call(2, { delayMs: 300 });
    assert.equal(b.reapIfIdle(t0 + 61_000), false, 'a request is in flight');
    assert.equal((await inflight).result.pid, before, 'the in-flight request completes on the old child');
    const old = b.child;
    assert.equal(b.reapIfIdle(t0 + 61_000), true, 'nothing in flight and HEAD moved: recycle');
    await new Promise((resolve) => old.once('exit', resolve));
    const after = (await b.send({ jsonrpc: '2.0', id: 3, method: 'initialize' })).result.pid;
    assert.notEqual(after, before, 'initialize reaches the new child, not a cached answer');
    assert.equal(b.spawnHead, git('rev-parse', 'HEAD'));
    assert.deepEqual([b.idleReaps, b.restarts], [1, 0]);
  });

  test('a failed HEAD read at spawn only delays the baseline: the next sweep fills it and a later move still recycles', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-lazy-'));
    const git = (...a) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { encoding: 'utf8' }).trim();
    const script = join(dir, 'echo-mcp.mjs');
    writeFileSync(script, `import { createInterface } from 'node:readline';
createInterface({ input: process.stdin }).on('line', (l) => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: JSON.parse(l).id, result: {} }) + '\\n'));
`);
    git('init', '-q'); git('add', '.'); git('commit', '-q', '-m', 'one');
    const b = new StdioBackend('demo', { command: process.execPath, args: [script], timeoutMs: 5_000 }, 3_600_000);
    t.after(() => { b.close(); rmSync(dir, { recursive: true, force: true }); });
    await b.send({ jsonrpc: '2.0', id: 1, method: 'initialize' });
    b.spawnHead = null;  // git timed out at spawn
    const t0 = Date.now();
    assert.equal(b.reapIfIdle(t0 + 61_000), false, 'the sweep only records the baseline');
    assert.equal(b.status().head, git('rev-parse', 'HEAD').slice(0, 12));
    writeFileSync(join(dir, 'next.txt'), 'x'); git('add', '.'); git('commit', '-q', '-m', 'two');
    assert.equal(b.reapIfIdle(t0 + 122_000), true, 'the move is seen and the child recycled');
  });

  test('the gateway exits 75 for a respawn once its own checkout moved and nothing is in flight', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-self-'));
    const git = (...a) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@t', ...a], { encoding: 'utf8' }).trim();
    writeFileSync(join(dir, 'gw.mjs'), '');
    const busy = { pending: new Map() };
    const codes = [];
    // Not a checkout yet when the gateway starts: the first read fails, and the baseline comes from a later one.
    const timer = exitWhenMoved({ pool: new Map([['demo', busy]]) }, join(dir, 'gw.mjs'), (code) => codes.push(code), 20);
    t.after(() => { clearInterval(timer); rmSync(dir, { recursive: true, force: true }); });
    const tick = () => new Promise((resolve) => setTimeout(resolve, 120));
    git('init', '-q'); git('add', '.'); git('commit', '-q', '-m', 'one');
    await tick();
    assert.deepEqual(codes, [], 'same HEAD: keep serving');
    busy.pending.set(1, {});
    writeFileSync(join(dir, 'next.txt'), 'x'); git('add', '.'); git('commit', '-q', '-m', 'two');
    await tick();
    assert.deepEqual(codes, [], 'a request is in flight');
    busy.pending.clear();
    await tick();
    assert.equal(codes[0], 75);
  });

  test('facade /mcp/siso stays <= 1000B and supports wildcard discovery, describe:true schema, and calls:[...] batching', async (t) => {
    const schemaBytes = Buffer.byteLength(JSON.stringify({ jsonrpc: '2.0', id: 1, result: { tools: FACADE_TOOLS } }), 'utf8');
    assert.ok(schemaBytes <= FACADE_SCHEMA_MAX_BYTES, `facade schema ${schemaBytes}B > ${FACADE_SCHEMA_MAX_BYTES}B`);

    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-batch-'));
    const script = makeMockMcp(dir);
    const gw = createGateway({
      backends: { codegraph: { command: process.execPath, args: [script] } },
      port: 0,
      stateDir: join(dir, 'state'),
    });
    const port = await gw.listen();
    t.after(async () => {
      await gw.close();
      rmSync(dir, { recursive: true, force: true });
    });

    // 1) Wildcard discovery without required backend
    const disc = JSON.parse((await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0', id: 10, method: 'tools/call', params: { name: 'siso_ask', arguments: {} },
    }))).text);
    const discData = JSON.parse(disc.result.content[0].text);
    assert.equal(discData.codegraph.available, true);

    // 2) Single-tool full schema describe:true
    const desc = JSON.parse((await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0', id: 11, method: 'tools/call', params: { name: 'siso_ask', arguments: { backend: 'codegraph', tool: 'mock_find', describe: true } },
    }))).text);
    const descData = JSON.parse(desc.result.content[0].text);
    assert.equal(descData.tool.name, 'mock_find');
    assert.ok(descData.tool.inputSchema.properties.q);

    // 3) Multi-call batch fanout in 1 turn
    const batch = JSON.parse((await postRaw(port, '/mcp/siso', JSON.stringify({
      jsonrpc: '2.0', id: 12, method: 'tools/call', params: {
        name: 'siso_ask',
        arguments: {
          calls: [
            { backend: 'codegraph', tool: 'mock_find', args: { q: 'alpha' } },
            { backend: 'codegraph', tool: 'mock_find', args: { q: 'beta' } },
          ],
        },
      },
    }))).text);
    const batchData = JSON.parse(batch.result.content[0].text);
    assert.equal(batchData.batch.length, 2);
  });

  test('caches unparameterized tools/list per child lifecycle and short-circuits undeclared resources/prompts', async (t) => {
    const dir = mkdtempSync(join(tmpdir(), 'siso-mcp-gw-cache-'));
    const script = join(dir, 'counting-mcp.mjs');
    writeFileSync(script, `
import { createInterface } from 'node:readline';
let listCalls = 0;
let badMethodCalls = 0;
createInterface({ input: process.stdin }).on('line', (line) => {
  const msg = JSON.parse(line);
  if (msg.method === 'initialize') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { protocolVersion: '2024-11-05', capabilities: { tools: {} }, serverInfo: { name: 'counting', version: '1.0' } } }) + '\\n');
    return;
  }
  if (msg.method === 'tools/list') {
    listCalls += 1;
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, result: { tools: [{ name: 't1', callNo: listCalls, cursor: msg.params?.cursor ?? null }] } }) + '\\n');
    return;
  }
  badMethodCalls += 1;
  process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: msg.id, error: { code: -32601, message: 'Method not found: ' + msg.method, badMethodCalls } }) + '\\n');
});
`);
    const b = new StdioBackend('counting', { command: process.execPath, args: [script], timeoutMs: 5_000 }, 0);
    t.after(() => { b.close(); rmSync(dir, { recursive: true, force: true }); });

    await b.send({ jsonrpc: '2.0', id: 1, method: 'initialize', params: {} });

    // Unparameterized tools/list cached across repeated calls
    const l1 = await b.send({ jsonrpc: '2.0', id: 2, method: 'tools/list' });
    const l2 = await b.send({ jsonrpc: '2.0', id: 3, method: 'tools/list', params: {} });
    assert.equal(l1.result.tools[0].callNo, 1);
    assert.equal(l2.result.tools[0].callNo, 1, 'second unparameterized tools/list must hit cache');

    // Parameterized tools/list bypasses cache
    const l3 = await b.send({ jsonrpc: '2.0', id: 4, method: 'tools/list', params: { cursor: 'page2' } });
    assert.equal(l3.result.tools[0].callNo, 2, 'parameterized tools/list must bypass cache');
    assert.equal(l3.result.tools[0].cursor, 'page2');

    // Undeclared capabilities short-circuit cleanly without hitting the backend
    const resList = await b.send({ jsonrpc: '2.0', id: 5, method: 'resources/list' });
    const tplList = await b.send({ jsonrpc: '2.0', id: 6, method: 'resources/templates/list' });
    const prmList = await b.send({ jsonrpc: '2.0', id: 7, method: 'prompts/list' });
    assert.deepEqual(resList.result, { resources: [] });
    assert.deepEqual(tplList.result, { resourceTemplates: [] });
    assert.deepEqual(prmList.result, { prompts: [] });
  });
});
