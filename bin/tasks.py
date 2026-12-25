#!/usr/bin/env python3
"""Each lead's task record beside what its team is really doing: who has what, its state, the evidence. Read-only.

Usage: tasks.py [lead words] [--html out.html] [--check]
  bin/factory tasks                    every lead in factory/fleet.json `leads`, as lines
  bin/factory tasks <lead>             one lead
  bin/factory tasks --html page.html   the page, for T3 html_preview then html_render
  --check                              exit 1 for an empty roster or when a lead has no record, a stale one, team threads it doesn't list, or
                                       a stalled row; and (Agent OS v1, INV-04), with one plain line each, when the
                                       record's open rows are over lead-memory's RECORD_CAP, a doing row sits below
                                       a row that is not doing, or a row says running for a thread T3 says has ended

The owner, 3 Dec 2026: "writing down their task infrastructure so it's easy for the owner to track what they did without
having to go through their transcripts". A lead writes one file, its record (`record` in fleet.json): a Markdown
table with the columns Task, Who, Status and Evidence (`#` and `Updated` optional; laptop-bridge/TASKS.md is one). Who
names a thread by id or title, a helper by name, or `me`. This joins it with T3's live state, which no one writes:
  - each row's thread: running or idle, minutes quiet, the first line of its last report back
  - the lead's team: every thread it launched, delegated or sent a request to in the last 72 h (other leads, and a
    lead's earlier threads in its `previous` list, are peers, not team); one active in the last 24 h and not named in the record is UNLISTED (the lead lost track of it, or the
    record is behind)
  - flags: NO RECORD, STALE (the record is older than the newest thing the lead handed out), DONE WITHOUT EVIDENCE
    (a done row with no link, PR, number or check in its Evidence cell), STALLED (a doing row whose threads have all
    sat idle for 2 h, none with a delegated child still running, and whose Status names no time it next moves:
    `next <what> HH:MMZ` or `next <what> D Mon [HH:MMZ]`, overdue 30 min after that time). Friday review 4 Dec:
    stalled was 47 of 142 corrections in 7 days ("What are we waiting on? What agents are running on what"); the
    record should answer that before anyone asks (DECISIONS 129).
Reads T3's database in place, read-only (decision 19), and the record files. Writes nothing but the page you ask for.
"""
import html
import importlib.util
import json
import os
import re
import socket
import sys
from datetime import datetime as D, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location('pulse', os.path.join(HERE, 'pulse.py'))
pulse = importlib.util.module_from_spec(spec); spec.loader.exec_module(pulse)

WINDOW_H = 72
UNLISTED_H = 24   # a thread handed work and active in the last day must be in the record
STALL_MIN = 120   # a doing row whose threads all sat idle this long names when it next moves
OVERDUE_MIN = 30
MONTHS = 'Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec'
LEADS = []
THREAD_ID = re.compile(r'(mcp:launch:[0-9a-f]{20,}|thread:delegated-task:\S+?(?=[\s|)`,]|$)|'
                       r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})')
EVIDENCE = re.compile(r'(https?://|#\d+|\b[0-9a-f]{7,40}\b|\bPASS\b|\bexit 0\b|\d+ of \d+|`[^`]+`)', re.I)
# INV-04: what the lead-memory hook loads must fit its cap, doing rows first, and say nothing runs that has ended.
HOOK = os.path.expanduser('~/.siso/agent-hooks/0.1.0/hooks/lead-memory.mjs')
ENDED = {'completed', 'failed', 'interrupted', 'cancelled', 'canceled', 'stopped', 'error', 'errored'}
SAYS_RUNNING = re.compile(r'\brunning\b', re.I)                         # in Status, Who or Evidence
TASK_RUNNING = re.compile(r'\b(?:still|is|now) running\b|\brunning since\b', re.I)   # in the Task cell
REPORT = re.compile(r'^Delegated task \S+ \((.*?)\) in child thread (\S+) \[(\w+)\]:\s*', re.S)


def now():
    return D.now(timezone.utc)


def mins_since(iso):
    if not iso:
        return None
    try:
        return int((now() - D.fromisoformat(iso.replace('Z', '+00:00'))).total_seconds() // 60)
    except ValueError:
        return None


def parse_record(path):
    """Rows of every Markdown table that has Task and Who and Status (or State) columns."""
    try:
        text = open(path, encoding='utf-8').read()
    except OSError:
        return None
    rows, cols = [], None
    for line in text.splitlines():
        if not line.strip().startswith('|'):
            cols = None
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        if cols is None:
            low = [c.lower() for c in cells]
            if 'task' in low and 'who' in low and ('status' in low or 'state' in low):
                cols = low
            continue
        if set(''.join(cells)) <= set('-: '):
            continue
        row = dict(zip(cols, cells))
        if row.get('task', '').lower() == 'task':   # a second table's header with no blank line before it
            continue
        row['status'] = row.get('status', row.get('state', ''))
        rows.append(row)
    return rows


def next_at(status):
    """The latest time a row says it next moves: each 'next <what> HH:MMZ' or 'next <what> D Mon [HH:MMZ]' (a day with
    no time: its end; no day: today), every time after every 'next' counted. None when it names none."""
    found = []
    for m in re.finditer(r'\bnext\b([^;|]{0,100})', status or '', re.I):
        tail = m.group(1)
        for t in re.finditer(r'(?:\b(\d{1,2}) (' + MONTHS + r')[a-z]*\b[ ,]*)?(?:\b(\d{1,2}):(\d{2})(?::\d{2})?Z)?', tail, re.I):
            if not (t.group(2) or t.group(3)):
                continue
            when = at(t.group(1), t.group(2), t.group(3), t.group(4))
            if when:
                found.append(when)
    return max(found) if found else None


def at(d, mon, hh, mm):
    today = now().date()
    day = today
    if mon:
        m = MONTHS.lower().split('|').index(mon[:3].lower()) + 1
        candidates = []
        for y in (today.year - 1, today.year, today.year + 1):
            try:
                candidates.append(D(y, m, int(d)).date())
            except ValueError:
                pass
        if not candidates:
            return None
        day = min(candidates, key=lambda c: abs((c - today).days))
    hh, mm = (int(hh), int(mm)) if hh else (23, 59)
    if hh > 23 or mm > 59:
        return None
    return D(day.year, day.month, day.day, hh, mm, tzinfo=timezone.utc)


def this_machine(fleet, env=None, hostname=None):
    """Map current machine to a fleet.json machines[].name, or None when unknown (never skips when unknown)."""
    env = os.environ if env is None else env
    raw = (env.get('SISO_MACHINE') or env.get('TASKS_HOST') or '').strip().lower()
    machines = fleet.get('machines') or []
    names = {m.get('name', '').lower(): m.get('name') for m in machines if m.get('name')}
    if raw:
        return names.get(raw, raw)
    host = (hostname if hostname is not None else socket.gethostname()).split('.')[0].lower()
    slug = re.sub(r'[^a-z0-9]+', '-', host).strip('-')
    for m in machines:
        name = m.get('name', '')
        ssh = (m.get('ssh') or '').lower()
        if slug and (slug == name.lower() or (ssh and slug == ssh)):
            return name
    return None


def lead_machine(lead, fleet):
    """Machine owning a lead's record/T3 thread: explicit lead.machine, else matching owners[].machine, else first machine."""
    if lead.get('machine'):
        return lead['machine']
    for o in fleet.get('owners') or []:
        if o.get('thread') == lead.get('thread') and o.get('machine'):
            return o['machine']
    machines = fleet.get('machines') or []
    return machines[0].get('name') if machines else None


def linked_tables(path):
    """Find .md files linked from `path` inside the same workspace root that contain a Task/Who/Status Markdown table."""
    try:
        text = open(path, encoding='utf-8').read()
    except OSError:
        return []
    real_base = os.path.realpath(path)
    parts = real_base.split(os.sep)
    ws_idx = next((i for i, p in enumerate(parts) if p.endswith('_Workspace')), None)
    root = os.sep.join(parts[:ws_idx + 1]) if ws_idx is not None else os.path.dirname(real_base)
    found, seen = [], set()
    for target in re.findall(r'\]\(([^)]+\.md)\)|`([^`\s]+\.md)`', text):
        rel = (target[0] or target[1]).strip()
        if not rel or rel.startswith(('http://', 'https://')):
            continue
        cand = os.path.expanduser(rel)
        if not os.path.isabs(cand):
            cand = os.path.join(os.path.dirname(real_base), cand)
        cand_real = os.path.realpath(cand)
        if cand_real == real_base or cand_real in seen:
            continue
        if not (cand_real == root or cand_real.startswith(root + os.sep)):
            continue
        seen.add(cand_real)
        if parse_record(cand_real):
            found.append(cand_real)
    return found


def busy(db, s):
    """Running, or idle while a child it delegated in the last day still runs (its result will wake it)."""
    if s['run'] == 'running':
        return True
    since = (now() - timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%S')
    for (kid,) in db.execute("select thread_id from orchestration_v2_projection_threads where "
                             "json_extract(payload_json, '$.lineage.parentThreadId') = ? and updated_at > ?",
                             (s['id'], since)).fetchall():
        run = db.execute("select status from orchestration_v2_projection_runs where thread_id = ? order by ordinal desc "
                         "limit 1", (kid,)).fetchone()
        if run and run[0] == 'running':
            return True
    return False


def titled(db, who):
    """Open threads whose whole title (12 characters or more) is in a Who cell, the newest per title: a member the lead
    answered but never sent a request to is still named by its title."""
    low, seen, out = (who or '').lower(), set(), []
    for tid, title in db.execute("select thread_id, title from orchestration_v2_projection_threads where archived_at is "
                                 "null and thread_id not like 'thread:subagent:%' order by updated_at desc").fetchall():
        if title and len(title) >= 12 and title.lower() in low and title not in seen:
            seen.add(title)
            s = status(db, tid)
            if s:
                out.append(s)
    return out


def stalled(db, status, live, archived=()):
    """Why a doing row is stalled, or ''."""
    if not re.match(r'\s*\**doing', status or '', re.I):
        return ''
    nxt = next_at(status)
    if not live:
        if archived:
            return f"STALLED: owner thread archived ({archived[0]['title'][:40]})"
        if nxt is not None and now() - nxt > timedelta(minutes=OVERDUE_MIN):
            return f"STALLED: no live thread, its next {nxt:%d %b %H:%M}Z has passed"
        return ''
    if any(busy(db, s) for s in live) or any(s['quiet'] is None or s['quiet'] < STALL_MIN for s in live):
        return ''
    idle = min(s['quiet'] for s in live) // 60
    if nxt is None:
        return f'STALLED: idle {idle} h, no next time; restart it or write "next <what> HH:MMZ"'
    if now() - nxt > timedelta(minutes=OVERDUE_MIN):
        return f"STALLED: idle {idle} h, its next {nxt:%d %b %H:%M}Z has passed"
    return ''


def record_cap(hook=None):
    """RECORD_CAP as the installed lead-memory hook has it (6000 when the hook can't be read)."""
    try:
        m = re.search(r'const RECORD_CAP = (\d+)', open(hook or os.environ.get('SISO_LEAD_MEMORY_HOOK') or HOOK,
                                                         encoding='utf-8').read())
        return int(m.group(1)) if m else 6000
    except OSError:
        return 6000


def loaded_rows(text, combined):
    """The record text the hook loads before any cut: the part from '## Record' on when memory and record share a
    file, its headings and table lines, done and dropped rows left out (lead-memory.mjs recordBlock)."""
    if combined:
        parts = re.split(r'\n(?=##\s+Record\b)', text, maxsplit=1, flags=re.I)
        if len(parts) < 2:
            return ''
        text = parts[1]
    keep, status_idx = [], -1
    for line in text.split('\n'):
        if not line.strip().startswith('|'):
            status_idx = -1
            if line.startswith('#'):
                keep.append(line)
            continue
        cells = [c.strip() for c in line.strip().strip('|').split('|')]
        low = [c.lower() for c in cells]
        if 'task' in low and 'who' in low:
            status_idx = low.index('status') if 'status' in low else low.index('state') if 'state' in low else -1
            keep.append(line)
            continue
        if re.fullmatch(r'\|[\s:|-]+\|', line.strip()):
            keep.append(line)
            continue
        st = cells[status_idx].replace('*', '').strip() if 0 <= status_idx < len(cells) else ''
        if (re.match(r'(done|dropped)\b', st, re.I) if status_idx >= 0
                else re.search(r'\|\s*\**(done|dropped)\b', line, re.I)):
            continue
        keep.append(line)
    return '\n'.join(keep)


def is_doing(row):
    return bool(re.match(r'\s*\**doing\b', row.get('status', ''), re.I))


def thread_states(ids):
    """{thread id: T3 status} from `t3 thread list --json`, then `t3 thread show --json` for ids not in that project.
    TASKS_T3_THREADS names a JSON file of the list's shape instead (tests). An id T3 can't answer for is left out."""
    import subprocess
    fixture = os.environ.get('TASKS_T3_THREADS')
    if fixture:
        return {t.get('threadId'): t.get('status') for t in json.load(open(fixture, encoding='utf-8'))}
    states = {}
    try:
        out = subprocess.run(['t3', 'thread', 'list', '--json'], capture_output=True, text=True, timeout=30)
        states.update({t.get('threadId'): t.get('status') for t in json.loads(out.stdout or '[]')})
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    for tid in set(ids) - set(states):
        try:
            out = subprocess.run(['t3', 'thread', 'show', '--json', '--messages', '0', tid], capture_output=True,
                                 text=True, timeout=30)
            t = (json.loads(out.stdout or '{}').get('thread') or {})
            if t.get('status'):
                states[tid] = t['status']
        except (OSError, ValueError, subprocess.TimeoutExpired):
            pass
    return states


def record_checks(lead, path, rows, states=None):
    """INV-04 for one lead: a plain line per failure (over the cap, a doing row below one that is not, a row that says
    running for a thread that has ended). `states` maps thread id to T3 status; None reads T3 when a row needs it."""
    out = []
    name = lead.get('name', '?')
    try:
        text = open(path, encoding='utf-8').read()
    except (OSError, TypeError):
        return out
    memory = lead.get('memory') or []
    combined = path in [os.path.expanduser(m) for m in ([memory] if isinstance(memory, str) else memory)]
    cap = record_cap()
    size = len(loaded_rows(text, combined))
    if size > cap:
        out.append(f"{name}: the record's open rows are {size:,} characters, over lead-memory's RECORD_CAP {cap:,}; "
                   'move finished rows out or shorten them')
    live = [r for r in rows if not re.match(r'\s*\**(done|dropped)\b', r.get('status', ''), re.I)]
    first_other = next((i for i, r in enumerate(live) if not is_doing(r)), None)
    if first_other is not None:
        late = [r.get('#') or r.get('task', '')[:30] for r in live[first_other + 1:] if is_doing(r)]
        if late:
            above = live[first_other].get('#') or live[first_other].get('task', '')[:30]
            out.append(f"{name}: doing row{'s' if len(late) > 1 else ''} {', '.join(late)} "
                       f"sit{'' if len(late) > 1 else 's'} below row {above}, which is not doing; put open rows first")
    claims = []
    for r in live:
        says = SAYS_RUNNING.search(' '.join(r.get(k, '') for k in ('status', 'who', 'evidence'))) \
            or TASK_RUNNING.search(r.get('task', ''))
        ids = THREAD_ID.findall(' | '.join(str(v) for v in r.values()))
        if says and ids:
            claims.append((r, ids))
    if claims:
        if states is None:
            states = thread_states([i for _, ids in claims for i in ids])
        for r, ids in claims:
            for tid in ids:
                if (states.get(tid) or '').lower() in ENDED:
                    out.append(f"{name}: row {r.get('#') or r.get('task', '')[:30]} says running, but T3 says thread "
                               f"{tid} has {states[tid].lower()}")
    return out


def one_line(text, n=140):
    r = REPORT.match(text or '')
    if r:
        text = f'[{r.group(3)}] ' + text[r.end():]
    line = next((l.strip() for l in (text or '').splitlines() if l.strip()), '')
    return line if len(line) <= n else line[:n - 1] + '…'


def team(db, lead_tid, since):
    """Threads the lead handed work to: its delegated children and every thread it launched or sent a request to."""
    q = lambda sql, *a: db.execute(sql, a).fetchall()
    ids = {r[0] for r in q("select thread_id from orchestration_v2_projection_threads where "
                           "json_extract(payload_json, '$.lineage.parentThreadId') = ? and thread_id like "
                           "'thread:delegated-task:%' and updated_at > ?", lead_tid, since)}
    for tid, text in q("select thread_id, substr(json_extract(payload_json, '$.text'), 1, 200) from "
                       "orchestration_v2_projection_messages where role = 'user' and created_at > ? and "
                       "json_extract(payload_json, '$.senderThreadId') = ? and thread_id not like 'thread:subagent:%'",
                       since, lead_tid):
        if not re.match(r'^\s*\[from [^\]]+\] answer:', text or ''):
            ids.add(tid)
    ids.discard(lead_tid)
    return ids


def status(db, tid):
    q = lambda sql, *a: db.execute(sql, a).fetchall()
    t = q("select title, archived_at, updated_at from orchestration_v2_projection_threads where thread_id = ?", tid)
    if not t:
        return None
    run = q("select status from orchestration_v2_projection_runs where thread_id = ? order by ordinal desc limit 1",
            tid)
    last = q("select max(created_at) from orchestration_v2_projection_messages where thread_id = ?", tid)
    back = q("select json_extract(payload_json, '$.text') from orchestration_v2_projection_messages where role = 'user' "
             "and json_extract(payload_json, '$.delegatedCompletion') is not null and "
             "json_extract(payload_json, '$.text') like ? order by created_at desc limit 1", f'%in child thread {tid} %')
    said = q("select json_extract(payload_json, '$.text') from orchestration_v2_projection_messages where "
             "thread_id = ? and role = 'assistant' and streaming = 0 order by created_at desc limit 1", tid)
    return {'id': tid, 'title': t[0][0], 'archived': bool(t[0][1]), 'run': run[0][0] if run else 'never ran',
            'quiet': mins_since(last[0][0] if last else t[0][2]),
            'last': one_line(back[0][0]) if back else one_line(said[0][0] if said else '')}


def read_lead(db, lead, leads=None):
    since = (now() - timedelta(hours=WINDOW_H)).strftime('%Y-%m-%dT%H:%M:%S')
    path = os.path.expanduser(lead.get('record') or '')
    rows = parse_record(path) if path else None
    out = {'name': lead['name'], 'thread': lead['thread'], 'record': path, 'rows': [], 'unlisted': [], 'flags': [],
           'problems': []}
    if rows is None:
        out['flags'].append('NO RECORD' + (f' at {path}' if path else ' path in fleet.json'))
        rows = []
    elif not rows:
        linked = linked_tables(path) if path else []
        hint = f' (its table is in {linked[0]}: point fleet.json record there)' if linked else ''
        out['flags'].append(f'EMPTY RECORD at {path}{hint}')
    # A lead that moved threads keeps its earlier ids in `previous`: their team is still this lead's team, and the
    # earlier threads themselves are peers, not team.
    own = [lead['thread'], *lead.get('previous', [])]
    members = {tid: status(db, tid) for t in own for tid in team(db, t, since)}
    peer_roster = LEADS if leads is None else leads
    peers = {t for L in peer_roster for t in (L['thread'], *L.get('previous', []))}   # another lead's work is a peer's
    members = {k: v for k, v in members.items() if v and not v['archived'] and k not in peers}
    named = set()
    for row in rows:
        who = row.get('who', '')
        ids = THREAD_ID.findall(who)
        resolved = [members.get(i) or status(db, i) for i in ids]
        resolved = [s for s in resolved if s]
        archived = [s for s in resolved if s.get('archived')]
        live = [s for s in resolved if not s.get('archived')]
        if not live and not archived:   # a title in the Who cell
            live = [s for s in members.values() if s['title'] and s['title'].lower() in who.lower()] or titled(db, who)
        named.update(s['id'] for s in live)
        flag = ''
        if re.match(r'\s*\**done', row['status'], re.I) and not EVIDENCE.search(row.get('evidence', '') +
                                                                                   (row.get('task', '') if 'evidence' not in row else '')):
            flag = 'DONE WITHOUT EVIDENCE'
        flag = flag or stalled(db, row['status'], live, archived)
        out['rows'].append({'n': row.get('#', ''), 'task': row.get('task', ''), 'who': who,
                            'status': row['status'], 'evidence': row.get('evidence', ''), 'live': live, 'flag': flag})
    out['problems'] = record_checks(lead, path, rows) if rows else []
    if out['problems']:
        out['flags'].append(f"{len(out['problems'])} RECORD CHECK")
    # A job that completed told its parent through T3 and needs no row; one still going, or one that stopped any
    # other way, does (5 Dec: 22 finished jobs kept this check red all day, so nobody read it).
    out['unlisted'] = sorted((s for k, s in members.items() if k not in named and (s['run'] == 'running' or (
        s['run'] != 'completed' and s['quiet'] is not None and s['quiet'] < UNLISTED_H * 60))), key=lambda s: s['quiet'] or 0)
    if out['unlisted']:
        running = sum(1 for s in out['unlisted'] if s.get('run') == 'running')
        ended = len(out['unlisted']) - running
        out['flags'].append(f"{len(out['unlisted'])} UNLISTED ({running} running, {ended} interrupted/failed)")
    for kind in ('DONE WITHOUT EVIDENCE', 'STALLED'):
        n = sum(1 for r in out['rows'] if r['flag'].startswith(kind))
        if n:
            out['flags'].append(f'{n} {kind}')
    if rows and os.path.exists(path) and members:
        newest = min(s['quiet'] for s in members.values() if s['quiet'] is not None)
        age = int((now().timestamp() - os.path.getmtime(path)) // 60)
        if age > 24 * 60 and newest < 6 * 60:
            out['flags'].append(f'STALE (record {age // 60} h old, team active {newest} min ago)')
    return out


def live_txt(s):
    q = f"{s['quiet']} min" if s['quiet'] is not None and s['quiet'] < 120 else (
        f"{s['quiet'] // 60} h" if s['quiet'] is not None else '?')
    return f"{s['run']}, quiet {q}"


def lines(leads):
    for L in leads:
        print(f"== {L['name']}  {'  '.join(L['flags']) or 'ok'}")
        for r in L['rows']:
            live = '; '.join(f"{s['title'][:30]}: {live_txt(s)}" for s in r['live'])
            print(f"  {r['n']:>3} {r['status'][:14]:<14} {re.sub(r'[*`]', '', r['task'])[:60]:<60} {live}"
                  + (f"  !! {r['flag']}" if r['flag'] else ''))
        for s in L['unlisted']:
            print(f"  UNLISTED {s['title'][:50]:<50} {live_txt(s)}  {s['last'][:70]}")


PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Lead task records</title>
<style>
:root {{ --l: var(--border, #8884); --mu: var(--muted-foreground, #888); --r: var(--radius, 8px); }}
body {{ font-family: var(--font-sans, system-ui, sans-serif); font-size: 14px; line-height: 1.45; margin: 0; padding: 16px; }}
h1 {{ font-size: 18px; margin: 0 0 4px; }} h2 {{ font-size: 15px; margin: 22px 0 6px; }}
.sub {{ color: var(--mu); margin: 0 0 8px; }} .flag {{ color: var(--destructive, #dc2626); font-weight: 600; }}
.ok {{ color: var(--success, #16a34a); font-weight: 600; }}
table {{ border-collapse: collapse; width: 100%; table-layout: fixed; }}
td, th {{ border-bottom: 1px solid var(--l); padding: 5px 8px 5px 0; text-align: left; vertical-align: top; overflow-wrap: anywhere; }}
th {{ color: var(--mu); font-size: 12px; font-weight: 600; }}
.mu {{ color: var(--mu); font-size: 12.5px; }}
@media (max-width: 640px) {{ table, tbody, tr, td {{ display: block; width: auto; }} thead {{ display: none; }} tr {{ border-bottom: 1px solid var(--l); padding: 6px 0; }} td {{ border: 0; }} }}
</style>
<h1>Lead task records</h1>
<p class="sub">Each lead's own record (Task, Who, Status, Evidence) beside T3's live state of the threads it handed work to in the last {window} h. Read {at}Z.</p>
{body}
"""


def page(leads):
    e = html.escape
    parts = []
    for L in leads:
        fl = ''.join(f' <span class="flag">{e(f)}</span>' for f in L['flags']) or ' <span class="ok">record matches the team</span>'
        parts.append(f"<h2>{e(L['name'])}{fl}</h2><p class=\"mu\">{e(L['record'] or 'no record path')}</p>")
        trs = []
        for r in L['rows']:
            live = '<br>'.join(f"{e(s['title'])}: {e(live_txt(s))}<br><span class=\"mu\">{e(s['last'])}</span>"
                               for s in r['live'])
            trs.append(f"<tr><td>{e(r['n'])}</td><td>{e(re.sub(r'[*`]', '', r['task'])[:400])}</td><td>{e(r['status'])}"
                       + (f"<br><span class=\"flag\">{e(r['flag'])}</span>" if r['flag'] else '')
                       + f"</td><td>{e(r['evidence'][:300])}</td><td>{live or '<span class=mu>' + e(r['who'][:80]) + '</span>'}</td></tr>")
        for s in L['unlisted']:
            trs.append(f"<tr><td></td><td><span class=\"flag\">UNLISTED</span> {e(s['title'])}</td><td>{e(live_txt(s))}</td>"
                       f"<td></td><td class=\"mu\">{e(s['last'])}</td></tr>")
        if trs:
            parts.append('<table><colgroup><col style="width:36px"><col style="width:34%"><col style="width:14%">'
                         '<col style="width:20%"><col></colgroup><thead><tr><th>#</th><th>Task</th><th>Status</th>'
                         '<th>Evidence</th><th>Who, live</th></tr></thead><tbody>' + ''.join(trs) + '</tbody></table>')
    return PAGE.format(window=WINDOW_H, at=now().strftime('%d %b %H:%M'), body=''.join(parts))


def main(argv):
    with open(os.path.join(ROOT, 'factory', 'fleet.json'), encoding='utf-8') as source:
        fleet = json.load(source)
    leads = fleet.get('leads', [])
    if '--check' in argv and not leads:
        print('FAIL: no leads configured in factory/fleet.json')
        return 1
    LEADS.clear()
    LEADS.extend(leads)
    host_override = argv[argv.index('--host') + 1] if '--host' in argv and argv.index('--host') + 1 < len(argv) else None
    all_hosts = '--all-hosts' in argv
    skip_vals = set()
    for flag in ('--html', '--host'):
        if flag in argv and argv.index(flag) + 1 < len(argv):
            skip_vals.add(argv[argv.index(flag) + 1])
    words = [a for a in argv if not a.startswith('--') and a not in skip_vals and not a.endswith('.html')]
    if words:
        leads = [L for L in leads if ' '.join(words).lower() in L['name'].lower()]
        if not leads:   # a check of nobody is not a PASS (Atlas read 'agent-system' as one, 4 Dec 12:2xZ)
            print(f"FAIL: no lead named like '{' '.join(words)}'; leads: " +
                  ', '.join(L['name'] for L in fleet.get('leads', [])))
            return 1
    host = host_override or this_machine(fleet)
    checked_leads, skipped = [], []
    for L in leads:
        m = lead_machine(L, fleet)
        if not all_hosts and host and m and m != host:
            skipped.append((L, m))
        else:
            checked_leads.append(L)
    db = pulse.connect()
    data = [read_lead(db, L, leads=LEADS) for L in checked_leads]
    if '--json' in argv:
        summary = [{
            'name': L['name'], 'flags': L['flags'], 'stalled': sum(1 for r in L['rows'] if r['flag'].startswith('STALLED')),
            'done_without_evidence': sum(1 for r in L['rows'] if r['flag'] == 'DONE WITHOUT EVIDENCE'),
            'unlisted_running': sum(1 for s in L['unlisted'] if s.get('run') == 'running'),
            'unlisted_ended': sum(1 for s in L['unlisted'] if s.get('run') != 'running'),
        } for L in data]
        print(json.dumps({'host': host, 'leads': summary, 'skipped': [{'name': L['name'], 'machine': m} for L, m in skipped]}, indent=2))
    elif '--html' in argv:
        out = argv[argv.index('--html') + 1]
        open(out, 'w', encoding='utf-8').write(page(data))
        print(f"{out}: {len(data)} leads, " + '; '.join(f"{L['name']}: {', '.join(L['flags']) or 'ok'}" for L in data))
    else:
        lines(data)
        for L, m in skipped:
            print(f"== {L['name']}  SKIP: lives on {m}, not checked on {host}")
    if '--check' in argv:
        if not data and skipped:
            where = ', '.join(sorted({m for _, m in skipped}))
            print(f'UNKNOWN: 0 of {len(skipped)} leads live on {host}; run on {where}')
            return 2
        bad = [L for L in data if L['flags']]
        for L in data:
            for line in L.get('problems', []):
                print(f'FAIL: {line}')
        print('PASS' if not bad else f'FAIL: {len(bad)} of {len(data)} leads flagged')
        return 1 if bad else 0
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
