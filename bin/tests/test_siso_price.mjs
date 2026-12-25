import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

const price = resolve(import.meta.dirname, '..', 'siso-price');
// 11 clean, made-up Solutions Architect rows at 100, 110, ... 200 so every quantile lands on a known value:
// P25 = 125, P50 = 150, P90 = 190. Experience rises with the price.
const rows = Array.from({ length: 11 }, (_, i) => ({ id: i + 1, vendor_name: 'V' + String(i).padStart(2, '0'),
  labor_category: 'Senior Solutions Architect', current_price: 100 + i * 10, schedule: 'MAS', min_years_experience: i }));
const noise = [
  { id: 100, vendor_name: 'CHEAP', labor_category: 'Solutions Architect', current_price: 39.99, schedule: 'MAS', min_years_experience: 10 },
  { id: 101, vendor_name: 'PRICEY', labor_category: 'Solutions Architect', current_price: 650.01, schedule: 'MAS', min_years_experience: 10 },
  { id: 102, vendor_name: 'OTHER', labor_category: 'Project Manager', current_price: 150, schedule: 'MAS', min_years_experience: 10 },
];
const wrap = list => ({ hits: { total: { value: list.length }, hits: list.map(_source => ({ _source })) } });

function fixture(t, list = [...rows, ...noise]) {
  const dir = mkdtempSync(join(tmpdir(), 'w17c-price-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const input = join(dir, 'calc.json');
  writeFileSync(input, JSON.stringify(wrap(list)));
  // Any live request would fail loudly: the tests never touch the network.
  const env = { PATH: process.env.PATH, HOME: dir, HTTPS_PROXY: 'http://127.0.0.1:9', HTTP_PROXY: 'http://127.0.0.1:9' };
  const run = (args, status = 0) => {
    const r = spawnSync(price, ['--input', input, ...args], { cwd: dir, env, encoding: 'utf8', timeout: 30_000 });
    assert.equal(r.status, status, String(r.error ?? '') + r.stderr + r.stdout);
    return r;
  };
  return { dir, input, run, json: args => JSON.parse(run(['--json', ...args]).stdout) };
}

test('P25, P50 and P90 are exact linear-interpolation quantiles and outliers are excluded', t => {
  const r = fixture(t).json(['--role', 'solutions architect']);
  assert.deepEqual(r.options.map(o => [o.tier, o.hourlyRate]), [['P25', 125], ['P50', 150], ['P90', 190]]);
  assert.equal(r.counts.usable, 11);
  assert.equal(r.counts.outliersExcluded, 2);
  assert.equal(r.counts.roleMatches, 13);
  assert.equal(r.source, 'local cache');
});

test('--hours defaults to 136 and scales the monthly fee', t => {
  const f = fixture(t);
  assert.deepEqual(f.json(['--role', 'architect']).options.map(o => o.fee), [125 * 136, 150 * 136, 190 * 136]);
  assert.deepEqual(f.json(['--role', 'architect', '--hours', '100']).options.map(o => [o.hours, o.fee]),
    [[100, 12500], [100, 15000], [100, 19000]]);
});

test('--exp keeps only rates with at least that many years', t => {
  const r = fixture(t).json(['--role', 'architect', '--exp', '5']);
  // rows 5..10 -> 150..200
  assert.equal(r.counts.usable, 6);
  assert.equal(r.counts.belowMinExperience, 5);
  assert.deepEqual(r.options.map(o => o.hourlyRate), [162.5, 175, 195]);
});

test('FTE comparison uses the supplied salary or a labeled P50 benchmark', t => {
  const f = fixture(t);
  const given = f.json(['--role', 'architect', '--fte-salary', '120000']);
  assert.equal(given.fte.monthlyLoadedCost, 13500);
  assert.equal(given.fte.option2FeeVsFte, Math.round(150 * 136 / 13500 * 100) / 100);
  assert.match(given.fte.salaryBasis, /supplied/);
  const derived = f.json(['--role', 'architect']);
  assert.equal(derived.fte.salary, 150 * 2080 * 0.65);
  assert.match(derived.fte.salaryBasis, /benchmark estimate/);
});

test('references are five named contracts nearest the P50 rate', t => {
  const r = fixture(t).json(['--role', 'architect']);
  assert.equal(r.references.length, 5);
  assert.deepEqual(Object.keys(r.references[0]).sort(), ['current_price', 'labor_category', 'min_years_experience', 'schedule', 'vendor_name']);
  assert.equal(r.references[0].current_price, 150);
  assert.ok(r.references.every(x => Math.abs(x.current_price - 150) <= 20));
});

test('markdown output is a three-option table with provenance', t => {
  const out = fixture(t).run(['--role', 'architect', '--hours', '120']).stdout;
  assert.match(out, /^# 3-Option Proposal Anchor — architect/);
  assert.match(out, /\| 1\. Lean Sprint Floor \| P25 \| \$125\.00 \| \$15,000 \|/);
  assert.match(out, /\| 2\. Core Retainer Target \| P50 \| \$150\.00 \| \$18,000 \|/);
  assert.match(out, /\| 3\. Tier-1 Enterprise Anchor \| P90 \| \$190\.00 \| \$22,800 \|/);
  assert.match(out, /FTE replacement/);
  assert.match(out, /US GSA CALC\+ v3 awarded federal ceiling rates.*Ceiling rates represent contract maximums, cross-check P25\/P50\/P90 against scope/);
});

test('--input without --role uses every record; a bare call is a usage error', t => {
  const f = fixture(t, rows);
  assert.equal(f.json([]).counts.usable, 11);
  const bare = spawnSync(price, [], { encoding: 'utf8', env: { PATH: process.env.PATH } });
  assert.equal(bare.status, 2);
  assert.match(bare.stderr, /--role is required/);
});

test('an empty match exits 1 with a clean message and no stack trace', t => {
  const f = fixture(t);
  const r = f.run(['--role', 'astronaut'], 1);
  assert.match(r.stderr, /^no matching rates/);
  assert.doesNotMatch(r.stderr, /at .*\.mjs/);
  const asJson = f.run(['--json', '--role', 'architect', '--exp', '99'], 1);
  assert.match(JSON.parse(asJson.stdout).error, /no matching rates/);
});

test('bad numbers and unreadable input fail closed', t => {
  const f = fixture(t);
  for (const flag of ['--hours=0', '--hours=abc', '--exp=-1', '--exp', '--fte-salary=0', '--max-pages=1.5', '--bogus']) {
    f.run(['--role', 'architect', flag], 2);
  }
  const bad = join(f.dir, 'bad.json');
  writeFileSync(bad, '{not json');
  const r = spawnSync(price, ['--input', bad, '--role', 'x'], { encoding: 'utf8' });
  assert.equal(r.status, 3);
  assert.match(r.stderr, /cannot read --input/);
});

test('accepts a plain array of records and --cache-out writes a reusable cache', t => {
  const f = fixture(t, rows);
  const arrayFile = join(f.dir, 'array.json');
  writeFileSync(arrayFile, JSON.stringify(rows));
  const r = spawnSync(price, ['--input', arrayFile, '--json'], { encoding: 'utf8' });
  assert.equal(JSON.parse(r.stdout).options[1].hourlyRate, 150);
  const cache = join(f.dir, 'out', 'cache.json');
  f.run(['--role', 'architect', '--cache-out', cache]);
  assert.ok(existsSync(cache));
  const again = spawnSync(price, ['--input', cache, '--role', 'architect', '--json'], { encoding: 'utf8' });
  assert.equal(JSON.parse(again.stdout).counts.usable, 11);
});
