#!/usr/bin/env node
// pass-k: pass^k, not pass@k. Every one of k consecutive runs must pass; the first flake fails the whole check.
//   pass-k.mjs --cmd "<cmd>" [--k 3] [--cwd DIR] [--timeout SEC]
//              [--quarantine quarantine.json] [--today YYYY-MM-DD] [--json]
//   pass-k.mjs --quarantine quarantine.json            (expiry check only)
// quarantine.json: [{ "test": "name", "expires": "YYYY-MM-DD", "reason": "...", "owner": "..." }]
//   or { "entries": [ ...same... ] }. Entries need test + expires; an entry past its expiry fails the check.
// Exit 0 = pass, 1 = fail, 2 = usage error.
import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';

function usage(msg) {
  if (msg) console.error(`pass-k: ${msg}`);
  console.error('usage: pass-k.mjs --cmd "<cmd>" [--k 3] [--cwd DIR] [--timeout SEC] [--quarantine file.json] [--today YYYY-MM-DD] [--json]');
  process.exit(2);
}

const args = process.argv.slice(2);
const opt = { k: 3, cwd: process.cwd(), timeout: 300, json: false, today: new Date().toISOString().slice(0, 10) };
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  const val = () => (i + 1 < args.length ? args[++i] : usage(`${a} needs a value`));
  if (a === '--cmd') opt.cmd = val();
  else if (a === '--k') opt.k = Number.parseInt(val(), 10);
  else if (a === '--cwd') opt.cwd = val();
  else if (a === '--timeout') opt.timeout = Number(val());
  else if (a === '--quarantine') opt.quarantine = val();
  else if (a === '--today') opt.today = val();
  else if (a === '--json') opt.json = true;
  else usage(`unknown argument ${a}`);
}
if (!opt.cmd && !opt.quarantine) usage('--cmd or --quarantine required');
if (!Number.isInteger(opt.k) || opt.k < 1) usage('--k must be a positive integer');
if (!/^\d{4}-\d{2}-\d{2}$/.test(opt.today)) usage('--today must be YYYY-MM-DD');

const result = { ok: true, k: opt.k, runs: [], quarantine: [], failures: [] };
const fail = (msg) => { result.ok = false; result.failures.push(msg); };

if (opt.quarantine) {
  let raw;
  try { raw = JSON.parse(readFileSync(opt.quarantine, 'utf8')); } catch (e) { usage(`cannot read ${opt.quarantine}: ${e.message}`); }
  const entries = Array.isArray(raw) ? raw : raw?.entries;
  if (!Array.isArray(entries)) usage('quarantine.json must be an array or { "entries": [...] }');
  for (const e of entries) {
    const name = e?.test ?? '(unnamed)';
    if (!e?.test || !/^\d{4}-\d{2}-\d{2}$/.test(e?.expires ?? '')) {
      fail(`quarantine entry "${name}" needs test and expires (YYYY-MM-DD)`);
      result.quarantine.push({ test: name, status: 'invalid' });
    } else if (e.expires < opt.today) {
      fail(`quarantine entry "${name}" expired ${e.expires} (today ${opt.today}): fix the test or delete it`);
      result.quarantine.push({ test: name, expires: e.expires, status: 'expired' });
    } else result.quarantine.push({ test: name, expires: e.expires, status: 'active' });
  }
}

if (opt.cmd) {
  for (let n = 1; n <= opt.k; n++) {
    const r = spawnSync(opt.cmd, { shell: true, cwd: opt.cwd, encoding: 'utf8', timeout: opt.timeout * 1000 });
    const pass = r.status === 0;
    const tail = `${r.stdout || ''}${r.stderr || ''}`.trim().split('\n').slice(-8).join('\n');
    result.runs.push({ run: n, exit: r.status ?? r.signal, pass });
    if (!pass) {
      fail(`run ${n}/${opt.k} failed (exit ${r.status ?? r.signal})${n > 1 ? `; runs 1-${n - 1} passed, so this is a flake` : ''}`);
      result.tail = tail;
      break;
    }
  }
}

if (opt.json) console.log(JSON.stringify(result, null, 2));
else {
  for (const q of result.quarantine) console.log(`quarantine ${q.status}: ${q.test}${q.expires ? ` (expires ${q.expires})` : ''}`);
  for (const r of result.runs) console.log(`run ${r.run}/${opt.k}: ${r.pass ? 'pass' : `FAIL (exit ${r.exit})`}`);
  for (const f of result.failures) console.log(`FAIL: ${f}`);
  if (result.tail) console.log(result.tail.replace(/^/gm, '  '));
  console.log(result.ok ? `PASS^${opt.k}${opt.cmd ? '' : ' (quarantine only)'}` : `PASS^${opt.k}: FAIL`);
}
process.exit(result.ok ? 0 : 1);
