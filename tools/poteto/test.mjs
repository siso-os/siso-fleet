// node --test tools/poteto/test.mjs
// Slop patterns are assembled from pieces so this file does not trip its own audit.
import test from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, rmSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

const here = dirname(fileURLToPath(import.meta.url));
const AUDIT = join(here, '..', '..', 'bin', 'siso-poteto-audit');
const BAR = join(here, 'planted-bug-bar.mjs');
const PASSK = join(here, 'pass-k.mjs');
const made = [];
const tmp = () => { const d = mkdtempSync(join(tmpdir(), 'poteto-test-')); made.push(d); return d; };
test.after(() => made.forEach((d) => rmSync(d, { recursive: true, force: true })));

const put = (root, rel, body) => { const p = join(root, rel); mkdirSync(dirname(p), { recursive: true }); writeFileSync(p, body); };
const node = (script, ...a) => spawnSync(process.execPath, [script, ...a], { encoding: 'utf8' });
const audit = (repo, ...a) => node(AUDIT, repo, ...a);
const sh = (cmd, cwd) => spawnSync('git', cmd, { cwd, encoding: 'utf8' });

function cleanRepo() {
  const r = tmp();
  sh(['init', '-q'], r);
  put(r, 'src/util.ts', 'export const add = (a: number, b: number) => a + b;\n');
  put(r, 'src/index.ts', "import { add } from './util';\nexport default add;\n");
  put(r, 'src/util.test.ts', "import { add } from './util';\nit('adds', () => { if (add(1, 2) !== 3) throw new Error('bad'); });\n");
  put(r, 'src/assets/logo.png', 'png');
  return r;
}

function dirtyRepo() {
  const r = cleanRepo();
  const mods = Array.from({ length: 25 }, (_, i) => `import m${i} from './m${i}';`).join('\n');
  const body = Array.from({ length: 320 }, (_, i) => `console.log(${i});`).join('\n');
  put(r, 'src/app.ts', `${mods}\n${body}\n`); // god-mount
  put(r, 'src/hack.ts', `// ${'temp'}orary ${'work'}around for the race\nconst x = 1;\n// @ts-${'ignore'}\nconst y: number = 'a';\n`);
  put(r, 'src/flaky.test.ts', `export default { ${'re'}${'try'}: 3 };\n`);
  put(r, 'src/proof.log', 'agent output');
  return r;
}

test('audit: clean repo scores T2/T3 and passes --fail-below T2', () => {
  const res = audit(cleanRepo(), '--json', '--fail-below', 'T2');
  assert.equal(res.status, 0, res.stdout + res.stderr);
  const j = JSON.parse(res.stdout);
  assert.ok(['T2', 'T3'].includes(j.tier), `tier ${j.tier}`);
  assert.equal(j.findings.length, 0);
  assert.equal(j.passed, true);
});

test('audit: dirty repo catches every slop class, drops to T0/T1, fails --fail-below T2', () => {
  const res = audit(dirtyRepo(), '--json', '--fail-below', 'T2');
  assert.equal(res.status, 1, res.stdout + res.stderr);
  const j = JSON.parse(res.stdout);
  assert.ok(['T0', 'T1'].includes(j.tier), `tier ${j.tier}`);
  const kinds = new Set(j.findings.map((f) => f.kind));
  for (const k of ['god-mount', 'over-300', 'rationalization', 'suppression', 'retry-masking', 'binary-in-source']) assert.ok(kinds.has(k), `missing ${k}: ${[...kinds]}`);
  assert.ok(j.findings.find((f) => f.kind === 'suppression').line === 3, 'suppression cited at file:line');
  assert.ok(j.fixList.length > 0 && /^[^ ]+:\d+ \[/.test(j.fixList[0]), j.fixList[0]);
  assert.equal(j.passed, false);
});

test('audit: long sleeps and skipped tests are caught; assets and plain source are not', () => {
  const r = cleanRepo();
  put(r, 'src/slow.test.ts', `it${'.sk'}${'ip'}('later', () => {});\nsetTimeout(() => {}, 9000);\nsetTimeout(() => {}, 100);\n`);
  const j = JSON.parse(audit(r, '--json').stdout);
  assert.equal(j.metrics.flaky, 1);
  assert.equal(j.metrics.skips, 1);
  assert.equal(j.metrics.impure, 0);
});

test('audit: ratchet baseline fails on regression and no-arg repo is a usage error', () => {
  const clean = cleanRepo();
  const base = join(clean, 'baseline.json');
  assert.equal(audit(clean, '--write-baseline', base).status, 0);
  assert.equal(audit(clean, '--baseline', base).status, 0);
  put(clean, 'src/more.test.ts', `export default { ${'re'}${'tries'}: 2 };\n`);
  assert.equal(audit(clean, '--baseline', base).status, 1);
  assert.equal(node(AUDIT).status, 2);
});

test('audit: runs in under 5s', () => {
  const t = Date.now();
  audit(dirtyRepo(), '--json');
  assert.ok(Date.now() - t < 5000);
});

test('planted-bug-bar: passes a check that goes RED when disarmed', () => {
  const cmd = `node -e "process.exit(process.env.PROOF_DISARM ? 1 : 0)"`;
  const res = node(BAR, '--check-cmd', cmd, '--disarm-env', 'PROOF_DISARM=1');
  assert.equal(res.status, 0, res.stdout);
  assert.match(res.stdout, /PLANTED-BUG BAR: PASS/);
});

test('planted-bug-bar: fails a tautology that stays green when disarmed', () => {
  const res = node(BAR, '--check-cmd', 'node -e "process.exit(0)"', '--disarm-env', 'PROOF_DISARM');
  assert.equal(res.status, 1, res.stdout);
  assert.match(res.stdout, /tautology/);
});

test('planted-bug-bar: fails when armed check is red, and when the command does not exist', () => {
  assert.equal(node(BAR, '--check-cmd', 'node -e "process.exit(1)"', '--disarm-env', 'X').status, 1);
  const missing = node(BAR, '--check-cmd', 'definitely-not-a-command-xyz', '--disarm-env', 'X');
  assert.equal(missing.status, 1, 'exit 127 must not count as a real RED');
});

test('pass-k: passes a deterministic check k=3', () => {
  const res = node(PASSK, '--cmd', 'node -e "process.exit(0)"', '--k', '3');
  assert.equal(res.status, 0, res.stdout);
  assert.match(res.stdout, /run 3\/3: pass/);
});

test('pass-k: fails a 1-in-3 flaky check', () => {
  const d = tmp();
  const counter = join(d, 'n');
  const script = join(d, 'flaky.js');
  writeFileSync(script, `const fs=require('fs');const f=${JSON.stringify(counter)};const n=(fs.existsSync(f)?+fs.readFileSync(f,'utf8'):0)+1;fs.writeFileSync(f,String(n));process.exit(n===2?1:0);`);
  const res = node(PASSK, '--cmd', `node ${script}`, '--k', '3');
  assert.equal(res.status, 1, res.stdout);
  assert.match(res.stdout, /flake/);
  assert.equal(readFileSync(counter, 'utf8'), '2', 'stops at the first failing run');
});

test('pass-k: fails an expired quarantine entry, accepts a live one', () => {
  const d = tmp();
  const q = join(d, 'quarantine.json');
  writeFileSync(q, JSON.stringify([{ test: 'old flake', expires: '2026-01-01', reason: 'r', owner: 'o' }]));
  const expired = node(PASSK, '--quarantine', q, '--today', '2026-12-08');
  assert.equal(expired.status, 1, expired.stdout);
  assert.match(expired.stdout, /expired 2026-01-01/);
  writeFileSync(q, JSON.stringify({ entries: [{ test: 'new flake', expires: '2027-01-01' }] }));
  assert.equal(node(PASSK, '--quarantine', q, '--today', '2026-12-08').status, 0);
  // combined: command passes but quarantine expired still fails
  writeFileSync(q, JSON.stringify([{ test: 'x', expires: '2026-12-07' }]));
  assert.equal(node(PASSK, '--cmd', 'node -e "0"', '--quarantine', q, '--today', '2026-12-08').status, 1);
});

test('files exist', () => assert.ok(existsSync(AUDIT) && existsSync(BAR) && existsSync(PASSK)));
