#!/usr/bin/env node
// Agency control plane v0: one engine, N tenants. Zero dependencies.
//
//   siso-clients check                          validate every manifest + engine-name lint
//   siso-clients status                         declarative fleet table
//   siso-clients release --ring 0,1,2 --dry [--payload file.json]
//                                               dry-run release gate (freeze, white-label, owner gate, touch walls)
//   siso-clients orphans                        fleet roster vs registry: unregistered houses, stale links
//   siso-clients room --client <slug|alias> --host <host>
//                                               G-E3 room gate: exit 0 allowed, 1 refused, 2 usage
//   Global: --root <dir>  (default: the checkout this script lives in; tests point it at a sandbox)
//
// RULE: this file names no tenant. Every edge case is a manifest field read from factory/clients/*.json and
// factory/clients/schema.json. `check` fails if any file matching bin/siso-clients* names a registered slug, org,
// alias, or a banned term from the schema. Do not add a per-tenant branch here; add a typed field and a generic gate.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = path.dirname(fileURLToPath(import.meta.url));

// ---------- args ----------
function parseArgs(argv) {
  const out = { _: [], flags: {} };
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (a.startsWith('--')) {
      const key = a.slice(2);
      const next = argv[i + 1];
      if (next !== undefined && !next.startsWith('--')) { out.flags[key] = next; i++; } else out.flags[key] = true;
    } else out._.push(a);
  }
  return out;
}

// ---------- tiny JSON-schema validator (the subset schema.json uses) ----------
function typeOf(v) {
  if (v === null) return 'null';
  if (Array.isArray(v)) return 'array';
  if (Number.isInteger(v)) return 'integer';
  return typeof v;
}
function typeOk(v, t) {
  const actual = typeOf(v);
  return actual === t || (t === 'number' && actual === 'integer');
}
export function validate(value, schema, at = '$') {
  const errs = [];
  if ('const' in schema && value !== schema.const) errs.push(`${at}: must be ${JSON.stringify(schema.const)}`);
  if (schema.type && !typeOk(value, schema.type)) {
    errs.push(`${at}: expected ${schema.type}, got ${typeOf(value)}`);
    return errs;
  }
  if (schema.enum && !schema.enum.includes(value)) errs.push(`${at}: ${JSON.stringify(value)} not in ${JSON.stringify(schema.enum)}`);
  if (typeof value === 'string') {
    if (schema.minLength !== undefined && value.length < schema.minLength) errs.push(`${at}: shorter than ${schema.minLength}`);
    if (schema.pattern && !new RegExp(schema.pattern, 'u').test(value)) errs.push(`${at}: ${JSON.stringify(value)} does not match ${schema.pattern}`);
  }
  if (typeof value === 'number' && schema.minimum !== undefined && value < schema.minimum) errs.push(`${at}: below ${schema.minimum}`);
  if (Array.isArray(value)) {
    if (schema.minItems !== undefined && value.length < schema.minItems) errs.push(`${at}: needs at least ${schema.minItems} item(s)`);
    if (schema.items) value.forEach((v, i) => errs.push(...validate(v, schema.items, `${at}[${i}]`)));
  }
  if (value && typeof value === 'object' && !Array.isArray(value)) {
    for (const k of schema.required || []) if (!(k in value)) errs.push(`${at}.${k}: required field missing`);
    const props = schema.properties || {};
    for (const [k, v] of Object.entries(value)) {
      if (k in props) errs.push(...validate(v, props[k], `${at}.${k}`));
      else if (schema.additionalProperties === false) errs.push(`${at}.${k}: unknown field`);
    }
  }
  return errs;
}

// ---------- glob ----------
export function globToRegex(glob) {
  let re = '';
  for (let i = 0; i < glob.length; i++) {
    const c = glob[i];
    if (c === '*') {
      if (glob[i + 1] === '*') { re += '.*'; i++; if (glob[i + 1] === '/') i++; } else re += '[^/]*';
    } else if (c === '?') re += '[^/]';
    else re += c.replace(/[.+^${}()|[\]\\]/g, '\\$&');
  }
  return new RegExp(`^${re}$`);
}
const globHit = (globs, p) => globs.some((g) => globToRegex(g).test(p));
const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

// ---------- registry ----------
function loadRegistry(root) {
  const dir = path.join(root, 'factory', 'clients');
  const out = { dir, schema: null, clients: [], errors: [] };
  const read = (f) => {
    try { return JSON.parse(fs.readFileSync(f, 'utf8')); } catch (e) { out.errors.push(`${path.relative(root, f)}: ${e.message}`); return null; }
  };
  out.schema = read(path.join(dir, 'schema.json'));
  const files = fs.existsSync(dir) ? fs.readdirSync(dir).filter((f) => f.endsWith('.json') && f !== 'schema.json').sort() : [];
  for (const f of files) {
    const data = read(path.join(dir, f));
    if (data) out.clients.push({ file: f, data });
  }
  return out;
}

const EMAIL = /[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}/;
const PHONE = /(?<![\w./-])\+?\d[\d ()-]{8,}\d(?![\w./-])/;
function strings(v, acc = []) {
  if (typeof v === 'string') acc.push(v);
  else if (Array.isArray(v)) v.forEach((x) => strings(x, acc));
  else if (v && typeof v === 'object') Object.values(v).forEach((x) => strings(x, acc));
  return acc;
}

function checkManifests(reg) {
  const errs = [...reg.errors];
  if (!reg.schema) { errs.push('schema.json missing or unreadable'); return errs; }
  if (!reg.clients.length) errs.push('no manifests in factory/clients/');
  const seen = { slug: new Map(), org: new Map(), alias: new Map() };
  const dup = (kind, key, file) => {
    const k = key.toLowerCase();
    if (seen[kind].has(k)) errs.push(`${file}: ${kind} "${key}" already used by ${seen[kind].get(k)}`);
    else seen[kind].set(k, file);
  };
  for (const { file, data } of reg.clients) {
    const e = validate(data, reg.schema, file);
    errs.push(...e);
    for (const s of strings(data)) {
      if (EMAIL.test(s)) errs.push(`${file}: an email address is not allowed in a manifest`);
      if (!/^\d{4}-\d{2}-\d{2}$/.test(s) && PHONE.test(s)) errs.push(`${file}: a phone-like number is not allowed in a manifest`);
    }
    if (e.length) continue;
    if (file !== `${data.slug}.json`) errs.push(`${file}: file name must be <slug>.json (slug is "${data.slug}")`);
    for (const r of [data.agentStackRepo, data.productRepo]) {
      const orgs = [data.org, ...(data.publicOrgs || [])]; // a house's own open-core org (publicOrgs) also counts
      if (!orgs.some((o) => r.toLowerCase().startsWith(`${o.toLowerCase()}/`))) errs.push(`${file}: repo ${r} is not under org ${data.org}`);
    }
    dup('slug', data.slug, file); dup('org', data.org, file);
    data.aliases.forEach((a) => dup('alias', a, file));
    for (const t of data.gates.brandTerms) {
      try { new RegExp(t, 'iu'); } catch (x) { errs.push(`${file}: gates.brandTerms ${JSON.stringify(t)} is not a regex (${x.message})`); }
    }
    if (data.gates.brandTerms.length && !data.gates.whiteLabelPaths.length) errs.push(`${file}: brandTerms set but whiteLabelPaths empty (the check would have no scope)`);
    errs.push(...sovereigntyErrors(file, data));
  }
  return errs;
}

// ---------- sovereignty gates: compute moves to the data's hosts, never data to compute ----------
// G-E1: a data.pdModel "local" client runs its owner and every room on a data.pdHosts host.
// G-E2: a data.pdModel "local" client names at least one data.pdHosts host (fails closed).
export function sovereigntyErrors(file, d) {
  if (d.data.pdModel !== 'local') return [];
  const errs = [];
  const hosts = new Set(d.data.pdHosts);
  if (!hosts.size) errs.push(`${file}: G-E2 data.pdModel is "local" but data.pdHosts is empty (no host may hold the data)`);
  if (!hosts.has(d.owner.runsOn)) errs.push(`${file}: G-E1 owner.runsOn ${d.owner.runsOn} is not in data.pdHosts`);
  for (const h of d.cockpit.roomsOn) {
    if (!hosts.has(h)) errs.push(`${file}: G-E1 cockpit.roomsOn host ${h} is not in data.pdHosts`);
  }
  return errs;
}
// G-E3: a room may target a client only on a host listed in its cockpit.roomsOn; an empty list sanctions no room.
export function roomGate(d, host) {
  const rooms = d.cockpit.roomsOn;
  if (!rooms.length) return `G-E3 ${d.slug}: cockpit.roomsOn is empty, so no room may target this client`;
  if (!rooms.includes(host)) return `G-E3 ${d.slug}: host ${host} is not in cockpit.roomsOn ${JSON.stringify(rooms)}`;
  return null;
}

// ---------- engine-name lint ----------
function engineFiles(root) {
  const dir = path.join(root, 'bin');
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir).filter((f) => f.startsWith('siso-clients')).sort().map((f) => path.join(dir, f))
    .filter((f) => fs.statSync(f).isFile());
}
export function engineLint(root, reg) {
  const errs = [];
  const files = engineFiles(root);
  if (!files.length) return ['engine lint: no engine files found under bin/siso-clients*'];
  const banned = new Set(reg.schema?.['x-engineLint']?.bannedTerms || []);
  if (!banned.size) errs.push('engine lint: schema.json has no x-engineLint.bannedTerms');
  for (const { data } of reg.clients) {
    for (const t of [data.slug, data.org, ...(data.aliases || [])]) if (typeof t === 'string' && t) banned.add(t);
  }
  const ownNames = files.map((f) => path.basename(f).replace(/\.[^.]+$/, '')).concat(files.map((f) => path.basename(f)))
    .sort((a, b) => b.length - a.length);
  const rxs = [...banned].map((t) => [t, new RegExp(`(?<![\\p{L}\\p{N}_])${escapeRe(t)}(?![\\p{L}\\p{N}_])`, 'iu')]);
  for (const f of files) {
    let text = fs.readFileSync(f, 'utf8');
    for (const n of ownNames) text = text.split(n).join(' ');
    text.split('\n').forEach((line, i) => {
      for (const [t, rx] of rxs) if (rx.test(line)) errs.push(`engine lint: ${path.relative(root, f)}:${i + 1} names registry term "${t}"`);
    });
  }
  return errs;
}

// ---------- verbs ----------
function cmdCheck(root) {
  const reg = loadRegistry(root);
  const errs = [...checkManifests(reg), ...(reg.schema ? engineLint(root, reg) : [])];
  if (errs.length) {
    console.log(`FAIL (${errs.length})`);
    errs.forEach((e) => console.log(`  - ${e}`));
    return 1;
  }
  console.log(`PASS ${reg.clients.length} manifest(s) valid; engine lint clean (${engineFiles(root).length} file(s))`);
  return 0;
}

function cmdStatus(root) {
  const reg = loadRegistry(root);
  const errs = checkManifests(reg);
  if (errs.length) { console.log('registry invalid, run: check'); errs.forEach((e) => console.log(`  - ${e}`)); return 1; }
  const rows = reg.clients.map((c) => c.data).sort((a, b) => a.ring - b.ring || a.slug.localeCompare(b.slug)).map((d) => [
    d.slug, String(d.ring), d.org,
    d.release.freeze.length ? d.release.freeze.map((f) => f.scope).join(',') : '-',
    d.contract.harvest ? 'yes' : 'no',
    d.gates.whiteLabelPaths.length ? `yes(${d.gates.whiteLabelPaths.length})` : '-',
  ]);
  const head = ['slug', 'ring', 'org', 'freeze', 'harvest', 'whiteLabel'];
  const w = head.map((h, i) => Math.max(h.length, ...rows.map((r) => r[i].length)));
  const fmt = (r) => r.map((c, i) => c.padEnd(w[i])).join(' | ').trimEnd();
  console.log(fmt(head));
  console.log(w.map((n) => '-'.repeat(n)).join('-+-'));
  rows.forEach((r) => console.log(fmt(r)));
  return 0;
}

function cmdRelease(root, flags) {
  if (!flags.dry) { console.log('release: v0 is dry-run only; pass --dry'); return 2; }
  if (typeof flags.ring !== 'string') { console.log('usage: release --ring <0|1|2>[,..] --dry [--payload file.json]'); return 2; }
  const rings = flags.ring.split(',').map((s) => Number(s.trim()));
  if (rings.some((r) => ![0, 1, 2].includes(r))) { console.log('release: ring must be 0, 1 or 2'); return 2; }
  const reg = loadRegistry(root);
  const bad = checkManifests(reg);
  if (bad.length) { console.log('registry invalid, run: check'); bad.forEach((e) => console.log(`  - ${e}`)); return 1; }
  let payload = { changes: [] };
  if (typeof flags.payload === 'string') {
    try { payload = JSON.parse(fs.readFileSync(flags.payload, 'utf8')); } catch (e) { console.log(`release: cannot read payload: ${e.message}`); return 2; }
    if (!Array.isArray(payload.changes)) { console.log('release: payload needs a "changes" array'); return 2; }
  }
  let blocked = 0, held = 0;
  for (const { data: d } of reg.clients.filter((c) => rings.includes(c.data.ring)).sort((a, b) => a.data.ring - b.data.ring)) {
    const blocks = [], holds = [];
    if (payload.machine && d.touch.neverMachines.includes(payload.machine)) blocks.push(`touch: machine ${payload.machine} is never touched`);
    if (payload.repo && d.touch.neverRepos.includes(payload.repo)) blocks.push(`touch: repo ${payload.repo} is never touched`);
    const brand = d.gates.brandTerms.map((t) => new RegExp(t, 'iu'));
    for (const ch of payload.changes) {
      const p = String(ch.path || '');
      for (const fz of d.release.freeze) {
        if (globHit(fz.paths, p)) blocks.push(`freeze ${fz.scope}: ${p} is frozen since ${fz.since} (lift: ${fz.liftedBy})`);
      }
      if (brand.length && globHit(d.gates.whiteLabelPaths, p)) {
        const hay = `${p}\n${ch.text ?? ''}`;
        for (const rx of brand) if (rx.test(hay)) blocks.push(`white-label: ${p} matches brand term ${rx.source}`);
      }
      if (String(ch.risk || '').toUpperCase() === 'HIGH' && d.release.highNeedsOwner) holds.push(`owner-gated: ${p || '(change)'} is HIGH`);
    }
    const state = blocks.length ? 'BLOCK' : holds.length ? 'HOLD' : 'PASS';
    console.log(`ring ${d.ring} ${d.slug}: ${state} (${payload.changes.length} change(s); soak ${d.release.soakHours}h, autoMergeLow ${d.release.autoMergeLow}, regressionPact ${d.gates.regressionPact})`);
    blocks.forEach((b) => console.log(`  BLOCK ${b}`));
    holds.forEach((h) => console.log(`  HOLD  ${h}`));
    if (blocks.length) blocked++; else if (holds.length) held++;
  }
  console.log(blocked ? `release dry-run: BLOCKED (${blocked} ring entry/entries)` : held ? `release dry-run: OK, ${held} waiting on owner` : 'release dry-run: OK');
  return blocked ? 1 : 0;
}

function cmdOrphans(root) {
  const reg = loadRegistry(root);
  const bad = checkManifests(reg);
  if (bad.length) { console.log('registry invalid, run: check'); bad.forEach((e) => console.log(`  - ${e}`)); return 1; }
  let fleet;
  try { fleet = JSON.parse(fs.readFileSync(path.join(root, 'factory', 'fleet.json'), 'utf8')); } catch (e) { console.log(`orphans: cannot read factory/fleet.json: ${e.message}`); return 1; }
  const names = new Set(reg.clients.flatMap((c) => [c.data.slug, ...c.data.aliases]).map((s) => s.toLowerCase()));
  const repos = new Set(reg.clients.map((c) => c.data.productRepo.toLowerCase()));
  const problems = [];
  const houses = new Set();
  (fleet.machines || []).forEach((m) => m.house && houses.add(m.house));
  (fleet.owners || []).forEach((o) => o.house && houses.add(o.house));
  Object.values(fleet.project_house || {}).forEach((h) => houses.add(h));
  for (const h of [...houses].sort()) if (!names.has(h.toLowerCase())) problems.push(`unregistered house in fleet.json: ${h}`);
  for (const o of fleet.owners || []) if (o.repo && !repos.has(o.repo.toLowerCase())) problems.push(`fleet owner repo not in registry: ${o.repo}`);
  const machines = new Set((fleet.machines || []).map((m) => m.name));
  const threads = new Set([...(fleet.owners || []), ...(fleet.leads || [])].map((x) => x.thread));
  for (const { data: d } of reg.clients) {
    if (!machines.has(d.owner.runsOn)) problems.push(`${d.slug}: owner.runsOn ${d.owner.runsOn} is not a fleet machine`);
    if (!threads.has(d.owner.thread)) problems.push(`${d.slug}: owner.thread is not a live owner or lead in fleet.json (stale link)`);
    if (!houses.size || ![...houses].some((h) => names.has(h.toLowerCase()) && [d.slug, ...d.aliases].map((s) => s.toLowerCase()).includes(h.toLowerCase()))) {
      problems.push(`${d.slug}: no fleet house points at this client`);
    }
  }
  if (problems.length) { console.log(`ORPHANS (${problems.length})`); problems.forEach((p) => console.log(`  - ${p}`)); return 1; }
  console.log(`PASS fleet.json and registry agree (${houses.size} house(s), ${reg.clients.length} client(s))`);
  return 0;
}

function cmdRoom(root, flags) {
  if (typeof flags.client !== 'string' || typeof flags.host !== 'string') { console.log('usage: room --client <slug|alias> --host <host>'); return 2; }
  const reg = loadRegistry(root);
  const bad = checkManifests(reg);
  if (bad.length) { console.log('registry invalid, run: check'); bad.forEach((e) => console.log(`  - ${e}`)); return 1; }
  const want = flags.client.toLowerCase();
  const hit = reg.clients.find((c) => [c.data.slug, ...c.data.aliases].some((n) => n.toLowerCase() === want));
  if (!hit) { console.log(`room: no registered client ${flags.client}`); return 1; }
  const refusal = roomGate(hit.data, flags.host);
  if (refusal) { console.log(`REFUSE ${refusal}`); return 1; }
  console.log(`ALLOW room for ${hit.data.slug} on ${flags.host}`);
  return 0;
}

// ---------- main ----------
if (import.meta.main) {
  const { _: [verb], flags } = parseArgs(process.argv.slice(2));
  const root = path.resolve(typeof flags.root === 'string' ? flags.root : path.join(HERE, '..'));
  const verbs = {
    check: () => cmdCheck(root),
    status: () => cmdStatus(root),
    release: () => cmdRelease(root, flags),
    orphans: () => cmdOrphans(root),
    room: () => cmdRoom(root, flags),
  };
  if (!verbs[verb]) {
    console.log('usage: siso-clients <check|status|release|orphans|room> [--root dir]\n  release --ring 0,1,2 --dry [--payload file.json]\n  room --client <slug|alias> --host <host>');
    process.exit(verb ? 2 : 0);
  }
  process.exit(verbs[verb]());
}
