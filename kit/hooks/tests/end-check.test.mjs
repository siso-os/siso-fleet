import test from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');
const hook = join(root, 'hooks/end-check.mjs');

/** A repo whose own check leaves a mark each time it runs, and fails while a file says so. */
function repo(t, { remote = 'https://github.com/sisodias/example', check = true } = {}) {
  const dir = mkdtempSync(join(tmpdir(), 'end-check-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const put = (path, text) => { mkdirSync(dirname(join(dir, path)), { recursive: true }); writeFileSync(join(dir, path), text); };
  const git = (...args) => assert.equal(spawnSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args]).status, 0, args.join(' '));
  put('.gitignore', 'ran\n');
  put('src/a.ts', 'export const a = 1;\n');
  if (check) put('.agents/hooks/stop-verify.sh', 'echo x >> ran\ngrep -q broken src/a.ts || exit 0\necho "BLOCKED (stop-verify): src/a.ts:1 is broken" >&2\nexit 2\n');
  git('init', '-q');
  git('add', '-A');
  git('commit', '-q', '-m', 'start');
  if (remote) git('remote', 'add', 'origin', remote);
  return { dir, put, ran: () => existsSync(join(dir, 'ran')) };
}
/** A private overlay with these words in its kit-hooks.json, as the environment of a hook. */
function withOverlay(t, text) {
  const dir = mkdtempSync(join(tmpdir(), 'end-check-overlay-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  writeFileSync(join(dir, 'kit-hooks.json'), text);
  return { SISO_OVERLAY: dir };
}
let environment = {};
const end = (payload, ...args) => {
  const r = spawnSync(process.execPath, [hook, ...args], { input: JSON.stringify(payload), encoding: 'utf8', env: { ...process.env, ...environment } });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trim();
};
const codex = (cwd, more = {}) => end({ hook_event_name: 'Stop', stop_hook_active: false, cwd, ...more });
const agy = (cwd, more = {}) => end({ hookEventName: 'Stop', executionNum: 0, terminationReason: 'NO_TOOL_CALL', fullyIdle: true,
  continuationActive: false, cwd, workspacePaths: [cwd], ...more }, '--agy');

test('a failing check keeps the agent going, in each host\'s own words, from any folder of the repo', (t) => {
  const { dir, put } = repo(t);
  put('src/a.ts', 'broken\n');
  const reason = 'BLOCKED (stop-verify): src/a.ts:1 is broken';
  assert.deepEqual(JSON.parse(codex(dir)), { decision: 'block', reason });
  assert.deepEqual(JSON.parse(codex(join(dir, 'src'))), { decision: 'block', reason });
  assert.deepEqual(JSON.parse(agy(dir)), { decision: 'continue', reason });
  assert.deepEqual(JSON.parse(agy('', { workspacePaths: [dir] })), { decision: 'continue', reason });
});

test('a passing check says nothing', (t) => {
  const { dir, put, ran } = repo(t);
  put('src/new.py', 'a = 1\n');
  assert.equal(codex(dir), '');
  assert.ok(ran(), 'the check did run');
  assert.equal(agy(dir), '{}');
});

test('a turn is sent back once, never in a loop', (t) => {
  const { dir, put, ran } = repo(t);
  put('src/a.ts', 'broken\n');
  assert.equal(codex(dir, { stop_hook_active: true }), '');
  assert.equal(agy(dir, { continuationActive: true }), '{}');
  assert.equal(agy(dir, { executionNum: 1 }), '{}');
  assert.ok(!ran());
});

test('an Antigravity turn that was cancelled, failed or still has work running is left alone', (t) => {
  const { dir, put, ran } = repo(t);
  put('src/a.ts', 'broken\n');
  for (const more of [{ terminationReason: 'USER_CANCELED' }, { terminationReason: 'ERROR' }, { fullyIdle: false }]) assert.equal(agy(dir, more), '{}');
  assert.ok(!ran());
});

test('the check does not run when no code changed', (t) => {
  const { dir, put, ran } = repo(t);
  assert.equal(codex(dir), '');
  put('notes.md', 'words\n');
  assert.equal(codex(dir), '');
  assert.ok(!ran());
});

test('another owner\'s repo never gets its script run', (t) => {
  for (const remote of ['', 'https://github.com/someone/sisodias', 'https://example.com/sisodias/x', 'https://github.com.example.com/sisodias/x', 'https://github.com/sisodias-x/y']) {
    const { dir, put, ran } = repo(t, { remote });
    put('src/a.ts', 'broken\n');
    assert.equal(codex(dir), '', remote);
    assert.ok(!ran(), remote);
  }
  for (const remote of ['git@github.com:siso-os/x.git', 'https://x-access-token@github.com/siso-os/x', ...(overlay('kit-hooks-cases').end_check_remotes ?? [])]) {
    const { dir, put, ran } = repo(t, { remote });
    put('src/a.ts', 'broken\n');
    assert.match(codex(dir), /is broken/, remote);
    assert.ok(ran(), remote);
  }
});

test('a partner organisation is ours only where the private overlay names it, and an overlay that cannot be read is said once', (t) => {
  const { dir, put, ran } = repo(t, { remote: 'https://github.com/Acme-Shop/x' });
  put('src/a.ts', 'broken\n');
  t.after(() => { environment = {}; });
  environment = { SISO_OVERLAY: '0' };
  assert.equal(codex(dir), '');
  environment = withOverlay(t, '{not json');
  assert.match(JSON.parse(codex(dir)).reason, /did not run: the private overlay .*kit-hooks\.json is not a JSON object/);
  assert.equal(codex(dir, { stop_hook_active: true }), '');
  assert.ok(!ran());
  environment = withOverlay(t, '{"orgs":["acme-shop"]}');
  assert.match(codex(dir), /is broken/);
});

test('a repo without the check, and a folder that is no repo, end as usual', (t) => {
  const { dir, put } = repo(t, { check: false });
  put('src/a.ts', 'broken\n');
  assert.equal(codex(dir), '');
  const plain = mkdtempSync(join(tmpdir(), 'end-check-plain-'));
  t.after(() => rmSync(plain, { recursive: true, force: true }));
  assert.equal(codex(plain), '');
});

test('Codex and Antigravity run it when a turn ends; Claude does not, because each repo already wires its own', () => {
  const { profiles } = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  assert.deepEqual(profiles.codex.events.Stop, [{ hook: 'end-check', timeout: 300 }]);
  assert.deepEqual(profiles.antigravity.events.Stop.at(-1), { hook: 'end-check', args: ['--agy'], timeout: 300 });
  assert.ok(!profiles.claude.events.Stop.some((e) => e.hook === 'end-check'));
});
