import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, renameSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';
import { PROBE_KIND, createSummary, errorKind, releaseHead, summarizeMeter } from '../siso-gateway-meter.mjs';
import { StdioBackend, createGateway } from '../siso-mcp-gateway.mjs';

const CLI = fileURLToPath(new URL('../siso-gateway-meter.mjs', import.meta.url));

const BACKEND = `
import { createInterface } from 'node:readline';
createInterface({ input: process.stdin }).on('line', (line) => {
  const { id, method, params } = JSON.parse(line);
  if (id === undefined) return;
  const say = (rest) => process.stdout.write(JSON.stringify({ jsonrpc: '2.0', id, ...rest }) + '\\n');
  if (method === 'server/discover') return say({ error: { code: -32601, message: 'Method not found: server/discover' } });
  if (method === 'initialize') return say({ result: { capabilities: { tools: {} } } });
  if (method === 'tools/list') return say({ result: { tools: [{ name: 'good' }] } });
  if (params.name === 'bad') return say({ result: { isError: true, content: [{ type: 'text', text: 'SECRET-IN-REPLY' }] } });
  if (params.name === 'picky') return say({ error: { code: -32602, message: 'SECRET-IN-ERROR' } });
  if (params.name === 'dies') return process.exit(3);
  if (params.name === 'hangs') return;
  say({ result: { content: [{ type: 'text', text: 'fine' }], pid: process.pid } });
});
`;

function scratch(t) {
  const dir = realpathSync(mkdtempSync(join(tmpdir(), 'siso-gw-meter-')));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test('errorKind names each failure without its message, and a refused probe only when the method is server/discover', () => {
  const thrown = (message, code) => errorKind({ err: Object.assign(new Error(message), code ? { code } : {}) });
  assert.equal(thrown('backend x unavailable: missing /y', 'BACKEND_UNAVAILABLE'), 'backend_unavailable');
  assert.equal(thrown('backend x request timeout (60000ms)'), 'timeout');
  assert.equal(thrown('backend x exited (code=1, signal=null)'), 'backend_exit');
  assert.equal(thrown('backend x spawn error: ENOENT'), 'spawn_error');
  assert.equal(thrown('write EPIPE'), 'backend_pipe');
  assert.equal(thrown('backend x reaped while idle'), 'backend_stopped');
  assert.equal(thrown('something else'), 'transport_error');
  assert.equal(errorKind({ reply: null }), 'empty_reply');
  assert.equal(errorKind({ reply: { result: { isError: true } } }), 'tool_error');
  assert.equal(errorKind({ reply: { result: {} } }), null);
  const missing = { error: { code: -32601 } };
  assert.equal(errorKind({ method: 'server/discover', reply: missing }), PROBE_KIND);
  assert.equal(errorKind({ method: 'tools/call', reply: missing }), 'method_not_found');
  assert.equal(errorKind({ method: 'server/discover', reply: { error: { code: -32603 } } }), 'internal_error');
  assert.equal(errorKind({ method: 'server/discover', err: new Error('backend x request timeout (1ms)') }), 'timeout');
  assert.equal(errorKind({ reply: { error: { code: -32022 } } }), 'rpc_-32022');
  assert.equal(errorKind({ reply: { error: {} } }), 'rpc_error');
});

test('the summary leaves probes out of the error rate, keeps them in the raw one, and never guesses an old row', () => {
  const s = createSummary();
  const row = (extra) => s.add({ backend: 'library', ok: true, outBytes: 90, ...extra });
  row({ method: 'server/discover', ok: false, errorKind: PROBE_KIND });
  row({ method: 'server/discover', ok: false }); // written before kinds: the method and a reply give it away
  row({ method: 'server/discover', ok: false, outBytes: 0 }); // no reply at all is a real failure
  row({ ok: false }); // written before methods
  row({ method: 'initialize' });
  row({ method: 'tools/call', tool: 'wg_query' });
  row({ method: 'tools/call', tool: 'wg_query', ok: false, errorKind: 'timeout' });
  const out = s.done();
  assert.deepEqual([out.rows, out.failedRows, out.probes, out.requests, out.errors, out.unnamed], [7, 5, 2, 5, 3, 1]);
  assert.deepEqual([out.rawErrorPct, out.errorPct, out.toolErrorPct], [71.43, 60, 50]);
  assert.deepEqual(out.backends.library.kinds, { unrecorded: 2, timeout: 1 });
  assert.deepEqual(out.backends.library.tools, { wg_query: { calls: 2, errors: 1, kinds: { timeout: 1 } } });
});

test('the gateway meters tool and error kind on both routes, and no message, argument or reply', async (t) => {
  const dir = scratch(t);
  writeFileSync(join(dir, 'backend.mjs'), BACKEND);
  const spec = { command: process.execPath, args: [join(dir, 'backend.mjs')], timeoutMs: 700 };
  const gw = createGateway({
    port: 0,
    stateDir: join(dir, 'state'),
    backends: { lib: spec, scoped: { ...spec, facade: false }, gone: { command: join(dir, 'nothing-here') } },
  });
  t.after(() => gw.close());
  const port = await gw.listen();
  const post = async (route, method, params) => (await fetch(`http://127.0.0.1:${port}/mcp/${route}`, {
    method: 'POST', body: JSON.stringify({ jsonrpc: '2.0', id: 1, method, params }),
  })).json();
  const tool = (name) => post('lib', 'tools/call', { name, arguments: { note: 'SECRET-IN-ARGS' } });
  const facade = (name, args) => post('siso', 'tools/call', { name, arguments: args });

  const probe = await post('lib', 'server/discover', {});
  assert.equal(probe.error.code, -32601, 'the client still gets the refusal that makes it fall back to initialize');
  await post('lib', 'initialize', {});
  await tool('good');
  await tool('good');
  await tool('bad');
  await tool('picky');
  await tool('hangs');
  await tool('dies');
  await post('gone', 'tools/call', { name: 'good' });
  await facade('siso_ask', { backend: 'lib' });
  await facade('siso_ask', { backend: 'lib', tool: 'good' });
  await facade('siso_ask', { backend: 'lib', tool: 'bad' });
  await facade('siso_ask', { backend: 'lib', tool: 'nope', describe: true });
  await facade('siso_ask', { backend: 'lib', tool: 'data_put' });
  await facade('siso_ask', { backend: 'SECRET-BACKEND', tool: 'good' });
  await facade('siso_ask', { backend: 'scoped', tool: 'good' });
  await facade('siso_act', { backend: 'lib' });

  const file = join(dir, 'state', 'meter.jsonl');
  assert.doesNotMatch(readFileSync(file, 'utf8'), /SECRET/u);
  const { backends, probes } = await summarizeMeter(file);
  assert.equal(probes, 1);
  assert.deepEqual(backends.lib.tools, {
    good: { calls: 3, errors: 0, kinds: {} },
    bad: { calls: 2, errors: 2, kinds: { tool_error: 2 } },
    picky: { calls: 1, errors: 1, kinds: { invalid_params: 1 } },
    hangs: { calls: 1, errors: 1, kinds: { timeout: 1 } },
    dies: { calls: 1, errors: 1, kinds: { backend_exit: 1 } },
    nope: { calls: 1, errors: 1, kinds: { unknown_tool: 1 } },
    data_put: { calls: 1, errors: 1, kinds: { needs_siso_act: 1 } },
    '(unnamed)': { calls: 1, errors: 1, kinds: { missing_tool: 1 } },
  });
  assert.deepEqual(backends.gone.kinds, { backend_unavailable: 1 });
  assert.deepEqual(backends.scoped.kinds, { direct_only: 1 });
  assert.deepEqual(backends.siso.kinds, { unknown_backend: 1 });
});

test('a backend run from versions/<commit> reports that commit, not an enclosing repo, and recycles when current moves', async (t) => {
  const dir = scratch(t);
  const git = (...args) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@t', ...args], { encoding: 'utf8' });
  git('init', '-q');
  git('commit', '-q', '--allow-empty', '-m', 'an unrelated repo around the releases');
  const [one, two] = ['1'.repeat(40), '2'.repeat(40)];
  for (const sha of [one, two]) {
    mkdirSync(join(dir, 'versions', sha, 'bin'), { recursive: true });
    writeFileSync(join(dir, 'versions', sha, 'bin', 'mcp.mjs'), BACKEND);
  }
  symlinkSync(join(dir, 'versions', one), join(dir, 'current'));
  const b = new StdioBackend('tf', { command: process.execPath, args: [join(dir, 'current', 'bin', 'mcp.mjs')] }, 3_600_000);
  t.after(() => b.close());
  const call = async () => (await b.send({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'good' } })).result.pid;
  const before = await call();
  assert.equal(b.status().head, one.slice(0, 12));
  const later = Date.now() + 61_000;
  assert.equal(b.reapIfIdle(later), false);
  symlinkSync(join(dir, 'versions', two), join(dir, 'next'));
  renameSync(join(dir, 'next'), join(dir, 'current'));
  const old = b.child;
  assert.equal(b.reapIfIdle(later + 61_000), true, 'the release moved: recycle');
  await new Promise((resolve) => old.once('exit', resolve));
  assert.notEqual(await call(), before);
  assert.equal(b.status().head, two.slice(0, 12));
  assert.equal(releaseHead('/x/versions/v1.2/bin/a.ts'), null);
});

test('the command exits 1 over the limit or with nothing to judge, and 0 under it', (t) => {
  const dir = scratch(t);
  const file = join(dir, 'meter.jsonl');
  const run = (...args) => spawnSync(process.execPath, [CLI, '--file', file, ...args], { encoding: 'utf8' });
  const line = (extra) => `${JSON.stringify({ ts: Date.now(), backend: 'library', method: 'tools/call', tool: 'wg_query', ok: true, outBytes: 9, ...extra })}\n`;
  writeFileSync(file, line().repeat(19) + line({ ok: false, errorKind: 'timeout' }) + '{"ts":');
  assert.equal(run('--max-error-pct', '5').status, 0);
  assert.equal(run('--max-error-pct', '4.9').status, 1);
  assert.equal(run('--since', '2999-01-01', '--max-error-pct', '5').status, 1);
  assert.equal(run('--hours', 'soon').status, 2);
  assert.match(run().stdout, /wg_query: 20 calls, 1 failed \(timeout 1\)/u);
});
