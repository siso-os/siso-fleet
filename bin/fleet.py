#!/usr/bin/env python3
"""Who is doing what on every machine in the fleet. Read-only, a few seconds.

Usage: fleet.py [--json] [--check] [--no-leases] [--no-reach] [--reach-refresh] [--no-checks] [--checks-refresh]
                [--silent-min N] [--stalled-min N] [--zombie-min N]

The board (one command, every active lane on every machine). Each lane line is a thread: kind, house, title, working
or idle, minutes since its last act, provider/model; under it its branch, items/runs against the relay line and the
paths its lease claims (each machine's own `siso-lease-plane --json list`, matched to the lane working that branch).
A helper thread (a sub-agent) that is working or acted in the last 2 hours is a lane too (HELPER), never a job.
Then warnings, which never change --check yet (new checks ship as warnings first):
  OVERLAP    two writers on overlapping paths: two leases of different owners on one repo (any machines), or two
             separate lanes (not one lead and its helpers) working the same branch
  FAILED     a lane whose last run failed or was interrupted in the last 24 hours
  SILENT     a lane that is working but has shown nothing new for --silent-min minutes (default 45)
  ZOMBIE     a lane that is working with no new activity for --zombie-min minutes (default 180)
  STALLED    a job whose turn ended --stalled-min minutes ago or more (default 30) and is still unsettled
  RELAY      a thread past the relay line, friction_report's bloat line (over 500 items or 15 runs): relay it with
             `siso-chain relay-pack` and continue in a fresh thread
  CTX_BLOAT  a live lane with uncompacted context over 350k tokens or 4,000 items (CTX_WARN over 280k or 3,200)
  CHILD_WAIT a delegated child with pending_requests > 0 waiting (CHILD_FROZEN at --child-pending-frozen-min, default 10)
And owner steps (⛔, each with its exact commands; never done by this tool): a roster machine with no T3 link back
to this one, a link to an unreachable machine expiring within 3 days, and a pair of machines that can't ssh to each
other (probed from here through the one that can, cached 30 minutes in ~/.cache/siso-fleet/reach.json), and a repo
in the roster's `merge_repos` where GitHub enforces no required check before a merge: a private repo on a free plan
can't (a paid plan or a public repo is the owner's call), or nothing requires one (an admin adds a ruleset). The
"merge gates" line shows what each repo enforces (`gh api`, cached 6 hours in ~/.cache/siso-fleet/checks.json).

For each machine in factory/fleet.json (the roster a person edits): every unsettled top-level T3 thread as one line
(OWNER, LEAD, DESK, TIMER or JOB, its house or project, title, working or idle and minutes since its last act,
provider and model), the number of helper threads (threads with a parent), and the services that start an agent.
A LEAD is a thread in the roster's `leads` that is not an owner (DECISIONS 94): standing, so never a job and never
flagged; a lead is on the roster's first machine unless it names one. A MEMBER is any other pinned thread: a
standing team member its lead or the owner pinned (T3 never auto-settles one), never a job and never flagged. Then flags:
  CHAT       (not a flag) a thread a person started (T3's `createdBy: "user"`), not in the roster: listed, never
             flagged, not a job; on a `client` machine it prints no title, which is the client's own words
  STALE      not in the roster, no run going, nothing done for over 24 hours
  STANDING   not in the roster or pinned, created over 48 hours ago and acted in the last 24 hours
  DUPLICATE  a STALE or STANDING thread whose title claims an owner role (a title word alone never flags)
  OVER       a house with more jobs open than ARCHITECTURE section 9 allows (one flag per house)
  UNLISTED   an agent service that is not in the roster's agent_services
  MISSING    a roster owner, lead, desk or timer whose thread is not unsettled on its machine
--check ends with PASS (exit 0), FAIL: <N> flags (1) or BLOCKED: could not read <names> (2); FAIL wins over BLOCKED.

Reads each T3 database in place, read-only (decision 19): this machine's directly, another's through pulse's Remote
(`ssh <host> sqlite3 -readonly -json`, BatchMode, ConnectTimeout 8, 20 s), one query per machine. It reads thread
ids, parents and roots, projects, titles, branches, state, timestamps, provider, model, item and run counts, pinned
and settled; never message text. Leases keep id, owner, machine, repo, paths, branch, PR and expiry; never the goal.
A machine that can't be read prints "unreachable" with the error, never as empty.
A machine whose login only its own house may read has `via` in the roster: that house's tool, run as
`<via> <command>` with the same 20 s bound (a partner's Mini: its own script reads the login from its own vault at
run time, so it never sits in ~/.ssh/config where every seat on the laptop could use it). A TIMER is a thread a
schedule wakes: it is never STALE or STANDING and is not a job.
Then a network block, one NET line per tailnet device (bin/tailnet.py): online, T3 link each way, ssh. It never flags.
"""
import json, os, platform, re, socket, subprocess, sys, time
from concurrent.futures import ThreadPoolExecutor

BIN = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BIN)
import fleet_overlay  # noqa: E402
import pulse  # noqa: E402
import tailnet  # noqa: E402
from pulse import ACTIVE, NOW, Remote, Unreachable, ago, mins  # noqa: E402

sys.path.insert(0, os.path.join(pulse.ROOT, 'tools'))
from control_plane import friction as F  # noqa: E402  the relay line is friction_report's bloat line: one definition
from control_plane import leases as L  # noqa: E402  path overlap and repo spelling, as the lease plane decides them

ROSTER = os.path.join(pulse.ROOT, 'factory', 'fleet.json')
RELAY_ITEMS, RELAY_RUNS = F.BLOAT_ITEMS, F.BLOAT_RUNS
RELAY_HOW = F.RELAY_HOW
CONTEXT_WARN_TOKENS, CONTEXT_MAX_TOKENS = F.CONTEXT_WARN_TOKENS, F.CONTEXT_MAX_TOKENS
CONTEXT_WARN_ITEMS, CONTEXT_MAX_ITEMS = F.CONTEXT_WARN_ITEMS, F.CONTEXT_MAX_ITEMS
CHILD_PENDING_FROZEN_MIN = F.CHILD_PENDING_FROZEN_MIN
SILENT_MIN = 45        # an awaited test run shows nothing while it runs: under this a working lane is not silent
ZOMBIE_MIN = 180       # a working run with nothing new for 3 h is treated as a zombie turn
STALLED_MIN = 30
HELPER_ACTIVE_MIN = 120
FAILED_RUNS = ('failed', 'interrupted')
TRIVIAL_BRANCHES = ('', 'main', 'master', 'HEAD', 'dev', 'develop')
LINK_WARN_DAYS = 3     # t3-link-renew's FAIL line
LEASE_LIST = '~/.local/bin/siso-lease-plane --json list'
LEASE_KEEP = ('id', 'owner', 'machine', 'repo', 'paths', 'branch', 'pr', 'kind', 'expires_at_iso')   # never the goal
REACH_CACHE = os.path.expanduser('~/.cache/siso-fleet/reach.json')
REACH_TTL_S = 30 * 60
CHECKS_CACHE = os.path.expanduser('~/.cache/siso-fleet/checks.json')
CHECKS_TTL_S = 6 * 3600
PLAN_WALL = 'Upgrade to GitHub Pro'   # GitHub's answer when a private repo's plan can't enforce rules
T3_PORT = 3773
OWNER = fleet_overlay.load('fleet_overlay').get('owner', 'the owner')
STALE_MIN = 24 * 60
STANDING_AGE_MIN = 48 * 60
# ARCHITECTURE.md section 9: "At most three jobs are open at once per house" (the owner, 15 Nov; per house from 2 Dec, so
# one house's owner is never blocked by another house's jobs). Every unsettled top-level thread that is not a roster
# owner, desk or timer is a job; its house is the roster's `project_house` for its T3 project's title, else its
# machine's default `house`.
MAX_JOBS = 3
OWNER_WORDS = re.compile(r'owner|agent zero|co-founder', re.I)

UNSETTLED = F.UNSETTLED_SQL
LIVE = "t.archived_at is null and t.deleted_at is null and " + UNSETTLED
PARENT = "json_extract(t.payload_json,'$.lineage.parentThreadId')"
LAST_RUN = ("(select r.status from orchestration_v2_projection_runs r where r.thread_id = t.thread_id "
            "order by r.ordinal desc limit 1)")
LAST_AT = ("coalesce((select i.updated_at from orchestration_v2_projection_turn_items i where i.thread_id = t.thread_id "
           "order by i.ordinal desc limit 1), t.updated_at)")
# A helper (sub-agent) thread is a lane while its run is going or it acted in the last HELPER_ACTIVE_MIN minutes.
ACTIVE_HELPER = (f"({LAST_RUN} in ({', '.join(repr(s) for s in sorted(ACTIVE))}) or "
                 f"{LAST_AT} >= strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{HELPER_ACTIVE_MIN} minutes'))")
# Columns after `helpers` are new (branch, runs, parent, root): appended so a row still reads by position.
TOP_SQL = f"""select t.thread_id as id, t.project_id as project_id,
  (select p.title from projection_projects p where p.project_id = t.project_id) as project, t.title as title,
  t.provider_instance_id as provider, json_extract(t.payload_json,'$.modelSelection.model') as model,
  json_extract(t.payload_json,'$.pinnedAt') as pinned, json_extract(t.payload_json,'$.createdBy') as created_by, t.created_at as created_at,
  {LAST_RUN} as run,
  {LAST_AT} as last_at,
  (select c.item_count from orchestration_v2_projection_thread_item_counts c where c.thread_id = t.thread_id) as items,
  (select count(*) from orchestration_v2_projection_threads t where {LIVE} and {PARENT} is not null) as helpers,
  json_extract(t.payload_json,'$.branch') as branch,
  (select count(*) from orchestration_v2_projection_runs r where r.thread_id = t.thread_id) as runs,
  {PARENT} as parent,
  json_extract(t.payload_json,'$.lineage.rootThreadId') as root
from orchestration_v2_projection_threads t where {LIVE} and ({PARENT} is null or {ACTIVE_HELPER})"""
COLS = ('id', 'project_id', 'project', 'title', 'provider', 'model', 'pinned', 'created_by', 'created_at', 'run', 'last_at',
        'items', 'helpers', 'branch', 'runs', 'parent', 'root')

# Which service starts an agent. The same source runs here and, over ssh, on a Mac (MAC_SCRIPT).
AGENT_RULE = r'''
import os, re
AGENTS = ('claude', 'codex', 'cc-connect', 'herdr', 'opencode')
def runs_agent(args):
    """True when an argument runs an agent CLI: a word whose basename is one (`claude`, `/opt/x/codex`, inside
    `bash -c "exec claude -p ..."`) or a flag naming one (`track.py --claude-only`). `codex-cliproxyapi` is not."""
    for a in args:
        for w in str(a).replace('"', ' ').replace("'", ' ').split():
            if os.path.basename(w) in AGENTS or re.match(r'--(%s)(-|=|$)' % '|'.join(AGENTS), w):
                return True
    return False
def program(args):
    """The program's basename, plus the script's for an interpreter: never a path or an argument value."""
    args = [str(a) for a in args if a]
    if not args:
        return '?'
    b = os.path.basename(args[0].split()[0])
    if b in ('python3', 'python', 'bash', 'sh', 'zsh', 'node', 'uv', 'bun'):
        rest = [a for a in args[1:] if not a.startswith('-')]
        if rest:
            b += ' ' + os.path.basename(rest[0].split()[0])
    return b
'''
MAC_SCRIPT = AGENT_RULE + r'''
import glob, json, plistlib, subprocess
loaded = set(l.split('\t')[-1] for l in subprocess.run(['launchctl', 'list'], capture_output=True, text=True).stdout.splitlines()[1:])
out = []
for f in sorted(glob.glob(os.path.expanduser('~/Library/LaunchAgents/*.plist'))):
    try:
        d = plistlib.load(open(f, 'rb'))
    except Exception:
        continue
    args = ([d['Program']] if d.get('Program') else []) + list(d.get('ProgramArguments') or [])
    if runs_agent(args):
        label = d.get('Label') or os.path.basename(f)[:-6]
        out.append({'label': label, 'program': program(args), 'loaded': label in loaded})
print(json.dumps(out))
'''
_rule = {}
exec(AGENT_RULE, _rule)
runs_agent, program = _rule['runs_agent'], _rule['program']


def ssh(machine, cmd, stdin=''):
    rem = open_db(machine)
    host = machine.get('ssh') or machine['name']
    try:
        r = subprocess.run(rem.argv(cmd), input=stdin, capture_output=True, text=True, timeout=pulse.REMOTE_TIMEOUT,
                           env=pulse.noninteractive_env())
    except subprocess.TimeoutExpired:
        raise Unreachable(f'{host}: no answer in {pulse.REMOTE_TIMEOUT} s')
    except OSError as e:
        raise Unreachable(f'{host}: {e.strerror or e}')
    if r.returncode:
        raise Unreachable(f'{host}: ' + (r.stderr.strip().splitlines() or ['ssh failed'])[-1][:80])
    return r.stdout


def linux_services():
    """Enabled systemd user units (services, and the services enabled timers start) whose ExecStart runs an agent."""
    sc = lambda *a: subprocess.run(['systemctl', '--user', *a], capture_output=True, text=True, timeout=20).stdout
    out = []
    for line in sc('list-unit-files', '--state=enabled', '--no-legend', '--type=service,timer').splitlines():
        unit = line.split()[0] if line.split() else ''
        if not unit or '@.' in unit:
            continue
        svc = sc('show', '-p', 'Unit', '--value', unit).strip() if unit.endswith('.timer') else unit
        argv = re.findall(r'argv\[\]=([^;]*)', sc('show', '-p', 'ExecStart', '--value', svc))
        if argv and runs_agent(argv[0].split()):
            out.append({'label': unit, 'program': program(argv[0].split()),
                        'loaded': sc('is-active', unit).strip() == 'active'})
    return out


def local_services():
    if platform.system() == 'Darwin':
        return json.loads(subprocess.run([sys.executable, '-I', '-'], input=MAC_SCRIPT, capture_output=True,
                                         text=True, timeout=20).stdout)
    return linux_services()


def services(machine):
    if not (machine.get('ssh') or machine.get('via')):
        return local_services()
    return json.loads(ssh(machine, 'python3 -I -', MAC_SCRIPT) or '[]')


def open_db(machine):
    if machine.get('ssh') or machine.get('via'):
        return Remote(machine.get('ssh') or machine['name'], via=machine.get('via'))
    return pulse.connect()


def roster_leads(roster):
    """The roster's leads that are not also owners, each with a `machine` (the roster's first machine unless it names
    one) and a `title` (its `name`), so they read like the other roster rows."""
    owned = {o['thread'] for o in roster.get('owners', [])}
    first = (roster.get('machines') or [{}])[0].get('name')
    return [{**d, 'machine': d.get('machine', first), 'title': d.get('title', d.get('name', '?'))}
            for d in roster.get('leads', []) if d['thread'] not in owned]


def machine_leases(machine):
    """A machine's active leases from its own lease store (`siso-lease-plane --json list`): this machine's through
    this checkout's tool, another's over the same ssh as its database. A lease holds only owner, machine, repo, path
    globs, a short goal, branch and PR; the board keeps no goal text."""
    if machine.get('ssh'):
        out = ssh(machine, LEASE_LIST)
    else:
        r = subprocess.run([sys.executable, os.path.join(BIN, 'siso-lease-plane'), '--json', 'list'],
                           capture_output=True, text=True, timeout=pulse.REMOTE_TIMEOUT)
        if r.returncode:
            raise OSError((r.stderr.strip().splitlines() or ['siso-lease-plane failed'])[-1][:80])
        out = r.stdout
    return [{k: l.get(k) for k in LEASE_KEEP} for l in (json.loads(out or '{}').get('leases') or [])]


def attach_claims(m):
    """Each lease goes on one lane of its machine working the lease's branch (a top-level lane before a helper); a
    lease no lane matches stays in `leases_unmatched`, still shown and still checked for overlap."""
    lanes_by_branch = {}
    for t in m['threads'] + m['helper_lanes']:
        t.setdefault('claims', [])
        if (t.get('branch') or '') not in TRIVIAL_BRANCHES:
            lanes_by_branch.setdefault(t['branch'], []).append(t)
    m['leases_unmatched'] = []
    for lease in m.get('leases') or []:
        ts = sorted(lanes_by_branch.get(lease.get('branch') or '', []), key=lambda t: t['kind'] == 'HELPER')
        (ts[0]['claims'] if ts else m['leases_unmatched']).append(lease)


def read_machine(machine, roster, open_db=open_db, list_services=services, list_leases=None):
    """One machine's block: its threads (kind, house, state), helper count and agent services, or the error. With
    `list_leases` also its active leases, each matched to the lane working its branch."""
    m = {'name': machine['name'], 'reachable': False, 'error': None, 'threads': [], 'helpers': 0, 'services': [],
         'sleeps': bool(machine.get('sleeps')), 'client': bool(machine.get('client')), 'helper_lanes': []}
    try:
        rows = [dict(zip(COLS, r)) for r in open_db(machine).execute(TOP_SQL).fetchall()]
    except Exception as e:   # Unreachable, sqlite3.Error, a missing database: unreachable, never empty
        err = (str(e).strip().splitlines() or [type(e).__name__])[-1]
        host = machine.get('ssh') or machine['name']
        m['error'] = err[len(host) + 2:] if err.startswith(host + ': ') else err[:80]   # Remote already cut ssh's line to 80; drop its host prefix so the line itself shows
        return m
    m['reachable'] = True
    owners = {o['thread']: o for o in roster.get('owners', []) if o['machine'] == machine['name']}
    leads = {d['thread']: d for d in roster_leads(roster) if d['machine'] == machine['name']}
    desks = {d['thread']: d for d in roster.get('desks', []) if d['machine'] == machine['name']}
    timers = {d['thread']: d for d in roster.get('timers', []) if d['machine'] == machine['name']}
    for r in rows:
        m['helpers'] = r.pop('helpers') or 0
        if machine.get('client'):
            r['branch'] = None   # a client's branch names are his own work: they never leave his machine
        if r.get('parent'):      # an active helper: a lane, never a job, never flagged
            if machine.get('client'):
                r['title'] = None
            house = roster.get('project_house', {}).get(r['project'] or '') or machine.get('house') or '?'
            m['helper_lanes'].append({**r, 'kind': 'HELPER', 'house': house, 'working': r['run'] in ACTIVE,
                                      'quiet_min': mins(r['last_at']), 'age_min': mins(r['created_at'])})
            continue
        kind = ('OWNER' if r['id'] in owners else 'LEAD' if r['id'] in leads else 'DESK' if r['id'] in desks
                else 'TIMER' if r['id'] in timers else 'MEMBER' if r['pinned']
                else 'CHAT' if r['created_by'] == 'user' else 'JOB')
        if kind == 'CHAT' and machine.get('client'):
            r['title'] = None   # a client's chat title is his first sentence: it never leaves his machine's T3
        house = (owners[r['id']]['house'] if kind == 'OWNER' else leads[r['id']]['house'] if kind == 'LEAD'
                 else desks[r['id']]['client'] if kind == 'DESK'
                 else roster.get('project_house', {}).get(r['project'] or '')
                 or machine.get('house') or r['project'] or r['project_id'] or '?')
        m['threads'].append({**r, 'kind': kind, 'house': house, 'working': r['run'] in ACTIVE,
                             'quiet_min': mins(r['last_at']), 'age_min': mins(r['created_at'])})
    try:
        m['services'] = list_services(machine)
    except (Unreachable, OSError, ValueError, subprocess.SubprocessError) as e:
        m['services_error'] = str(e)[:80]
    if list_leases and not machine.get('via'):   # a house-only machine's leases are its house's to read
        try:
            m['leases'] = [{k: l.get(k) for k in LEASE_KEEP} for l in list_leases(machine) or []]
        except (Unreachable, OSError, ValueError, subprocess.SubprocessError) as e:
            m['leases_error'] = str(e)[:80]
    attach_claims(m)
    return m


def lanes_of(m):
    return m['threads'] + m.get('helper_lanes', [])


def overlaps(machines):
    """Two writers on overlapping paths. (a) Two active leases of different owners (or one owner on two machines) on
    one repo whose path globs overlap (leases.paths_overlap), wherever they were claimed. (b) Two separate lanes, not
    one lead and its own helpers, working the same branch now or in the last 2 hours."""
    out = []
    held = [(m['name'], lease) for m in machines if m['reachable'] for lease in m.get('leases') or []]
    for i, (ma, a) in enumerate(held):
        for mb, b in held[i + 1:]:
            repo = L.canonical_repo(a.get('repo'))
            if repo != L.canonical_repo(b.get('repo')) or (a.get('owner') == b.get('owner') and ma == mb):
                continue
            pairs = L.overlapping_paths(a.get('paths') or [], b.get('paths') or [])
            if pairs:
                where = ma if ma == mb else f'{ma}+{mb}'
                out.append({'kind': 'OVERLAP', 'machine': where, 'name': f"{a.get('id')}/{b.get('id')}",
                            'text': f"{repo}: {a.get('owner')}@{ma} and {b.get('owner')}@{mb} both claim "
                                    f"{pairs[0][0]} ~ {pairs[0][1]}" + (f" (+{len(pairs) - 1})" if len(pairs) > 1 else ''),
                            'why': 'two leases overlap', 'fix': 'one lane releases or narrows its lease; '
                                                                 'siso-lease-plane list on both machines'})
    by_branch = {}
    for m in machines:
        if not m['reachable'] or m.get('client'):
            continue
        for t in lanes_of(m):
            q = t['quiet_min']
            if (t.get('branch') or '') in TRIVIAL_BRANCHES or not (t['working'] or (q is not None and q <= HELPER_ACTIVE_MIN)):
                continue
            team = t.get('root') or t.get('parent') or t['id']
            by_branch.setdefault(t['branch'], {}).setdefault(team, (m['name'], t))
    for branch, teams in sorted(by_branch.items()):
        if len(teams) > 1:
            who = ', '.join(f"{(t['title'] or t['id'])[:28]}@{mn}" for mn, t in teams.values())
            out.append({'kind': 'OVERLAP', 'machine': '+'.join(sorted({mn for mn, _ in teams.values()})),
                        'name': branch, 'text': f"branch {branch}: {len(teams)} separate lanes work it: {who}",
                        'why': 'two lanes on one branch', 'fix': 'give one lane its own branch and worktree'})
    return out


def lane_warnings(machines, silent_min=SILENT_MIN, stalled_min=STALLED_MIN, zombie_min=ZOMBIE_MIN,
                  context_warn_tokens=CONTEXT_WARN_TOKENS, context_max_tokens=CONTEXT_MAX_TOKENS,
                  context_warn_items=CONTEXT_WARN_ITEMS, context_max_items=CONTEXT_MAX_ITEMS,
                  child_pending_frozen_min=CHILD_PENDING_FROZEN_MIN):
    """FAILED, SILENT, ZOMBIE, STALLED, RELAY, CTX_BLOAT/CTX_WARN, and CHILD_FROZEN/CHILD_WAIT warnings."""
    out = []
    for m in machines:
        if not m['reachable'] or m.get('client'):
            continue
        for t in lanes_of(m):
            if t['kind'] == 'TIMER':
                continue
            title = (t['title'] or "(a person's own thread)")[:44]
            q, items, runs = t['quiet_min'], t.get('items') or 0, t.get('runs') or 0
            add = lambda kind, text, fix: out.append({'kind': kind, 'machine': m['name'], 'name': t['id'],
                                                      'text': text, 'why': text.split(': ', 1)[-1], 'fix': fix})
            if items > RELAY_ITEMS or runs > RELAY_RUNS:
                add('RELAY', f"{title}: {items} items, {runs} runs (relay past {RELAY_ITEMS} or {RELAY_RUNS})", RELAY_HOW)
            if not t.get('compacted'):
                used_tokens = t.get('used_tokens')
                if used_tokens is not None and used_tokens > context_max_tokens:
                    add('CTX_BLOAT', f"{title}: {used_tokens:,} uncompacted tokens (limit {context_max_tokens:,})", RELAY_HOW)
                elif used_tokens is not None and used_tokens > context_warn_tokens:
                    add('CTX_WARN', f"{title}: {used_tokens:,} uncompacted tokens (limit {context_max_tokens:,})", RELAY_HOW)
                if items > context_max_items:
                    add('CTX_BLOAT', f"{title}: {items:,} uncompacted items (limit {context_max_items:,})", RELAY_HOW)
                elif items > context_warn_items:
                    add('CTX_WARN', f"{title}: {items:,} uncompacted items (limit {context_max_items:,})", RELAY_HOW)
            pending_req = t.get('pending_requests') or 0
            if t['kind'] == 'HELPER' and pending_req > 0:
                wait_min = t.get('pending_wait_min')
                wait_min = q if wait_min is None else wait_min
                if wait_min is not None and wait_min >= child_pending_frozen_min:
                    add('CHILD_FROZEN', f"{title}: {pending_req} pending request(s), waiting {ago(wait_min)} (frozen)",
                        'answer or cancel the child pending runtime request')
                else:
                    add('CHILD_WAIT', f"{title}: {pending_req} pending request(s), waiting {ago(wait_min)}",
                        'answer or cancel the child pending runtime request')
            if t['run'] in FAILED_RUNS and not t['working'] and q is not None and q <= STALE_MIN:
                add('FAILED', f"{title}: last run {t['run']} {ago(q)} ago", 'resume it (siso-resume) or relaunch it')
            if t['working'] and q is not None and q >= zombie_min:
                add('ZOMBIE', f"{title}: working, nothing new for {ago(q)} (zombie turn)",
                    'inspect thread runtime; cancel stuck turn or restart cleanly')
            elif t['working'] and q is not None and q >= silent_min:
                add('SILENT', f"{title}: working, nothing new for {ago(q)}", 'read it; steer or restart it')
            if (t['kind'] == 'JOB' and not t['working'] and t['run'] not in FAILED_RUNS and q is not None
                    and stalled_min <= q <= STALE_MIN):
                add('STALLED', f"{title}: turn ended {ago(q)} ago, still unsettled", 'send its next step or settle it')
    return out


def ssh_target(alias):
    """user@host that this machine's ssh config logs in as for `alias` (`ssh -G`), so a probe from another machine
    uses the same account; the alias itself when ssh can't say."""
    try:
        r = subprocess.run(['ssh', '-G', alias], capture_output=True, text=True, timeout=5,
                           stdin=subprocess.DEVNULL, env=pulse.noninteractive_env())
        cfg = dict(l.split(' ', 1) for l in r.stdout.splitlines() if ' ' in l)
        return f"{cfg['user']}@{cfg['hostname']}" if cfg.get('user') and cfg.get('hostname') else alias
    except (OSError, subprocess.SubprocessError):
        return alias


PAIR_PROBE = ("export GIT_PAGER=cat PAGER=cat LESS=-FRX; "
              "k=$(ls ~/.ssh/id_ed25519.pub ~/.ssh/id_ecdsa.pub ~/.ssh/id_rsa.pub 2>/dev/null | head -1); "
              "echo \"key=$k\"; out=$(ssh -T -n -o BatchMode=yes -o ConnectTimeout=6 -o StrictHostKeyChecking=no "
              "-o UserKnownHostsFile=/dev/null -o LogLevel=ERROR {target} true </dev/null 2>&1); echo \"rc=$?\"; "
              "printf '%s\\n' \"$out\" | tail -1")


def probe_pair(src, dst, target):
    """Can machine `src` (an ssh alias reachable from here) ssh to `target` without a password? Run from here
    through src, so nothing is installed or changed there (no known_hosts write). Returns the row for the matrix."""
    row = {'src': src, 'dst': dst, 'target': target, 'key': None}
    try:
        r = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8', src, PAIR_PROBE.format(target=target)],
                           capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL,
                           env=pulse.noninteractive_env())
    except (OSError, subprocess.SubprocessError):
        return {**row, 'result': f'unprobed: {src} gave no answer'}
    if r.returncode and 'rc=' not in r.stdout:
        return {**row, 'result': f'unprobed: {src} unreachable from here'}
    lines = r.stdout.splitlines()
    row['key'] = next((l[4:] for l in lines if l.startswith('key=')), '') or None
    rc = next((l[3:] for l in lines if l.startswith('rc=')), '1')
    err = (lines[-1] if lines and not lines[-1].startswith(('rc=', 'key=')) else '').strip()
    result = ('ok' if rc == '0' else 'refused (publickey)' if 'Permission denied' in err
              else 'no sshd' if 'Connection refused' in err else (err or f'exit {rc}')[:50])
    return {**row, 'result': result}


def reach_matrix(roster, refresh=False, probe=probe_pair, target_of=ssh_target, cache=REACH_CACHE, now=None):
    """Every ordered pair of the roster's ssh machines (not this one, which runs no sshd to be reached, and not a
    house-only machine): can the first ssh to the second? Cached REACH_TTL_S, since each probe takes seconds."""
    now = now or time.time()
    if not refresh:
        try:
            with open(cache, encoding='utf-8') as f:
                c = json.load(f)
            if now - c['at'] < REACH_TTL_S:
                return c['rows']
        except (OSError, ValueError, KeyError, TypeError):
            pass
    hosts = [(m['name'], m['ssh']) for m in roster['machines'] if m.get('ssh') and not m.get('via')]
    jobs = [(a, b) for a in hosts for b in hosts if a != b]
    with ThreadPoolExecutor(max(1, len(jobs))) as ex:
        rows = list(ex.map(lambda ab: {**probe(ab[0][1], ab[1][1], target_of(ab[1][1])),
                                       'src_name': ab[0][0], 'dst_name': ab[1][0]}, jobs))
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache + '.tmp', 'w', encoding='utf-8') as f:
            json.dump({'at': now, 'rows': rows}, f)
        os.replace(cache + '.tmp', cache)
    except OSError:
        pass
    return rows


def gh_json(args, run=subprocess.run):
    """(True, parsed JSON) or (False, gh's answer) for `gh api ARGS`."""
    try:
        r = run(['gh', 'api', *args], capture_output=True, text=True, timeout=20, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)[:160]
    if r.returncode:
        return False, f"{r.stdout or ''} {r.stderr or ''}".strip()[:400]
    try:
        return True, json.loads(r.stdout or 'null')
    except ValueError:
        return False, 'gh api returned no JSON'


def repo_gate(repo, run=subprocess.run):
    """What GitHub enforces before a merge into `repo`'s default branch: required checks from a ruleset or classic
    protection ('ruleset', 'protected'), nothing ('none'), nothing because the plan can't ('plan': a private repo on a
    free plan), or 'unknown' when gh can't say."""
    ok, meta = gh_json([f'repos/{repo}'], run)
    if not ok or not isinstance(meta, dict):
        return {'repo': repo, 'branch': None, 'state': 'unknown', 'checks': [], 'error': str(meta)[:80]}
    row = {'repo': repo, 'branch': meta.get('default_branch') or 'main', 'state': 'none', 'checks': []}
    ok, rules = gh_json([f"repos/{repo}/rules/branches/{row['branch']}"], run)
    if not ok and PLAN_WALL in str(rules):
        return {**row, 'state': 'plan'}
    if ok and isinstance(rules, list):
        ctx = [c.get('context') for r in rules if isinstance(r, dict) and r.get('type') == 'required_status_checks'
               for c in (r.get('parameters') or {}).get('required_status_checks') or [] if isinstance(c, dict)]
        if ctx:
            return {**row, 'state': 'ruleset', 'checks': ctx}
    ok, prot = gh_json([f"repos/{repo}/branches/{row['branch']}/protection/required_status_checks"], run)
    if ok and isinstance(prot, dict):
        ctx = list(prot.get('contexts') or []) or [c.get('context') for c in prot.get('checks') or [] if isinstance(c, dict)]
        return {**row, 'state': 'protected', 'checks': ctx} if ctx else row
    if PLAN_WALL in str(prot):
        return {**row, 'state': 'plan'}
    if 'not protected' in str(prot) or 'Not Found' in str(prot) or '404' in str(prot):
        return row
    return {**row, 'state': 'unknown', 'error': str(prot)[:80]}


def required_checks(roster, refresh=False, run=subprocess.run, cache=CHECKS_CACHE, now=None):
    """repo_gate for every repo in the roster's `merge_repos`, read in parallel and cached CHECKS_TTL_S (a gh failure
    is never cached)."""
    repos = [r for r in roster.get('merge_repos') or [] if isinstance(r, str) and r.count('/') == 1]
    if not repos:
        return []
    now = now or time.time()
    if not refresh:
        try:
            with open(cache, encoding='utf-8') as f:
                c = json.load(f)
            if now - c['at'] < CHECKS_TTL_S and c.get('repos') == repos:
                return c['rows']
        except (OSError, ValueError, KeyError, TypeError):
            pass
    with ThreadPoolExecutor(len(repos)) as ex:
        rows = list(ex.map(lambda r: repo_gate(r, run), repos))
    if not any(r['state'] == 'unknown' for r in rows):
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache + '.tmp', 'w', encoding='utf-8') as f:
                json.dump({'at': now, 'repos': repos, 'rows': rows}, f)
            os.replace(cache + '.tmp', cache)
        except OSError:
            pass
    return rows


def render_gates(rows):
    """One line: what each merge repo enforces before a merge, and which enforce nothing."""
    if not rows:
        return []
    held = [f"{r['repo']} [{','.join(r['checks'])[:24]}]" for r in rows if r['state'] in ('ruleset', 'protected')]
    bare = sum(r['state'] in ('plan', 'none') for r in rows)
    unknown = [r['repo'] for r in rows if r['state'] == 'unknown']
    line = 'merge gates: ' + (', '.join(held) + ' require checks' if held else 'no repo requires a check')
    line += f" · {bare} require nothing (⛔ CHECKS)" if bare else ''
    line += f" · unknown: {', '.join(unknown)}" if unknown else ''
    return [line[:140]]


def owner_steps(network, reach, roster, checks=None):
    """What only the owner can do to make every machine reach every other, each with its exact commands (⛔): a roster
    machine with no T3 link back here, a link to an unreachable machine expiring within LINK_WARN_DAYS, and a pair of
    machines whose ssh refuses the other's key. Never done by this tool: pairing codes and keys are his."""
    steps = []
    devices = (network or {}).get('devices') or []
    me = next((p for p in devices if p.get('self')), {})
    here = me.get('name') or socket.gethostname().split('.')[0].lower()
    by_name = {tailnet.norm(p['name']): p for p in devices}
    pair = '--pairing-code <code from t3 pair> --access full-access'
    for mach in roster['machines']:
        alias = mach.get('ssh')
        p = by_name.get(tailnet.norm(alias)) if alias else None
        if not p or not p.get('online'):
            continue
        if p.get('t3_in') == 'none':
            steps.append({'kind': 'LINK', 'machine': mach['name'],
                          'text': f"{mach['name']} has no T3 link to this machine: its lanes can't report or coordinate here",
                          'cmds': ['here: t3 pair', f'on {alias}: t3 environment link http://{here}:{T3_PORT} {pair}']})
        if p.get('t3_out') == 'none':
            steps.append({'kind': 'LINK', 'machine': mach['name'],
                          'text': f"this machine has no T3 link to {mach['name']}",
                          'cmds': [f'on {alias}: t3 pair', f'here: t3 environment link http://{alias}:{T3_PORT} {pair}']})
    for p in devices:
        o = p.get('t3_out')
        if isinstance(o, dict) and o.get('days') is not None and o['days'] <= LINK_WARN_DAYS and o.get('status') != 'reachable':
            steps.append({'kind': 'EXPIRY', 'machine': p['name'],
                          'text': f"T3 link to {p['name']} expires in {o['days']} d and the machine is {o.get('status')}",
                          'cmds': [(f"open T3 Code on {p['name']} (online, T3 port closed)" if p.get('online') else
                                    f"power on {p['name']}, get it on the tailnet")
                                   + f"; then here: t3-link-renew --renew {p['name']}",
                                   f"if it expired: on {p['name']}: t3 pair; here: t3 environment link "
                                   f"http://{p['name']}:{T3_PORT} {pair}"]})
    for r in reach or []:
        if r['result'] == 'refused (publickey)':
            key = r.get('key') or '~/.ssh/id_ed25519.pub'
            steps.append({'kind': 'SSH', 'machine': r['src_name'],
                          'text': f"{r['src_name']} can't ssh to {r['dst_name']}: {r['dst']} refuses its key",
                          'cmds': [f"here: ssh {r['src']} 'cat {key}' | ssh {r['dst']} 'cat >> ~/.ssh/authorized_keys'",
                                   f"check: ssh {r['src']} ssh -o BatchMode=yes {r['target']} true"]})
        elif r['result'] != 'ok' and not r['result'].startswith('unprobed'):
            steps.append({'kind': 'SSH', 'machine': r['src_name'],
                          'text': f"{r['src_name']} can't ssh to {r['dst_name']}: {r['result']}",
                          'cmds': [f"check: ssh {r['src']} ssh -o BatchMode=yes {r['target']} true"]})
    plan = {}
    for g in checks or []:   # a plan belongs to an account: one step per account
        if g['state'] == 'plan':
            plan.setdefault(g['repo'].split('/')[0], []).append(g['repo'].split('/')[1])
    for account, names in plan.items():
        steps.append({'kind': 'CHECKS', 'machine': account,
                      'text': f"{account}/{{{','.join(names)}}}: private on the free plan, so GitHub can't require a check "
                              "before a merge",
                      'cmds': [f"{OWNER}'s call (money or publishing): a paid plan for {account}, or make the repo public",
                               "until then, each merge: every check that runs is required, plus local checks via "
                               "quiet-pass on the exact head, both in the PR body"]})
    for g in checks or []:
        if g['state'] == 'none':
            steps.append({'kind': 'CHECKS', 'machine': g['repo'],
                          'text': f"{g['repo']}: nothing requires a check before a merge into {g['branch']}",
                          'cmds': [f"admin: https://github.com/{g['repo']}/settings/rules: a ruleset on {g['branch']} "
                                   "that requires the CI check"]})
    return steps


def flags(machines, roster):
    out = []
    add = lambda kind, machine, name, text, why='': out.append({'kind': kind, 'machine': machine, 'name': name,
                                                               'text': text, 'why': why})
    jobs = {}
    for m in machines:
        if not m['reachable']:
            continue
        for t in m['threads']:
            if t['kind'] != 'JOB':
                continue
            jobs[t['house']] = jobs.get(t['house'], 0) + 1
            q, age = t['quiet_min'], t['age_min']
            stale = not t['working'] and (q is None or q > STALE_MIN)
            standing = age is not None and age > STANDING_AGE_MIN and q is not None and q <= STALE_MIN
            if stale or standing:
                kind = 'DUPLICATE' if OWNER_WORDS.search(t['title'] or '') else 'STALE' if stale else 'STANDING'
                why = f"idle {ago(q)}" if stale else f"{ago(age)} old, acted {ago(q)} ago"
                add(kind, m['name'], t['id'], f"{t['title']} ({why}, not in the roster)", why)
        listed = {s['label'] for s in roster.get('agent_services', []) if s['machine'] == m['name']}
        for s in m['services']:
            if s['label'] not in listed:
                add('UNLISTED', m['name'], s['label'], f"{s['label']} runs {s['program']} "
                                                        f"({'loaded' if s['loaded'] else 'not loaded'})",
                    f"runs {s['program']}")
        found = {t['id'] for t in m['threads']}
        for r in roster.get('owners', []) + roster_leads(roster) + roster.get('desks', []) + roster.get('timers', []):
            if r['machine'] == m['name'] and r['thread'] not in found:
                add('MISSING', m['name'], r['thread'], f"{r['title']} is not an unsettled thread here",
                    'not an unsettled thread here')
    for house, n in sorted(jobs.items()):
        if n > MAX_JOBS:
            add('OVER', '*', house, f"{house}: {n} jobs open, at most {MAX_JOBS} per house (ARCHITECTURE section 9)",
                f"{house}: {n} jobs open, at most {MAX_JOBS} per house")
    return out


def fleet(roster, open_db=open_db, list_services=services, list_leases=None, silent_min=SILENT_MIN,
          stalled_min=STALLED_MIN, zombie_min=ZOMBIE_MIN):
    """Every machine read at once (each is an ssh round trip or two), then flags (--check) and warnings (never
    --check yet). `list_leases` (main passes machine_leases) adds each machine's leases and the OVERLAP warnings."""
    ms = roster['machines']
    with ThreadPoolExecutor(max(1, len(ms))) as ex:
        machines = list(ex.map(lambda m: read_machine(m, roster, open_db, list_services, list_leases), ms))
    fl = flags(machines, roster)
    sleeps = {m['name']: m['sleeps'] for m in machines}
    found = {t['id'] for m in machines for t in m['threads'] if t['kind'] == 'OWNER'}
    owners = roster.get('owners', [])
    return {'at': NOW.strftime('%Y-%m-%dT%H:%MZ'), 'owners_in_roster': len(owners),
            'owners_found': sum(o['thread'] in found for o in owners),
            'owners_awake': sum(o['thread'] in found and not sleeps.get(o['machine'], True) for o in owners),
            'jobs': sum(t['kind'] == 'JOB' for m in machines for t in m['threads']),
            'chats': sum(t['kind'] == 'CHAT' for m in machines for t in m['threads']),
            'machines': machines, 'flags': fl,
            'unread': [m['name'] for m in machines if not m['reachable']]
                      + [m['name'] + ' services' for m in machines if m.get('services_error')],
            'lanes': sum(len(lanes_of(m)) for m in machines),
            'relay_line': {'items': RELAY_ITEMS, 'runs': RELAY_RUNS, 'how': RELAY_HOW},
            'warnings': overlaps(machines) + lane_warnings(machines, silent_min, stalled_min, zombie_min)}


def render(d):
    lines = [f"fleet {NOW.strftime('%H:%MZ')}: {d['owners_found']} of {d['owners_in_roster']} owners, {d['jobs']} jobs, {d.get('chats', 0)} chats, "
             f"{len(d['flags'])} flags, {sum(m['reachable'] for m in d['machines'])} of {len(d['machines'])} machines "
             f"read, owners on a machine that never sleeps: {d['owners_awake']} of {d['owners_in_roster']}"]
    if 'relay_line' in d:
        r = d['relay_line']
        lines.append(f"lanes: {d['lanes']} (threads and active helpers) · relay line: over {r['items']} items or "
                     f"{r['runs']} runs → siso-chain relay-pack, then a fresh thread")
    for m in d['machines']:
        if not m['reachable']:
            lines.append(f"{m['name']}: unreachable ({m['error']})")
            continue
        lines.append(f"{m['name']}: {len(m['threads'])} threads, {m['helpers']} helper threads")
        order = {'OWNER': 0, 'LEAD': 1, 'MEMBER': 2, 'DESK': 3, 'TIMER': 4, 'JOB': 5, 'CHAT': 6}
        for t in sorted(m['threads'], key=lambda t: (order[t['kind']], t['quiet_min'] or 0)):
            lines += lane_lines(t)
        helpers = sorted(m.get('helper_lanes') or [], key=lambda t: (not t['working'], t['quiet_min'] or 0))
        for t in helpers[:HELPERS_SHOWN]:
            lines += lane_lines(t)
        if len(helpers) > HELPERS_SHOWN:
            lines.append(f"  HELPER and {len(helpers) - HELPERS_SHOWN} more active helper threads (--json lists them)")
        for lease in m.get('leases_unmatched') or []:
            lines.append(f"  LEASE  {str(lease.get('owner'))[:28]:28} {claim_text(lease)}"[:140])
        if m.get('leases_error'):
            lines.append(f"  LEASE  could not list leases ({m['leases_error']})"[:140])
        for s in m['services']:
            lines.append(f"  SVC   {s['label'][:40]:40} {s['program'][:30]:30} {'loaded' if s['loaded'] else 'not loaded'}")
        if m.get('services_error'):
            lines.append(f"  SVC   could not list services ({m['services_error']})")
    lines.append(f"flags: {len(d['flags'])}")
    for f in d['flags']:
        lines.append(f"  {f['kind']:9} {f['machine']:9} {f['text']}"[:200])
    if 'warnings' in d:
        lines.append(f"warnings: {len(d['warnings'])} (shown, not in --check yet)")
        for w in d['warnings']:
            lines.append(f"  {w['kind']:9} {w['machine'][:12]:12} {w['text']}"[:140])
    return lines


HELPERS_SHOWN = 10


def claim_text(lease):
    paths = lease.get('paths') or []
    more = f" (+{len(paths) - 2})" if len(paths) > 2 else ''
    return f"{L.canonical_repo(lease.get('repo'))} {','.join(paths[:2])}{more}"


def lane_lines(t):
    """A lane's line, and under it (when there is one) its branch, size against the relay line and claimed paths."""
    state = 'working' if t['working'] else 'idle'
    line = (f"  {t['kind']:5} {str(t['house'])[:14]:14} {(t['title'] or "(a person's own thread)")[:56]:56} {state:7} "
            f"{ago(t['quiet_min']):>6}  {t['provider'] or '?'}/{t['model'] or '?'}")
    out = [line[:140]]
    items, runs = t.get('items') or 0, t.get('runs') or 0
    over = items > RELAY_ITEMS or runs > RELAY_RUNS
    branch = t.get('branch') or ''
    claims = t.get('claims') or []
    if branch not in TRIVIAL_BRANCHES or claims or over:
        bits = [branch] if branch not in TRIVIAL_BRANCHES else []
        bits.append(f"{items} items/{runs} runs" + (' past the relay line' if over else ''))
        bits += [f"claims {claim_text(c)}" for c in claims[:2]]
        out.append(f"        ↳ {' · '.join(bits)}"[:140])
    return out


def render_owner_steps(steps):
    """⛔ lines: what only the owner can do, each followed by its exact commands. Lines fit 140 characters."""
    if not steps:
        return ['owner steps: none']
    out = [f"owner steps: {len(steps)} (⛔ pairing codes and keys are {OWNER}'s; this tool never makes them)"]
    for s in steps:
        out.append(f"  ⛔ {s['kind']:6} {s['text']}"[:140])
        out += [f"      $ {c}"[:140] for c in s['cmds']]
    return out


def verdict(d):
    if d['flags']:
        return 1, f"FAIL: {len(d['flags'])} flags"
    if d['unread']:
        return 2, f"BLOCKED: could not read {', '.join(d['unread'])}"
    return 0, 'PASS'


def int_flag(argv, name, default):
    if name in argv and argv.index(name) + 1 < len(argv):
        try:
            return int(argv[argv.index(name) + 1])
        except ValueError:
            pass
    return default


def main(argv=sys.argv[1:]):
    roster = json.load(open(ROSTER, encoding='utf-8'))
    with ThreadPoolExecutor(4) as ex:   # the machines, the tailnet, the ssh matrix and the merge gates are independent
        net = ex.submit(tailnet.network, roster)
        reach = None if '--no-reach' in argv else ex.submit(reach_matrix, roster, '--reach-refresh' in argv)
        gates = None if '--no-checks' in argv else ex.submit(required_checks, roster, '--checks-refresh' in argv)
        d = fleet(roster, list_leases=None if '--no-leases' in argv else machine_leases,
                  silent_min=int_flag(argv, '--silent-min', SILENT_MIN),
                  stalled_min=int_flag(argv, '--stalled-min', STALLED_MIN),
                  zombie_min=int_flag(argv, '--zombie-min', ZOMBIE_MIN))
        d['network'] = net.result()   # shown, never a flag: a phone or an old box offline is not a fault
        d['reach'] = reach.result() if reach else None
        d['required_checks'] = gates.result() if gates else None
    d['owner_steps'] = owner_steps(d['network'], d['reach'], roster, d['required_checks'])
    if '--json' in argv:
        print(json.dumps(d, ensure_ascii=False, indent=1))
    else:
        print('\n'.join(render(d) + tailnet.render(d['network']) + render_gates(d['required_checks'])
                        + render_owner_steps(d['owner_steps'])))
    if '--check' in argv:
        rc, line = verdict(d)
        print(line)
        return rc
    return 0


if __name__ == '__main__':
    sys.exit(main())
