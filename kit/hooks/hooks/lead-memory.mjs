#!/usr/bin/env node
// lead-memory: SessionStart hook (matcher startup|resume|clear|compact: a resume is how T3 hands a thread to another seat).
// Fires ONLY for standing leads in fleet.json and standing team members in house team tables (ad-hoc chats pay 0 tokens):
// injects their workspace OBJECTIVES.md, owner.md pointer, memory, and open task rows (doing first).
// A lead with `skipObjectives: true` in fleet.json never gets the house OBJECTIVES.md (its compact charter replaces it);
// a lead with `wakeHeaderCmd` (string, run by /bin/sh, or argv array) gets that command's stdout first, as a live header.
// `--agy` (Antigravity SessionStart and PreInvocation): output is strictly {"injectSteps":[...]} or {}. PreInvocation
// re-injects nothing mid-turn (invocationNum > 0); the full bundle comes on a new or compacted conversation, and every
// other turn gets only a fresh wake header. Per-conversation state: artifact scratch dir, else ~/.siso/lead-memory-agy.
import { spawnSync } from 'node:child_process';
import { existsSync, readFileSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { additionalContext, ownerName, readPayload, safeId, stateRoot, teamMembers, writeJsonAtomic } from './lib/common.mjs';

// 10 KB each (SA-19): one house's OBJECTIVES.md is 13.5 KB and another's memory file ran past 7 KB, so the old 5000/7000 cut
// walls and decisions mid-sentence and said nothing about what went. Past the cap the cut is at a `##` heading and the
// notice lists every dropped heading (cutAtSection).
const OBJECTIVES_CAP = 10000;
const MEMORY_CAP = 10000;
const RECORD_CAP = 6000;
const WAKE_CAP = 3072; // bytes of wakeHeaderCmd output, UTF-8
const WAKE_TIMEOUT_MS = 2000;

const isAgy = process.argv.includes('--agy');
const payload = (await readPayload()) || {};
const isPreInvocation = payload.hookEventName === 'PreInvocation' || 'invocationNum' in payload;
let source = payload.source || payload.trigger || 'startup';
const home = homedir();
const expand = (p) => (typeof p === 'string' ? p.replace(/^~(?=\/|$)/, home) : null);

const housesFile = new URL('./lib/houses.mjs', import.meta.url);
const houses = existsSync(housesFile) ? await import(housesFile.href) : null;

// A file within `cap` loads whole. Past it, it is cut between sections (a section starts at a `## ` heading outside a
// code fence), never mid-sentence: the sections that fit stay, and the notice names every `##` heading that went, so no
// lead is blind to a dropped wall or decision. Only when not even the first `##` section fits is the cut at the last line
// break before the cap, and the notice says so.
function cutAtSection(text, cap) {
  if (text.length <= cap) return text;
  const lines = text.split('\n');
  const starts = []; // line index where each section begins; the first is the preamble (line 0)
  let fence = false;
  lines.forEach((line, i) => {
    if (/^\s*(```|~~~)/.test(line)) fence = !fence;
    else if (!fence && /^## /.test(line)) starts.push(i);
  });
  const bounds = [0, ...starts.filter((i) => i > 0)];
  const heading = (i) => lines[i].replace(/^##\s+/, '').trim();
  const sizeTo = (n) => lines.slice(0, n).join('\n').length;
  let keepTo = 0; // lines kept: the end of the last section that fits
  for (let b = 1; b <= bounds.length; b += 1) {
    const end = b < bounds.length ? bounds[b] : lines.length;
    if (sizeTo(end) > cap) break;
    keepTo = end;
  }
  const dropped = bounds.filter((i) => i >= keepTo && i > 0).map(heading);
  if (keepTo <= (bounds[1] ?? lines.length)) {
    // not even the first `##` section fits (only the title block, or nothing, would stay): cut at the last line break before the cap
    let n = lines.length;
    while (n > 1 && sizeTo(n) > cap) n -= 1;
    const cutIn = bounds.filter((i) => i < n && i > 0).map(heading).pop();
    const gone = bounds.filter((i) => i >= n && i > 0).map(heading);
    return `${lines.slice(0, n).join('\n')}\n… (cut at a line break${cutIn ? ` inside "${cutIn}"` : ''}; dropped sections: ${gone.join('; ') || 'none, the rest of this one'} — open file for the rest)`;
  }
  return `${lines.slice(0, keepTo).join('\n').trimEnd()}\n… (cut at section boundary; dropped sections: ${dropped.join('; ')} — open file for the rest)`;
}

function read(path, cap) {
  try {
    const text = readFileSync(path, 'utf8');
    const age = Math.round((Date.now() - statSync(path).mtimeMs) / 60000);
    const when = age < 120 ? `${age} min ago` : `${Math.round(age / 60)} h ago`;
    return { text: cutAtSection(text, cap), when };
  } catch {
    return null;
  }
}

// Only the record's open rows: a done/dropped row is history, and the table can run to hundreds of lines.
// Rows whose state is `doing` come first in each table, each row is capped at ROW_CAP (its longest cell is shortened,
// so Status and Evidence survive), and when the block is still over RECORD_CAP the rows that are not `doing` are cut
// from the end first, with a line that says how many went (5 Dec: the cut took the live plan, the newest row, first).
const ROW_CAP = 400; // 14 rows of 400 plus the table's header fit under RECORD_CAP 6000

function cellsOf(line) {
  return line.trim().replace(/^\||\|$/g, '').split('|').map((c) => c.trim());
}

function capRow(line) {
  if (line.length <= ROW_CAP) return line;
  const cells = cellsOf(line);
  const join = () => `| ${cells.join(' | ')} |`;
  let out = join();
  while (out.length > ROW_CAP) {
    let longest = 0;
    cells.forEach((c, i) => { if (c.length > cells[longest].length) longest = i; });
    const keep = cells[longest].length - (out.length - ROW_CAP) - 1;
    if (keep < 20) return `${out.slice(0, ROW_CAP - 1)}…`;
    cells[longest] = `${cells[longest].slice(0, keep).trimEnd()}…`;
    out = join();
  }
  return out;
}

function recordBlock(text, cap = RECORD_CAP) {
  const items = []; // { line, row: bool, doing: bool, table: n }
  let statusIdx = -1;
  let inTable = false;
  let table = 0;
  let pending = [];
  const flush = () => {
    items.push(...pending.filter((r) => r.doing), ...pending.filter((r) => !r.doing));
    pending = [];
  };
  for (const line of text.split('\n')) {
    if (!line.trim().startsWith('|')) {
      flush();
      statusIdx = -1;
      inTable = false;
      if (/^#/.test(line)) items.push({ line, row: false });
      continue;
    }
    const cells = cellsOf(line);
    const low = cells.map((c) => c.toLowerCase());
    if (low.includes('task') && low.includes('who')) {
      flush();
      statusIdx = low.indexOf('status') >= 0 ? low.indexOf('status') : low.indexOf('state');
      inTable = true;
      table += 1;
      items.push({ line, row: false });
      continue;
    }
    if (/^\|[\s:|-]+\|$/.test(line.trim())) { items.push({ line, row: false }); continue; }
    const st = statusIdx >= 0 ? (cells[statusIdx] || '').replace(/\*/g, '').trim() : '';
    if (statusIdx >= 0 ? /^(done|dropped)\b/i.test(st) : /\|\s*\**(done|dropped)\b/i.test(line)) continue;
    const doing = statusIdx >= 0 ? /^doing\b/i.test(st) : /\|\s*\**doing\b/i.test(line);
    const row = { line: capRow(line), row: true, doing, table: inTable ? table : 0 };
    if (inTable) pending.push(row); else items.push(row);
  }
  flush();
  const size = () => items.reduce((n, it) => n + it.line.length + 1, 0) - 1;
  let cutClosed = 0;
  let cutOpen = 0;
  for (const doing of [false, true]) {
    for (let i = items.length - 1; i >= 0 && size() > cap; i -= 1) {
      if (items[i].row && items[i].doing === doing) {
        items.splice(i, 1);
        if (doing) cutOpen += 1; else cutClosed += 1;
      }
    }
  }
  let out = items.map((it) => it.line).join('\n');
  if (cutClosed || cutOpen) {
    const what = [cutClosed && `${cutClosed} row${cutClosed === 1 ? '' : 's'} not doing`,
      cutOpen && `${cutOpen} doing row${cutOpen === 1 ? '' : 's'}`].filter(Boolean).join(' and ');
    out += `\n… (${what} cut from the end to stay under ${cap} characters; open the file for them)`;
  }
  return out;
}

// Find OBJECTIVES.md: explicit override, walk up from payload.cwd (stopping before $HOME), or optional house table.
function objectivesPath(cwd, leadHouse) {
  const override = expand(process.env.SISO_OBJECTIVES_FILE);
  if (override) return existsSync(override) ? override : null;
  if (typeof cwd === 'string' && cwd.trim()) {
    let dir = resolve(cwd);
    const homeResolved = resolve(home);
    for (let depth = 0; depth < 12 && dir && dir !== homeResolved && dir !== dirname(dir); depth += 1) {
      const candidate = join(dir, 'OBJECTIVES.md');
      if (existsSync(candidate)) return candidate;
      dir = dirname(dir);
    }
    for (const [pattern, rel] of houses?.objectives?.byPath || []) {
      const candidate = join(home, rel);
      if (pattern.test(resolve(cwd)) && existsSync(candidate)) return candidate;
    }
  }
  if (leadHouse) {
    for (const [pattern, rel] of houses?.objectives?.byHouse || []) {
      const candidate = join(home, rel);
      if (pattern.test(leadHouse) && existsSync(candidate)) return candidate;
    }
  }
  return null;
}

// Runs the lead's wake header command: 2 s, no stdin, fail-open (a missing binary, non-zero exit, timeout or empty
// output gives null), stdout capped at WAKE_CAP UTF-8 bytes and never cut inside a character.
function wakeHeader(cmd, cwd) {
  const argv = typeof cmd === 'string' && cmd.trim() ? ['/bin/sh', '-c', cmd]
    : Array.isArray(cmd) && cmd.length && cmd.every((a) => typeof a === 'string') && cmd[0].trim() ? [expand(cmd[0]), ...cmd.slice(1)]
      : null;
  if (!argv) return null;
  try {
    const dir = typeof cwd === 'string' && cwd && existsSync(cwd) ? cwd : home;
    const run = spawnSync(argv[0], argv.slice(1), {
      cwd: dir, env: { ...process.env, PATH: `${join(home, '.local', 'bin')}:${process.env.PATH || ''}` }, stdio: ['ignore', 'pipe', 'ignore'], timeout: WAKE_TIMEOUT_MS, killSignal: 'SIGKILL', maxBuffer: 1 << 20
    });
    if (run.error || run.status !== 0 || !run.stdout) return null;
    let bytes = Buffer.from(run.stdout.toString('utf8').trim(), 'utf8');
    if (!bytes.length) return null;
    if (bytes.length > WAKE_CAP) {
      let end = WAKE_CAP - 3; // room for the ellipsis
      while (end > 0 && (bytes[end] & 0xc0) === 0x80) end -= 1;
      bytes = Buffer.concat([bytes.subarray(0, end), Buffer.from('…', 'utf8')]);
    }
    return bytes.toString('utf8');
  } catch {
    return null;
  }
}

function readJson(path) {
  try { return JSON.parse(readFileSync(path, 'utf8')); } catch { return null; }
}

function emitAgy(text) {
  process.stdout.write(JSON.stringify(text ? { injectSteps: [{ systemMessage: { systemMessage: text } }] } : {}));
}

function finish(text) {
  if (isAgy) emitAgy(text);
  else if (text) additionalContext('SessionStart', text);
}

function main() {
  // Mid-turn (after a tool call) Antigravity fires PreInvocation again: never re-inject there.
  if (isAgy && isPreInvocation && Number(payload.invocationNum) > 0) return finish(null);

  const threadId = process.env.T3CODE_THREAD_ID || '';
  let lead = null;
  let member = null;
  if (threadId) {
    try {
      const registry = expand(process.env.SISO_LEADS_FILE) || join(home, 'Projects', 'siso-os', 'factory', 'fleet.json');
      lead = (JSON.parse(readFileSync(registry, 'utf8')).leads || []).find((l) => l && l.thread === threadId) || null;
    } catch { lead = null; }
    if (!lead) member = teamMembers().find((m) => m.thread === threadId) || null;
  }
  // Ad-hoc chats: nothing at all (0 tokens).
  if (!lead && !member) return finish(null);

  const wake = () => {
    const out = lead?.wakeHeaderCmd ? wakeHeader(lead.wakeHeaderCmd, payload.cwd) : null;
    return out ? `## Live Wake Header\n${out}` : null;
  };

  if (isAgy) {
    // Full bundle on SessionStart, a new conversation, a reset (0 steps) or a compaction (fewer steps than last turn);
    // any other turn gets the wake header alone: fresh live state without the static charter again.
    const conversationId = String(payload.conversationId || threadId);
    const statePath = payload.artifactDirectoryPath ? join(String(payload.artifactDirectoryPath), 'scratch', '.lead-memory-state.json')
      : join(stateRoot(), 'lead-memory-agy', `${safeId(conversationId)}.json`);
    const prior = readJson(statePath);
    const steps = Number(payload.initialNumSteps);
    const priorSteps = Number(prior?.lastInitialNumSteps);
    let full = true;
    if (!isPreInvocation) source = payload.source || 'startup';
    else if (prior?.conversationId !== conversationId) source = 'first turn';
    else if (steps === 0) source = 'reset';
    else if (steps < priorSteps) source = 'compact';
    else full = false;
    try {
      writeJsonAtomic(statePath, { conversationId, lastInitialNumSteps: Number.isFinite(steps) ? steps : (Number.isFinite(priorSteps) ? priorSteps : 0),
        lastFullInjectAtMs: full ? Date.now() : (prior?.lastFullInjectAtMs ?? null) });
    } catch { /* state is best effort: fail open */ }
    if (!full) return finish(wake());
  }

  return finish(bundle(lead, member, threadId, wake()));
}

function bundle(lead, member, threadId, wakeText) {
  const parts = [];
  if (wakeText) parts.push(wakeText);
  // A lead on its compact charter sets skipObjectives: the house OBJECTIVES.md is quarantined and never re-injected.
  const objFile = lead?.skipObjectives === true ? null : objectivesPath(payload.cwd, lead?.house);
  if (objFile) {
    const got = read(objFile, OBJECTIVES_CAP);
    if (got) parts.push(`## House Objectives: ${objFile} (written ${got.when}, hook lead-memory on ${source})\n${got.text}`);
  }
  if (lead) {
    parts.push(
      `You are ${lead.name}, a standing lead (hook lead-memory, on ${source}). Follow ~/.siso/agent-stack/profile/owner.md. `
      + 'Your memory is in files, not this context: read them below, carry on from your record\'s open rows, and keep both '
      + 'current as work moves (who has what, its state, the evidence), so your house lead and you read the record instead '
      + 'of transcripts. `bin/factory tasks` in ~/Projects/siso-os shows your record beside what your team is really doing.'
    );
    const record = expand(lead.record);
    for (const path of [].concat(lead.memory || []).map(expand).filter(Boolean)) {
      if (record && path === record) {
        const raw = existsSync(path) && read(path, 1e6);
        if (raw) {
          const [headPart, recPart] = raw.text.split(/\n(?=##\s+Record\b)/i);
          const headTrim = cutAtSection(headPart, MEMORY_CAP);
          parts.push(`## Memory: ${path} (written ${raw.when})\n${headTrim}`);
          if (recPart) {
            parts.push(`## Task record: ${path} (written ${raw.when}), open rows, doing first\n${recordBlock(recPart)}`);
          }
        } else {
          parts.push(`## Memory: ${path} is missing. Write it now: your goal in ${ownerName()}'s words, standing rulings, where your work lives.`);
        }
        continue;
      }
      const got = existsSync(path) && read(path, MEMORY_CAP);
      parts.push(got ? `## Memory: ${path} (written ${got.when})\n${got.text}` : `## Memory: ${path} is missing. Write it now: your goal in ${ownerName()}'s words, standing rulings, where your work lives.`);
    }
    if (record && ![].concat(lead.memory || []).map(expand).includes(record)) {
      const got = existsSync(record) && read(record, 1e6);
      if (got) {
        parts.push(`## Task record: ${record} (written ${got.when}), open rows, doing first\n${recordBlock(got.text)}`);
      } else {
        parts.push(`## Task record: ${record} is missing. Write it now: a Markdown table | # | Task | Who | Status | Evidence | Updated |, one row per piece of work you or your team hold.`);
      }
    }
  } else if (member) {
    const members = teamMembers();
    const head = members.find((m) => m.file === member.file && /\(lead\)/i.test(m.persona));
    parts.push(`You are ${member.persona}, a standing member of the team in ${member.file} (hook lead-memory, on ${source}). `
      + 'Follow ~/.siso/agent-stack/profile/owner.md. '
      + `Your domain: ${member.domain || '(see the table)'}.${head && head.thread !== threadId ? ` Your lead: ${head.thread}.` : ''} `
      + 'Your memory is your record, not this context: carry on from its open work and keep it current (state, evidence). '
      + `Only ${ownerName()} settles a member.`);
    const got = member.record && existsSync(member.record) && read(member.record, MEMORY_CAP);
    parts.push(got ? `## Record: ${member.record} (written ${got.when})\n${got.text}`
      : `## Record: ${member.record || '(none named in the team table)'} is missing. Write it now: your goal in ${ownerName()}'s words, your open work as a table | # | Task | Who | Status | Evidence | Updated |.`);
  }
  return parts.length ? parts.join('\n\n') : null;
}

try {
  main();
} catch {
  // fail open: never block a session start or a turn
  if (isAgy) process.stdout.write('{}');
}
