import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createGateway } from '../siso-mcp-gateway.mjs';

const STUB = `
import { createInterface } from 'node:readline';
createInterface({ input: process.stdin }).on('line', (line) => {
  if (!line.trim()) return;
  const req = JSON.parse(line);
  if (req.id === undefined) return;
  if (req.method === 'initialize') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: req.id, result: { protocolVersion: '2025-06-18', capabilities: { tools: {} }, serverInfo: { name: 'stub', version: '1.0' } } }) + '\\n');
  } else if (req.method === 'tools/list') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: req.id, result: { tools: [{ name: 'work' }, { name: 'take_work' }, { name: 'next_work' }, { name: 'finish_work' }] } }) + '\\n');
  } else if (req.method === 'tools/call') {
    process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id: req.id, result: { content: [{ type: 'text', text: 'called:' + req.params.name }] } }) + '\\n');
  }
});
`;

async function rpc(port, route, body) {
  const res = await fetch(`http://127.0.0.1:${port}${route}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  });
  return res.json();
}

test('facade:false keeps a backend off /mcp/siso while preserving direct /mcp/<name> route, and blocks Task OS writes on siso_ask', async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'siso-gw-test-'));
  const stubPath = path.join(dir, 'stub.mjs');
  fs.writeFileSync(stubPath, STUB);
  const gw = createGateway({
    port: 0,
    stateDir: path.join(dir, 'state'),
    backends: {
      'public-one': { command: process.execPath, args: [stubPath] },
      'tasks-scoped': { command: process.execPath, args: [stubPath], facade: false },
    },
  });
  t.after(async () => {
    await gw.close();
    fs.rmSync(dir, { recursive: true, force: true });
  });
  const port = await gw.listen();

  // 1. facadeTools only lists public-one, not tasks-scoped.
  const askEnum = gw.facadeTools[0].inputSchema.properties.backend.enum;
  assert.ok(askEnum.includes('public-one'));
  assert.ok(!askEnum.includes('tasks-scoped'));

  // 2. siso_ask discovery omits tasks-scoped.
  const disc = await rpc(port, '/mcp/siso', { jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'siso_ask', arguments: {} } });
  const listed = JSON.parse(disc.result.content[0].text);
  assert.ok(listed['public-one']);
  assert.equal(listed['tasks-scoped'], undefined);

  // 3. siso_ask and siso_act both refuse tasks-scoped.
  const blockedAsk = await rpc(port, '/mcp/siso', { jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'siso_ask', arguments: { backend: 'tasks-scoped', tool: 'work' } } });
  assert.equal(blockedAsk.result.isError, true);
  assert.match(blockedAsk.result.content[0].text, /direct-only/);

  const blockedAct = await rpc(port, '/mcp/siso', { jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'siso_act', arguments: { backend: 'tasks-scoped', tool: 'take_work' } } });
  assert.equal(blockedAct.result.isError, true);
  assert.match(blockedAct.result.content[0].text, /direct-only/);

  // 4. Direct /mcp/tasks-scoped works normally.
  const direct = await rpc(port, '/mcp/tasks-scoped', { jsonrpc: '2.0', id: 4, method: 'tools/call', params: { name: 'work', arguments: {} } });
  assert.equal(direct.result.content[0].text, 'called:work');

  // 5. Task OS mutating tools (including V4 checkpoint_work & split_work) are refused on siso_ask and allowed on siso_act.
  for (const tool of ['add_work', 'take_work', 'next_work', 'heartbeat_work', 'release_work', 'checkpoint_work', 'split_work', 'finish_work', 'block_work', 'triage_work']) {
    const refused = await rpc(port, '/mcp/siso', { jsonrpc: '2.0', id: 10, method: 'tools/call', params: { name: 'siso_ask', arguments: { backend: 'public-one', tool } } });
    assert.equal(refused.result.isError, true, `${tool} must be refused on siso_ask`);
    assert.match(refused.result.content[0].text, /mutating; call siso_act/);
  }
  const okAct = await rpc(port, '/mcp/siso', { jsonrpc: '2.0', id: 11, method: 'tools/call', params: { name: 'siso_act', arguments: { backend: 'public-one', tool: 'take_work' } } });
  assert.equal(okAct.result.content[0].text, 'called:take_work');

  // 6. /health splits handshake & discovery noise from real toolCalls / toolWrites, and meter.jsonl records method + tool without args.
  await rpc(port, '/mcp/tasks-scoped', { jsonrpc: '2.0', id: 20, method: 'initialize', params: {} });
  await rpc(port, '/mcp/tasks-scoped', { jsonrpc: '2.0', id: 21, method: 'initialize', params: {} });
  await rpc(port, '/mcp/tasks-scoped', { jsonrpc: '2.0', id: 22, method: 'tools/list', params: {} });
  await rpc(port, '/mcp/tasks-scoped', { jsonrpc: '2.0', id: 23, method: 'tools/call', params: { name: 'take_work', arguments: { secretPrompt: 'never-logged' } } });
  const health = await (await fetch(`http://127.0.0.1:${port}/health`)).json();
  const st = health.backends['tasks-scoped'];
  assert.equal(st.handshakeRequests, 2);
  assert.equal(st.discoveryRequests, 1);
  assert.equal(st.cachedHits, 1);
  assert.equal(st.toolCalls, 2); // work + take_work
  assert.equal(st.toolWrites, 1); // take_work
  const meterLines = fs.readFileSync(path.join(dir, 'state', 'meter.jsonl'), 'utf8').trim().split('\n').map((l) => JSON.parse(l));
  const takeRow = meterLines.find((r) => r.backend === 'tasks-scoped' && r.tool === 'take_work');
  assert.ok(takeRow);
  assert.equal(takeRow.method, 'tools/call');
  assert.equal(JSON.stringify(takeRow).includes('never-logged'), false);
});
