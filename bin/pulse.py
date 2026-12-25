#!/usr/bin/env python3
"""Is every lane and standing owner thread working, or waiting, and on what. Read-only, about a second.

Usage: pulse.py [--json]      one line per thread
       pulse.py --stopped     only the lanes that stopped while their `Next` is something they can do (exit 1 if any)
One line per thread: working or idle, minutes since it last did something, what it is waiting on and for how long
(a shell command, a subagent, a question to the owner), and its open PRs with their checks. A thread waiting over 15
minutes on one thing is flagged with "!!".

A lane has STOPPED when its thread has no run going, has done nothing for STOPPED_MIN minutes, its lane file isn't
closed, and its `Next:` line is work it can do. `Next: none` or a Next that starts "wait" means its only open items
are `Needs:` lines, and that lane is left alone.

Reads T3's database (in ~/.t3/userdata) in place, read-only (decision 19): a WAL-mode reader never blocks
T3's writes, and every query here is an indexed lookup.
Threads: every Owner link in factory/lanes/*.md, plus the standing owners in factory/fleet.json's `owners`, by thread
id (a word like "owner" in a title makes nothing an owner: 2 Dec, five dead threads and one job read as owners).

A lane whose Owner link names another machine's T3 environment (`t3-thread://v2/<env>/<thread>`) is read on that
machine: the same queries, through `ssh <host> sqlite3 -readonly -json`, bounded at 20 s (REMOTE). A machine that
can't be reached reads "unreachable", never "stopped", so nothing restarts a lane nobody could see.
"""
import glob, json, os, re, sqlite3, subprocess, sys
from datetime import datetime as D, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = Path.home() / '.t3/userdata'
# state.sqlite, or statev<N>.sqlite after a schema change: the newest one
DB = str(max([*DATA.glob('state.sqlite'), *DATA.glob('statev[0-9].sqlite')], default=DATA / 'state.sqlite'))
STUCK_MIN = 15
STOPPED_MIN = 15
COMMAND_LIVE_MIN = 120   # an awaited command leaves no trace while it runs, so it counts as live this long (test runs)
ACTIVE = {'queued', 'preparing', 'starting', 'running', 'waiting'}
ROSTER = os.path.join(ROOT, 'factory', 'fleet.json')
NOW = D.now(timezone.utc)
# T3 environment ids: `laptop_env`, and `remote` (id -> ssh host), in factory/overlay/bin-pulse.json, else made-up ones
CONFIG = fleet_overlay.load('pulse')
LAPTOP_ENV = CONFIG.get('laptop_env') or '00000000-0000-0000-0000-000000000001'
REMOTE = CONFIG.get('remote') or {'00000000-0000-0000-0000-000000000002': 'mac-mini'}
REMOTE_DB = '~/.t3/userdata/' + CONFIG.get('remote_db', 'state.sqlite')
REMOTE_TIMEOUT = 20
ASK = f"a question to {fleet_overlay.load('fleet_overlay').get('owner', 'the owner')}"
p = lambda s: D.fromisoformat(s.replace('Z', '+00:00'))
mins = lambda s: round((NOW - p(s)).total_seconds() / 60) if s else None
ago = lambda m: '?' if m is None else f'{m} min' if m < 120 else f'{m // 60} h' if m < 2880 else f'{m // 1440} d'


def label(d):
    """A short label for a waiting item, never the whole command (it can hold a path or a token). `input` is a
    string for a shell command and a dict for a tool call (1 Dec: 28,048 dict rows; pulse crashed on them)."""
    inp = d.get('input')
    if isinstance(inp, dict):
        inp = inp.get('command') or inp.get('label') or inp.get('description') or ''
    text = d.get('title') or d.get('description') or (inp if isinstance(inp, str) else '') or ''
    first = text.split('\n')[0]
    return re.sub(r'^(cd \S+ && )+', '', re.sub(r'\s+', ' ', first)).strip()[:50]


NONINTERACTIVE_PAGER_ENV = {'GIT_PAGER': 'cat', 'PAGER': 'cat', 'LESS': '-FRX'}
NONINTERACTIVE_PAGER_PREFIX = 'export GIT_PAGER=cat PAGER=cat LESS=-FRX; '


def noninteractive_env(base=None):
    env = dict(os.environ if base is None else base)
    env.update(NONINTERACTIVE_PAGER_ENV)
    return env


class Unreachable(Exception):
    pass


class Remote:
    """Another machine's T3 database, read-only over ssh, with sqlite3's execute/fetchall/fetchone shape so every
    query here runs unchanged. Parameters are inlined as SQL literals (ints as they are, strings quoted)."""

    def __init__(self, host, path=REMOTE_DB, via=None):
        """`via` is a program that runs one command on that machine the way ssh would (`<via> <command>`, stdin
        passed on), for a machine whose login only its house's own tool may read (a partner's Mini, through its own script)."""
        self.host, self.path, self.via = host, path, via

    def argv(self, cmd):
        if self.via:
            return [os.path.expanduser(self.via), cmd]
        return ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', self.host,
                f'{NONINTERACTIVE_PAGER_PREFIX}{{ {cmd}; }}']

    @staticmethod
    def literal(v):
        if v is None:
            return 'NULL'
        if isinstance(v, (int, float)):
            return str(v)
        return "'" + str(v).replace("'", "''") + "'"

    def execute(self, sql, args=()):
        args = list(args)
        sql = re.sub(r'\?', lambda _: self.literal(args.pop(0)), sql)
        cmd = f"sqlite3 -readonly -json {self.path}"   # the SQL goes on stdin: no shell quoting to get wrong
        try:
            r = subprocess.run(self.argv(cmd), input=sql + ';\n', capture_output=True, text=True,
                               timeout=REMOTE_TIMEOUT, env=noninteractive_env())
        except subprocess.TimeoutExpired:
            raise Unreachable(f'{self.host}: no answer in {REMOTE_TIMEOUT} s')
        except OSError as e:   # the house's tool is missing or this seat may not run it
            raise Unreachable(f'{self.host}: {e.strerror or e}')
        if r.returncode:
            raise Unreachable(f'{self.host}: ' + (r.stderr.strip().splitlines() or ['ssh failed'])[-1][:80])
        rows = [tuple(d.values()) for d in json.loads(r.stdout)] if r.stdout.strip() else []
        return Rows(rows)


class Rows(list):
    def fetchall(self):
        return list(self)

    def fetchone(self):
        return self[0] if self else None


def connect(env=None):
    """The T3 database a thread lives in: this machine's, or the Mini's over ssh."""
    if env in REMOTE:
        return Remote(REMOTE[env])
    return sqlite3.connect(f'file:{DB}?mode=ro', uri=True, timeout=5)


def lane_files():
    """lane name -> {'thread', 'next', 'needs', 'status'} from the top lines of factory/lanes/*.md."""
    out = {}
    for f in sorted(glob.glob(os.path.join(ROOT, 'factory', 'lanes', '*.md'))):
        head = open(f, encoding='utf-8').read().split('\n## ')[0]
        get = lambda k: (re.search(rf'^{k}: (.*)$', head, re.M) or [None, ''])[1].strip()
        m = re.search(r'^Owner: .*?\(t3-thread://v2/([^/)]+)/([^/)]+)\)', head, re.M)
        if m:
            out[os.path.basename(f)[:-3]] = {'thread': m.group(2), 'env': m.group(1), 'next': get('Next'),
                                             'status': get('Status'),
                                             'needs': re.findall(r'^Needs: (.+)$', head, re.M)}
    return out


def doable(next_line, status):
    """Is there work the lane can do by itself? Not when it is closed, or its Next says none or wait."""
    if re.match(r'(closed|done)\b', status, re.I):
        return False
    return bool(next_line) and not re.match(r'(none|nothing|wait)', next_line, re.I)


def helper_live(q, typ, d, started_min):
    """Is the thread still waiting on a helper that is doing something? A subagent or delegated task is live while its
    own thread (childThreadId) acted in the last STOPPED_MIN minutes (register row 49: a release lead was restarted 4
    times on 2 Dec while its run was over and two delegated builders worked). A command counts as live for
    COMMAND_LIVE_MIN after it started. A question to the owner is never a live helper: it waits on him."""
    if typ == 'command_execution':
        return started_min is not None and started_min < COMMAND_LIVE_MIN
    if typ in ('subagent', 'dynamic_tool') and d.get('childThreadId'):
        last = q('select max(updated_at) from orchestration_v2_projection_turn_items where thread_id = ?',
                 d['childThreadId'])
        m = mins(last[0][0]) if last and last[0][0] else None
        return m is not None and m < STOPPED_MIN
    if typ in ('subagent', 'dynamic_tool'):
        m = mins(d.get('updatedAt') or d.get('startedAt'))
        return m is not None and m < STOPPED_MIN
    return False


def helper_name(w):
    return f"{w['on']} {w['label']}".strip() if w['on'] in ('subagent', 'command') else w['on']


def is_stopped(run, quiet_min, next_line, status):
    return run not in ACTIVE and (quiet_min is None or quiet_min >= STOPPED_MIN) and doable(next_line, status)


def roster_owners():
    """thread id -> title for factory/fleet.json's owners on this machine (the laptop's T3)."""
    try:
        r = json.load(open(ROSTER, encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    env = {m['name']: m.get('env') for m in r.get('machines', [])}
    return {o['thread']: o['title'] for o in r.get('owners', []) if env.get(o['machine']) in (LAPTOP_ENV, None)}


def threads(db, lanes, open_env=connect, owners=None):
    """One row per lane thread and standing owner. A lane on another machine is read there (open_env); if that
    machine can't be reached its row says run 'unreachable' and it is never stopped."""
    home = db
    env_of = {v['thread']: v.get('env') for v in lanes.values()}
    conns = {}
    wanted = {v['thread']: 'lane ' + k for k, v in lanes.items()}
    q = lambda sql, *a: home.execute(sql, a).fetchall()
    for tid, title in (roster_owners() if owners is None else owners).items():
        if q("select 1 from orchestration_v2_projection_threads where thread_id = ? and archived_at is null "
             "and deleted_at is null", tid):
            wanted.setdefault(tid, title)
    rows = []
    for tid, name in wanted.items():
        env = env_of.get(tid)
        if env in REMOTE:
            try:
                rows.append(thread_row(conns.setdefault(env, open_env(env)), tid, name, lanes, where=REMOTE[env]))
            except Unreachable as e:
                rows.append({'thread': tid, 'name': name, 'run': 'unreachable', 'quiet_min': None, 'waits': [],
                             'open_prs': [], 'where': REMOTE[env], 'error': str(e), 'stopped': False,
                             **({'next': lanes[name[5:]]['next'], 'needs': lanes[name[5:]]['needs']}
                                if name.startswith('lane ') else {})})
            continue
        row = thread_row(home, tid, name, lanes)
        if row:
            rows.append(row)
    return rows


def thread_row(db, tid, name, lanes, where=None):
    q = lambda sql, *a: db.execute(sql, a).fetchall()
    t = q('select payload_json from orchestration_v2_projection_threads where thread_id = ?', tid)
    if not t:
        return None
    payload = json.loads(t[0][0])
    run = q('select status from orchestration_v2_projection_runs where thread_id = ? order by ordinal desc limit 1', tid)
    last = q('select updated_at, payload_json from orchestration_v2_projection_turn_items where thread_id = ? '
             'order by ordinal desc limit 1', tid)
    last_at = None
    if last:
        lp = json.loads(last[0][1])
        last_at = lp.get('updatedAt') or lp.get('startedAt') or last[0][0]
    waits = []
    for typ, pj in q("select type, payload_json from orchestration_v2_projection_turn_items where thread_id = ? "
                     "and status in ('pending', 'running', 'waiting') and type in "
                     "('command_execution', 'subagent', 'dynamic_tool', 'user_input_request')", tid):
        d = json.loads(pj)
        what = {'command_execution': 'command', 'subagent': 'subagent', 'dynamic_tool': d.get('toolName') or 'tool',
                'user_input_request': ASK}[typ]
        w = {'on': what, 'label': label(d), 'min': mins(d.get('startedAt'))}
        w['live'] = helper_live(q, typ, d, w['min'])
        waits.append(w)
    prs = [x for x in payload.get('pullRequests') or [] if (x.get('snapshot') or {}).get('state') == 'open']
    row = {'thread': tid, 'name': name, 'run': run[0][0] if run else 'never ran', 'quiet_min': mins(last_at),
           'waits': waits, 'open_prs': [f"{x['repository'].split('/')[-1]}#{x['number']} "
                                        f"{x['snapshot'].get('checksState') or ''}".strip() for x in prs]}
    if name.startswith('lane '):
        lane = lanes[name[5:]]
        live = [w for w in waits if w['live']]
        row.update(next=lane['next'], needs=lane['needs'],
                   stopped=is_stopped(row['run'], row['quiet_min'], lane['next'], lane['status']) and not live,
                   live_helper=helper_name(live[0]) if live else None,
                   quiet_helpers=[helper_name(w) for w in waits if w['on'] != ASK and not w['live']])
    if where:
        row['where'] = where
    return row


def main():
    db = connect()
    rows = threads(db, lane_files())
    stopped = [r for r in rows if r.get('stopped')]
    if '--json' in sys.argv:
        print(json.dumps({'at': NOW.strftime('%Y-%m-%dT%H:%MZ'), 'threads': rows}, ensure_ascii=False, indent=1))
        return 0
    if '--stopped' in sys.argv:
        lanes = [r for r in rows if r['name'].startswith('lane ')]
        print(f"stopped lanes {NOW.strftime('%H:%MZ')}: {len(stopped)} of {len(lanes)}")
        for r in stopped:
            print(f"{r['name'][5:]:14} quiet {ago(r['quiet_min'])}  Next: {r['next'][:110]}"
                  + (f"  (on {r['where']})" if r.get('where') else '')
                  + (f"  (its helpers are quiet too: {'; '.join(r['quiet_helpers'])[:120]})"
                     if r.get('quiet_helpers') else ''))
        for r in lanes:
            if r.get('live_helper') and r['run'] not in ACTIVE:
                print(f"{r['name'][5:]:14} working (waits on {r['live_helper'][:90]})")
        for r in lanes:
            if r['run'] == 'unreachable':
                print(f"{r['name'][5:]:14} unreachable, not counted as stopped: {r.get('error', '')}")
        return 1 if stopped else 0
    print(f"pulse {NOW.strftime('%H:%MZ')}: {sum(r['run'] in ACTIVE or bool(r.get('live_helper')) for r in rows)} of "
          f"{len(rows)} working, "
          f"{len(stopped)} lanes stopped with work they can do")
    for r in sorted(rows, key=lambda r: (r['run'] not in ACTIVE, r['name'])):
        state = ('STOPPED' if r.get('stopped') else 'working' if r['run'] in ACTIVE or r.get('live_helper')
                 else r['run'])
        w = '; '.join(f"{'!! ' if (x['min'] or 0) > STUCK_MIN and not x.get('live') else ''}on {x['on']} {ago(x['min'])}"
                      f"{': ' + x['label'] if x['label'] else ''}" for x in r['waits'])
        pr = f" | PRs {', '.join(r['open_prs'])}" if r['open_prs'] else ''
        print(f"{(r['name'] + (' @' + r['where'] if r.get('where') else ''))[:42]:42} {state:9} last act {ago(r['quiet_min'])} ago{' | ' + w if w else ''}{pr}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
