#!/usr/bin/env node
// planted-bug-bar: the siso-proof bar. A check only counts if it can fail.
//   planted-bug-bar.mjs --check-cmd "<cmd>" --disarm-env PROOF_DISARM[=1] [--cwd DIR] [--timeout SEC] [--json]
// 1. Disarmed (env var set) the check must go RED (non-zero exit, not a missing command).
// 2. Armed (env var removed) the check must go GREEN twice in a row.
// A check that stays green when disarmed is a tautology and fails the bar.
// Exit 0 = bar met, 1 = bar failed, 2 = usage error.
import { spawnSync } from 'node:child_process';

function usage(msg) {
  if (msg) console.error(`planted-bug-bar: ${msg}`);
  console.error('usage: planted-bug-bar.mjs --check-cmd "<cmd>" --disarm-env NAME[=VALUE] [--cwd DIR] [--timeout SEC] [--json]');
  process.exit(2);
}

const args = process.argv.slice(2);
const opt = { cwd: process.cwd(), timeout: 120, json: false };
for (let i = 0; i < args.length; i++) {
  const a = args[i];
  const val = () => (i + 1 < args.length ? args[++i] : usage(`${a} needs a value`));
  if (a === '--check-cmd') opt.cmd = val();
  else if (a === '--disarm-env') opt.disarm = val();
  else if (a === '--cwd') opt.cwd = val();
  else if (a === '--timeout') opt.timeout = Number(val());
  else if (a === '--json') opt.json = true;
  else usage(`unknown argument ${a}`);
}
if (!opt.cmd) usage('--check-cmd required');
if (!opt.disarm) usage('--disarm-env required');
const eq = opt.disarm.indexOf('=');
const disarmName = eq < 0 ? opt.disarm : opt.disarm.slice(0, eq);
const disarmValue = eq < 0 ? '1' : opt.disarm.slice(eq + 1);
if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(disarmName)) usage(`bad env name ${disarmName}`);

function run(disarmed) {
  const env = { ...process.env };
  delete env[disarmName];
  if (disarmed) env[disarmName] = disarmValue;
  const r = spawnSync(opt.cmd, { shell: true, cwd: opt.cwd, env, encoding: 'utf8', timeout: opt.timeout * 1000 });
  const tail = `${r.stdout || ''}${r.stderr || ''}`.trim().split('\n').slice(-5).join('\n');
  return { status: r.status, signal: r.signal, timedOut: r.error?.code === 'ETIMEDOUT', tail };
}

const steps = [];
const record = (name, expect, res, ok, why) => steps.push({ name, expect, exit: res.status, signal: res.signal, ok, why, tail: ok ? '' : res.tail });

const red = run(true);
const couldNotRun = red.status === null || red.status === 126 || red.status === 127;
record('disarmed', 'RED', red, red.status !== 0 && !couldNotRun,
  red.status === 0 ? 'check stayed GREEN when disarmed: it is a tautology' : couldNotRun ? 'check could not run (timeout, signal or command not found), not a real RED' : 'went RED as required');
let ok = steps[0].ok;
if (ok) {
  for (const n of [1, 2]) {
    const g = run(false);
    const pass = g.status === 0;
    record(`armed-${n}`, 'GREEN', g, pass, pass ? 'GREEN as required' : `armed run ${n} exited ${g.status ?? g.signal}`);
    if (!pass) { ok = false; break; }
  }
}

if (opt.json) console.log(JSON.stringify({ ok, check: opt.cmd, disarmEnv: `${disarmName}=${disarmValue}`, steps }, null, 2));
else {
  for (const s of steps) console.log(`${s.ok ? 'ok  ' : 'FAIL'} ${s.name} (want ${s.expect}, exit ${s.exit ?? s.signal}): ${s.why}${s.tail ? `\n${s.tail.replace(/^/gm, '     ')}` : ''}`);
  console.log(ok ? 'PLANTED-BUG BAR: PASS' : 'PLANTED-BUG BAR: FAIL');
}
process.exit(ok ? 0 : 1);
