#!/usr/bin/env node
// 3-option proposal anchor from awarded US federal ceiling rates (GSA CALC+ v3, public, keyless).
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { dirname } from 'node:path';
import { parseArgs } from 'node:util';

const API = 'https://api.gsa.gov/acquisition/calc/v3/api/ceilingrates/';
const PAGE_SIZE = 100;
const MIN_PRICE = 40, MAX_PRICE = 650;
const USAGE = `siso-price --role <labor category> [--exp <min years>] [--hours <n, default 136>] [--fte-salary <usd>]
            [--input <calc+ json> | [--cache-out <path>] [--max-pages <n, default 10>]] [--json]
Exit 0 ok, 1 no matching rates, 2 bad usage, 3 API or file error.`;

class Fail extends Error { constructor(message, code) { super(message); this.code = code; } }

function number(name, raw, { min = 0, allowZero = false } = {}) {
  if (raw === undefined) return undefined;
  const n = /^\d+(\.\d+)?$/.test(String(raw).trim()) ? Number(raw) : NaN;
  if (!Number.isFinite(n) || n < min || (!allowZero && n === 0)) throw new Fail(`--${name} must be a ${allowZero ? 'non-negative' : 'positive'} number`, 2);
  return n;
}

// Linear interpolation between closest ranks (the numpy default), on a sorted ascending array.
export function quantile(sorted, q) {
  const pos = (sorted.length - 1) * q, lo = Math.floor(pos), hi = Math.ceil(pos);
  return sorted[lo] + (sorted[hi] - sorted[lo]) * (pos - lo);
}
const cents = n => Math.round(n * 100) / 100;

function sources(doc) {
  const hits = Array.isArray(doc) ? doc : doc?.hits?.hits;
  if (!Array.isArray(hits)) throw new Fail('input is not a CALC+ response (expected hits.hits[] or an array of rate records)', 3);
  return hits.map(h => (h && typeof h === 'object' && h._source) || h).filter(h => h && typeof h === 'object');
}

async function fetchLive(role, maxPages) {
  const hits = [];
  let total = 0;
  for (let page = 1; page <= maxPages; page++) {
    const url = `${API}?keyword=${encodeURIComponent(role)}&page_size=${PAGE_SIZE}&page=${page}`;
    let doc;
    try {
      const res = await fetch(url, { headers: { accept: 'application/json' }, signal: AbortSignal.timeout(20_000) });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      doc = await res.json();
    } catch (e) { throw new Fail(`GSA CALC+ request failed: ${e.message}`, 3); }
    const page_hits = doc?.hits?.hits;
    if (!Array.isArray(page_hits)) throw new Fail('GSA CALC+ response has no hits.hits[]', 3);
    total = doc.hits.total?.value ?? total;
    hits.push(...page_hits);
    if (page_hits.length < PAGE_SIZE || hits.length >= total) break;
  }
  return { hits: { total: { value: total }, hits } };
}

function compute(records, { role, exp, hours, fteSalary, loaded }) {
  const seen = new Set();
  const rows = records.filter(r => {
    if (role && !String(r.labor_category ?? '').toLowerCase().includes(role.toLowerCase())) return false;
    if (r.id !== undefined) { if (seen.has(r.id)) return false; seen.add(r.id); }
    return true;
  });
  const priced = rows.filter(r => Number.isFinite(r.current_price));
  const sane = priced.filter(r => r.current_price >= MIN_PRICE && r.current_price <= MAX_PRICE);
  const usable = exp === undefined ? sane : sane.filter(r => Number(r.min_years_experience) >= exp);
  const counts = { roleMatches: rows.length, outliersExcluded: priced.length - sane.length, belowMinExperience: sane.length - usable.length, usable: usable.length };
  if (!usable.length) return { counts };
  const prices = usable.map(r => r.current_price).sort((a, b) => a - b);
  const p = { p25: quantile(prices, 0.25), p50: quantile(prices, 0.5), p90: quantile(prices, 0.9) };
  const fteDerived = fteSalary === undefined;
  const salary = fteDerived ? p.p50 * 2080 * 0.65 : fteSalary;
  const fteMonthly = salary * loaded / 12;
  const option = (n, name, tier, rate) => ({ option: n, name, tier, hourlyRate: cents(rate), hours, fee: cents(rate * hours) });
  const options = [option(1, 'Lean Sprint Floor', 'P25', p.p25), option(2, 'Core Retainer Target', 'P50', p.p50),
    option(3, 'Tier-1 Enterprise Anchor', 'P90', p.p90)];
  const unique = new Map(usable.map(r => [[r.vendor_name, r.labor_category, r.current_price, r.schedule, r.min_years_experience].join('|'), r]));
  const references = [...unique.values()].sort((a, b) => Math.abs(a.current_price - p.p50) - Math.abs(b.current_price - p.p50)
    || String(a.vendor_name).localeCompare(String(b.vendor_name)) || a.current_price - b.current_price).slice(0, 5)
    .map(r => ({ vendor_name: r.vendor_name, labor_category: r.labor_category, current_price: r.current_price,
      schedule: r.schedule, min_years_experience: r.min_years_experience }));
  return { counts, options, references, fte: {
    salary: cents(salary), salaryBasis: fteDerived ? 'benchmark estimate: P50 x 2080 h x 0.65' : 'supplied --fte-salary',
    loadedMultiplier: loaded, monthlyLoadedCost: cents(fteMonthly),
    option2FeeVsFte: cents(options[1].fee / fteMonthly) } };
}

const usd = n => '$' + n.toLocaleString('en-US', { minimumFractionDigits: 0, maximumFractionDigits: 0 });
const rate = n => '$' + n.toFixed(2);

function markdown(r) {
  const c = r.counts;
  const out = [`# 3-Option Proposal Anchor${r.input.role ? ` — ${r.input.role}` : ''}`, '',
    `Basis: ${c.usable} awarded federal ceiling rates${r.input.exp !== undefined ? ` with at least ${r.input.exp} years of experience` : ''}, `
    + `${rate(MIN_PRICE)}–${rate(MAX_PRICE)}/hr sanity band (${c.outliersExcluded} outliers dropped). Fee = hourly rate x ${r.input.hours} hours per month.`, '',
    '| Option | Tier | Hourly rate | Monthly fee |', '|---|---|---:|---:|',
    ...r.options.map(o => `| ${o.option}. ${o.name} | ${o.tier} | ${rate(o.hourlyRate)} | ${usd(o.fee)} |`), '',
    `**FTE replacement:** Option 2 costs ${(r.fte.option2FeeVsFte * 100).toFixed(0)}% of one fully loaded US hire `
    + `(${usd(r.fte.monthlyLoadedCost)}/month at ${r.fte.loadedMultiplier}x a ${usd(r.fte.salary)} salary; ${r.fte.salaryBasis}).`, '',
    'Nearest federal reference contracts to the P50 rate:', '',
    '| Vendor | Labor category | Rate | Schedule | Min years |', '|---|---|---:|---|---:|',
    ...r.references.map(x => `| ${x.vendor_name} | ${x.labor_category} | ${rate(x.current_price)} | ${x.schedule} | ${x.min_years_experience} |`), '',
    ...(r.truncated ? ['> **Truncated:** only the cheapest rates were fetched (raise --max-pages); percentiles are skewed low.', ''] : []),
    `_Source: US GSA CALC+ v3 awarded federal ceiling rates (public domain, ${r.source}). Ceiling rates represent contract maximums, `
    + 'cross-check P25/P50/P90 against scope._'];
  return out.join('\n');
}

async function main() {
  let values;
  try { ({ values } = parseArgs({ options: {
    role: { type: 'string' }, exp: { type: 'string' }, hours: { type: 'string' }, 'fte-salary': { type: 'string' },
    input: { type: 'string' }, 'cache-out': { type: 'string' }, 'max-pages': { type: 'string' },
    json: { type: 'boolean' }, help: { type: 'boolean' },
  }, allowPositionals: false })); } catch (e) { throw new Fail(e.message + '\n' + USAGE, 2); }
  if (values.help) return console.log(USAGE);
  const role = values.role?.trim();
  if (values.role !== undefined && !role) throw new Fail('--role must not be empty', 2);
  if (!role && !values.input) throw new Fail('--role is required unless --input supplies the records\n' + USAGE, 2);
  const hours = number('hours', values.hours) ?? 136;
  const exp = number('exp', values.exp, { allowZero: true });
  const fteSalary = number('fte-salary', values['fte-salary']);
  const maxPages = number('max-pages', values['max-pages']) ?? 10;
  if (!Number.isInteger(maxPages)) throw new Fail('--max-pages must be a whole number', 2);

  let doc, source;
  if (values.input) {
    try { doc = JSON.parse(readFileSync(values.input, 'utf8')); } catch (e) { throw new Fail(`cannot read --input: ${e.message}`, 3); }
    source = 'local cache';
  } else {
    doc = await fetchLive(role, maxPages);
    source = 'live API';
  }
  if (values['cache-out']) {
    mkdirSync(dirname(values['cache-out']), { recursive: true });
    writeFileSync(values['cache-out'], JSON.stringify(doc) + '\n');
  }
  const records = sources(doc);
  const result = compute(records, { role: values.input ? role : undefined, exp, hours, fteSalary, loaded: 1.35 });
  const meta = { schema: 'siso.price/1', source, input: { role: role ?? null, exp: exp ?? null, hours },
    provenance: 'US GSA CALC+ v3 awarded federal ceiling rates; ceiling rates represent contract maximums, cross-check P25/P50/P90 against scope',
    priceBand: [MIN_PRICE, MAX_PRICE], quantile: 'linear interpolation (type 7)', recordsLoaded: records.length,
    // The API sorts by price ascending, so a capped fetch is the cheapest slice and skews every percentile low.
    truncated: Number(doc?.hits?.total?.value ?? 0) > records.length };
  if (!result.options) {
    const message = `no matching rates (${JSON.stringify(result.counts)})`;
    if (values.json) console.log(JSON.stringify({ ...meta, error: message, counts: result.counts }));
    throw new Fail(message, 1);
  }
  if (values.json) console.log(JSON.stringify({ ...meta, ...result }, null, 2));
  else console.log(markdown({ ...meta, ...result, input: { role, exp, hours } }));
}

main().catch(e => {
  console.error(e instanceof Fail ? e.message : `siso-price: ${e.stack ?? e}`);
  process.exitCode = e instanceof Fail ? e.code : 3;
});
