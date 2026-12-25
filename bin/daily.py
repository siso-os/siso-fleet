#!/usr/bin/env python3
"""The factory's morning: measure, keep the numbers in git, and put one page per house where the owner reads.

Usage: daily.py [--no-measure] [--no-publish]
Runs at 06:30Z from the laptop's `factory-daily.timer` (the laptop holds T3's database, which `asks.py` reads).
  1. `bin/factory measure` (each source on its own; one that can't be read never stops the rest)
  2. on detached installs keeps one private atomic measurements.json snapshot. On main commits only factory/{ship-times,releases,fixed-twice,asks,agent-ready,ci-profile}.json and pushes, so every day's
     numbers stay in history (fetch and merge first, like bin/row.py; three tries)
  3. writes the page: per house what reached LIVE yesterday, what broke, what waits to deploy, each lane's Next,
     what waits on the owner, and any lane's `Night:` line (or "no night line"); then the factory's own numbers (stopped lanes, calls to Agent Zero, asks not his, the Ultra plan left per `agy usage`),
     unlanded work per house (merged in 24 h, ready, drafts, owner idle),
     how fast work landed in each repo yesterday beside the week before (bin/ship-times.py),
     and the cost per clean PR per house from `bin/pr-cost.py --json`. An input that is missing, unreadable or over
     36 h old shows as UNKNOWN with its age or why, never as zero or "none seen" (INV-11)
  4. publishes it with `siso-read` to https://read.sisolabs.space/factory-today/ (behind Access, the owner only) and a
     dated copy at /factory-daily/<date>/, then checks the page answers signed-out with Access's 302
Counts, times, PR numbers and labels only: no client words, logins or production data (decision 25).
Each run is one line in ~/SISO_Workspace/_data/scratch/factory-board/daily.jsonl: the "arrived two mornings
running" check reads it.
"""
import glob, hashlib, importlib.util, json, os, platform, re, shutil, subprocess, sys, tempfile
from datetime import datetime as D, timedelta, timezone
from statistics import median

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

B = os.path.dirname(os.path.realpath(__file__))
R = os.path.dirname(B)
NOW = D.now(timezone.utc)
YDAY = (NOW - timedelta(days=1)).strftime('%Y-%m-%d')
DATA = [f'factory/{n}.json' for n in ('ship-times', 'releases', 'fixed-twice', 'asks', 'agent-ready', 'ci-profile')]
CONFIG = fleet_overlay.load('daily')
OWNER = fleet_overlay.load('fleet_overlay').get('owner', 'Owner')   # as it stands in intent.json's keys, a lane's `Needs:` line and siso-reap's counts
WAITS_ONLY, WAITS = f'waitingOnlyOn{OWNER}', f'waitingOn{OWNER}'
HOUSES = CONFIG.get('houses', [])   # each one's name, its repo, and how its lanes' names start; SISO comes last by itself
CI_REPO = {**{h['name']: h['repo'] for h in HOUSES}, 'SISO': 'sisodias/siso'}   # bin/ci-profile.py
OUT_DIR = os.path.expanduser('~/SISO_Workspace/_data/scratch/factory-board')
LOG = os.path.join(OUT_DIR, 'daily.jsonl')
STATUS = os.path.join(OUT_DIR, 'status.json')
LATEST = os.path.join(OUT_DIR, 'daily-latest.md')
QUOTA_LOG = os.path.join(OUT_DIR, 'ai-quota.jsonl')   # one `agy usage` reading per run (designs/land-os/SPEC.md §5b)
INTENT = os.path.expanduser(CONFIG.get('intent', '~/.local/state/siso/intent.json'))   # the live list of what waits on the owner (same file as bin/siso-map.mjs)
REAP = os.path.join(B, 'siso-reap')   # the review backlog (factory/reaper/README.md)
WEEK = 'Gemini Models / Weekly Limit Remaining'
READ = os.path.expanduser('~/Projects/siso/agents/harness/read/siso-read.mjs')   # siso-fleet-update keeps this copy at main; the lane it named before is gone
OK = {'ok', 'PASS'}
STALE_H = 36   # a measured input older than this is UNKNOWN on the page, with its age (INV-11)
STATUS_SCHEMA = 'factory-daily-status/1'
RECEIPT_SCHEMA = 'factory-outcome-receipt/1'
git = lambda *a: subprocess.run(['git', '-C', R, *a], capture_output=True, text=True)


def _canonical_sha256(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(',', ':')).encode('utf-8')).hexdigest()


def build_outcome_receipt(day, cutoff, recorded_at, stages, failed_stage, error, night=None, landing=None):
    """Build a deterministic, machine-checkable outcome receipt for daily runs (backward-compatible additive field)."""
    night_rows = list(night or [])
    landing_rows = list(landing or [])
    night_state = 'missing' if (not night_rows or all('no night line' in r for r in night_rows)) else 'present'
    owner_checks = {}   # the overlay's `owner_check`: the house whose owner line the receipt vouches for, and the check's name
    if CONFIG.get('owner_check'):
        house, name = CONFIG['owner_check']['house'], CONFIG['owner_check']['name']
        row = next((r for r in landing_rows if house in r), None)
        if row is None:
            owner_checks[name] = 'absent'
        elif 'owner ' in row and 'owner status UNKNOWN' not in row:
            owner_checks[name] = 'known'
        else:
            owner_checks[name] = 'unknown'
    body = {
        'schema': RECEIPT_SCHEMA,
        'subject': 'factory-daily',
        'day': day,
        'cutoff_at': cutoff,
        'recorded_at': recorded_at,
        'ok': failed_stage is None,
        'status': 'ok' if failed_stage is None else 'failed',
        'failed_stage': failed_stage,
        'error': error,
        'stages': stages,
        'checks': {
            'measure': (stages.get('measure') or {}).get('status', 'unknown'),
            'render': (stages.get('render') or {}).get('status', 'unknown'),
            'publish': (stages.get('publish') or {}).get('status', 'unknown'),
            'night_line': night_state,
            **owner_checks,
        },
    }
    return {**body, 'receipt_sha256': _canonical_sha256(body)}


def verify_outcome_receipt(receipt):
    """Return (True, 'ok') when receipt matches schema and SHA-256 digest, else (False, reason)."""
    if not isinstance(receipt, dict):
        return False, 'receipt is not an object'
    if receipt.get('schema') != RECEIPT_SCHEMA:
        return False, f"unexpected schema: {receipt.get('schema')}"
    got = receipt.get('receipt_sha256')
    if not isinstance(got, str) or not re.fullmatch(r'[0-9a-f]{64}', got):
        return False, 'missing or invalid receipt_sha256'
    body = {k: v for k, v in receipt.items() if k != 'receipt_sha256'}
    if got != _canonical_sha256(body):
        return False, 'receipt_sha256 mismatch'
    if receipt.get('status') not in ('ok', 'failed'):
        return False, f"invalid status: {receipt.get('status')}"
    if receipt.get('ok') != (receipt.get('status') == 'ok'):
        return False, 'inconsistent ok/status'
    return True, 'ok'


def atomic_write_text(path, text):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f'.{os.path.basename(path)}.', dir=parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.lexists(tmp):
            os.unlink(tmp)
        raise


def load_status(status_file=None, log_file=None):
    """Read atomic publication/attempt status, seeding last_published from daily.jsonl if status.json is new."""
    sf = status_file or STATUS
    lf = log_file or LOG
    st = {}
    try:
        with open(sf, encoding='utf-8') as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            st = raw
    except (OSError, ValueError):
        st = {}
    if not st.get('last_published') and lf and os.path.exists(lf):
        try:
            with open(lf, encoding='utf-8') as f:
                lines = f.read().splitlines()
            for line in reversed(lines):
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get('arrived') is True and row.get('day'):
                    pub = {
                        'day': row['day'],
                        'cutoff_at': row.get('cutoff_at') or row.get('at'),
                        'published_at': row.get('at'),
                        'page': row.get('page'),
                        'check': row.get('check'),
                    }
                    st['last_published'] = pub
                    if not st.get('last_success'):
                        st['last_success'] = {
                            'day': row['day'],
                            'cutoff_at': row.get('cutoff_at') or row.get('at'),
                            'at': row.get('at'),
                            'page': row.get('page'),
                            'numbers': row.get('numbers'),
                            'published': True,
                        }
                    break
        except OSError:
            pass
    return st


def timer_health(read_unit=None, system=None):
    """Read factory-daily.service and factory-daily.timer state separately from publication freshness."""
    sysname = system or platform.system()
    if sysname != 'Linux':
        return {'available': False, 'status': 'unsupported',
                'reason': f'systemd user timer unsupported on {sysname}'}
    argv = ['systemctl', '--user', 'show', 'factory-daily.service', 'factory-daily.timer',
            '-p', 'Id,ActiveState,SubState,Result,ExecMainStatus,ExecMainExitTimestamp,NextElapseUSecRealtime',
            '--no-pager']
    try:
        r = read_unit(argv) if read_unit else subprocess.run(argv, capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError) as e:
        return {'available': False, 'status': 'unavailable',
                'reason': f'systemctl unavailable ({type(e).__name__})'}
    if r.returncode != 0 and not (r.stdout or '').strip():
        return {'available': False, 'status': 'unavailable',
                'reason': f'systemctl exited {r.returncode}'}
    units = {}
    cur = {}
    for line in (r.stdout or '').splitlines() + ['']:
        if not line.strip():
            if cur.get('Id'):
                units[cur['Id']] = cur
            cur = {}
            continue
        if '=' in line:
            k, v = line.split('=', 1)
            cur[k.strip()] = v.strip()
    svc = units.get('factory-daily.service') or {}
    tmr = units.get('factory-daily.timer') or {}
    if not svc and not tmr:
        return {'available': False, 'status': 'unavailable', 'reason': 'factory-daily units not loaded'}
    svc_state = svc.get('ActiveState') or 'unknown'
    svc_result = svc.get('Result') or 'unknown'
    tmr_state = tmr.get('ActiveState') or 'unknown'
    exit_raw = svc.get('ExecMainStatus') or ''
    exit_code = int(exit_raw) if exit_raw.isdigit() else None
    failed = svc_state == 'failed' or (svc_result not in ('success', 'unknown', '') and exit_code not in (None, 0))
    return {
        'available': True,
        'status': 'failed' if failed else 'ok',
        'service_state': svc_state,
        'service_result': svc_result,
        'last_exit_status': exit_code,
        'last_exit_at': svc.get('ExecMainExitTimestamp') or None,
        'timer_state': tmr_state,
        'next_trigger': tmr.get('NextElapseUSecRealtime') or None,
        'reason': None,
    }


def publication_line(status=None):
    st = status if status is not None else load_status()
    lp = st.get('last_published') if isinstance(st, dict) else None
    if not isinstance(lp, dict) or not lp.get('day'):
        return f"- **Last successful publication:** {unknown('no recorded successful publication yet')}."
    cutoff = lp.get('cutoff_at') or lp.get('published_at') or 'unknown'
    pub_at = lp.get('published_at') or 'unknown'
    return f"- **Last successful publication:** day {lp['day']} (cutoff {cutoff}; published {pub_at})."


def timer_health_line(health=None):
    h = health if health is not None else timer_health()
    if not isinstance(h, dict) or not h.get('available'):
        why = (h or {}).get('reason') or (h or {}).get('status') or 'unavailable'
        return f"- **Timer health (factory-daily):** {unknown(why)}."
    extra = f", exit {h['last_exit_status']}" if h.get('last_exit_status') is not None else ''
    return (f"- **Timer health (factory-daily):** timer {h['timer_state']}; "
            f"service {h['service_state']} (result {h['service_result']}{extra}).")


def load(name):
    try:
        return json.load(open(os.path.join(R, 'factory', name), encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def read(name, now=None):
    """(data, None), or ({}, why) when the file is missing, unreadable or older than STALE_H by its measured_at.
    Unknown is neither up nor down (INV-11): the page then says UNKNOWN with the why, never zero or "none"."""
    path = os.path.join(R, 'factory', name)
    try:
        with open(path, encoding='utf-8') as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}, f'{name} missing'
    except (OSError, ValueError) as e:
        return {}, f'{name} unreadable ({type(e).__name__})'
    try:
        at = D.fromisoformat(d['measured_at'].replace('Z', '+00:00'))
    except (KeyError, TypeError, ValueError, AttributeError):
        at = D.fromtimestamp(os.path.getmtime(path), timezone.utc)
    age = ((now or NOW) - at).total_seconds() / 3600
    if age > STALE_H:
        return {}, f'{name} is {age:.0f} h old'
    return d, None


def unknown(why):
    return f'UNKNOWN ({why})'


def save_measurements(root, path):
    """Cache the six collector outputs together. Preserve ages even for legacy undated data."""
    files = {}
    for rel in DATA:
        src = os.path.join(root, rel)
        if not os.path.isfile(src) or os.path.islink(src):
            continue
        with open(src, encoding="utf-8") as f:
            files[rel] = {"mtime": os.fstat(f.fileno()).st_mtime, "data": json.load(f)}
    if not files:
        raise ValueError("no measurement files")
    atomic_write_text(path, json.dumps({"schema": "factory-measurements/1", "files": files}) + "\n")


def read_snapshot(root, cache):
    if os.path.islink(cache) or any(os.path.islink(os.path.join(root, rel)) for rel in DATA):
        raise ValueError("refusing a redirected measurement input")
    with open(cache, encoding="utf-8") as f:
        doc = json.load(f)
    if doc["schema"] != "factory-measurements/1":
        raise ValueError("unknown measurements schema")
    for rel in DATA:
        if rel not in doc["files"]:
            continue
        item = doc["files"][rel]
        dest = os.path.join(root, rel)
        atomic_write_text(dest, json.dumps(item["data"]))
        os.utime(dest, (item["mtime"], item["mtime"]))


def keep_numbers():
    """Commit the data files only on clean main, and push. Never mutate detached release checkouts or feature branches."""
    branch = git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
    if branch != 'main':
        return f'skipped ({branch or "unknown"})'
    changed = [p for p in DATA if git('diff', '--quiet', '--', p).returncode]
    if not changed:
        return 'no change'
    for _ in range(3):
        git('fetch', '-q'); git('merge', '-q', '--no-edit', 'origin/main')
        git('add', '--', *changed)
        git('commit', '-q', '-m', f'factory: daily numbers {NOW:%Y-%m-%d}\n\n'
            'Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>', '--', *changed)
        if git('push', '-q').returncode == 0:
            return git('rev-parse', '--short', 'HEAD').stdout.strip()
        git('reset', '-q', '--soft', 'HEAD~1')
    return 'push failed'


def clean(s):
    return re.sub(r'\s+', ' ', str(s if s is not None else '').replace('**', '')).strip()


def intent_waits(path=None):
    """(only_on_owner, wider_count, why) from intent.json, the rule of bin/siso-map.mjs parseIntent: the list is
    WAITS_ONLY when it has items, else WAITS; the wider count is shown only beside a non-empty
    first list. why is set (and the list empty) when the file is missing, unreadable or not the expected shape,
    so an unread list is never an empty one."""
    path = path or INTENT
    try:
        with open(path, encoding='utf-8') as f:
            j = json.load(f)
    except FileNotFoundError:
        return [], 0, f'{path} is missing'
    except (OSError, ValueError) as e:
        return [], 0, f'{path} is unreadable ({type(e).__name__})'
    keys = (WAITS_ONLY, WAITS)
    if not isinstance(j, dict) or not any(isinstance(j.get(k), list) for k in keys) \
            or any(k in j and not isinstance(j[k], list) for k in keys):
        return [], 0, f'{path} is not the expected shape (no list under {WAITS_ONLY} or {WAITS})'

    def rows(v):
        out = []
        for x in v if isinstance(v, list) else []:
            if not isinstance(x, dict):
                continue
            text = clean(x.get('ask') or x.get('title') or '')
            if text:
                out.append((' · '.join(clean(x[k]) for k in ('id', 'type') if x.get(k)), text, clean(x.get('cost') or '')))
        return out
    only, wide = rows(j.get(WAITS_ONLY)), rows(j.get(WAITS))
    return (only, len(wide), None) if only else (wide, 0, None)


def waits_lines(his, path=None):
    """The "Waits on you" lines: intent.json's list, then the lane files' `Needs: <owner>:` lines beside it."""
    items, wider, why = intent_waits(path)
    md = []
    if why:
        md.append(f'- **UNKNOWN: the list of what waits on you could not be read:** {why}. This is not "nothing".')
    for label, text, cost in items:
        md.append(f'- **{label}:** {text}' + (f' [{cost}]' if cost else '') if label else
                  f'- {text}' + (f' [{cost}]' if cost else ''))
    if wider:
        md.append(f'- {wider} wait on the wider list (intent.json `{WAITS}`), counting these.')
    md += [f'- **{n[len(OWNER) + 1:].strip()}** ({lane}, lane file)' for lane, n in his]
    if not md:
        md = [f'- Nothing (intent.json read, both lists empty; no lane asks for {OWNER}).']
    return md


def backlog_line(get=None):
    """One line of counts from the review backlog (`siso-reap stats --json`). Counts only, never an item's title: this
    page is on the web behind a sign-in, and the titles name exposures. A backlog that cannot be read is UNKNOWN."""
    try:
        d = get() if get else json.loads(subprocess.run([REAP, 'stats', '--json'], capture_output=True, text=True,
                                                         timeout=20, check=True).stdout)
        revs = d['reviews']
        if not isinstance(revs, list) or not all(isinstance(r, dict) for r in revs):
            raise ValueError('`reviews` is not a list of reviews')
        left = sum(r['items'] - r['done'] - r['dropped'] for r in revs)
        top = sum((r.get('open_by_priority') or {}).get('P1', 0) for r in revs)
        his = sum(r[f'needs_{OWNER.lower()}_open'] for r in revs)
        broken = len(d.get('broken') or [])
        if not all(isinstance(v, int) and v >= 0 for v in (left, top, his)):
            raise ValueError('a count is not a whole number')
    except Exception as e:
        return (f'- **Review backlog: UNKNOWN** ({type(e).__name__}: {clean(e)[:120]}). This is not "none"; '
                f'`siso-reap status` shows why.')
    if not revs:
        return ('- Review backlog: no review is published.' if not broken else
                f'- **Review backlog: UNKNOWN** ({broken} review folder{"" if broken == 1 else "s"} could not be read). '
                f'This is not "none"; `siso-reap status` shows why.')
    line = (f'- **Review backlog:** {left} findings open ({top} top priority); {his} need you: a physical or '
            f'credential step, money, a message sent as you or an irreversible deletion.')
    return line + (f' **{broken} review folder{"" if broken == 1 else "s"} could not be read.**' if broken else '')


def house_of(lane):
    return next((h['name'] for h in HOUSES if lane.startswith(tuple(h['lanes']))), 'SISO')


def lanes():
    out = []
    for f in sorted(glob.glob(os.path.join(R, 'factory', 'lanes', '*.md'))):
        head = open(f, encoding='utf-8').read().split('\n## ')[0]
        get = lambda k: (re.search(rf'^{k}: (.*)$', head, re.M) or [None, ''])[1].strip()
        if re.match(r'^(closed|retired|archived)\b', get('Status'), re.I):
            continue
        name = os.path.basename(f)[:-3]
        out.append({'lane': name, 'house': house_of(name), 'next': get('Next'), 'night': get('Night'),
                    'needs': re.findall(r'^Needs: (.+)$', head, re.M)})
    return out


def prs(nums, n=12):
    nums = sorted(nums, key=int)
    return ', '.join(f'#{x}' for x in nums[:n]) + (f' and {len(nums) - n} more' if len(nums) > n else '')


def closed_night_count():
    """Count closed/retired/archived lane files that still carry a stale Night: entry."""
    count = 0
    for f in sorted(glob.glob(os.path.join(R, 'factory', 'lanes', '*.md'))):
        with open(f, encoding='utf-8') as fh:
            head = fh.read().split('\n## ')[0]
        status = (re.search(r'^Status: (.*)$', head, re.M) or [None, ''])[1].strip()
        if re.match(r'^(closed|retired|archived)\b', status, re.I) and re.search(r'^Night: .+', head, re.M):
            count += 1
    return count


def night_lines(ls, closed_stale=None):
    """A lane's `Night:` line (the machines lane's `machines-night-write.timer` writes one at 06:20Z: runs finished on
    the Mini, runs started on the laptop, longest queue wait, the laptop's worst reading), as page lines."""
    lines = [f"- {l['lane']}: {l['night']}" for l in ls if l['night']]
    if lines:
        return lines
    if closed_stale:
        noun = 'lane' if closed_stale == 1 else 'lanes'
        return [f'- no night line ({closed_stale} closed {noun} still hold a stale Night: entry; machines-night-write.timer not installed — see docs/agent-runtime.md)']
    return ['- no night line']


def links_line():
    """`links: N fine, soonest <machine> in D days`, or the link in trouble, from bin/t3-link-renew's own summary().
    A link nobody could read shows as "could not look", never as zero."""
    try:
        from importlib.machinery import SourceFileLoader
        return SourceFileLoader('t3_link_renew', os.path.join(B, 't3-link-renew')).load_module().summary()
    except Exception as e:
        return f'links: could not look (t3-link-renew failed: {type(e).__name__})'


def fleet_block(get=None, links=None):
    """The fleet header from `fleet.py`'s own function, then each flag, at most 5. A flag shows its kind, machine,
    a short thread id or service label and why: never a thread's title, which can hold a client's words (decision 25).
    A machine nobody could read shows as "could not look", never as zero. Then the T3 links line (live only when
    the fleet is read live; a test that injects `get` passes `links` too, or gets no line)."""
    links = links or (links_line if get is None else (lambda: None))
    tail = lambda: [l for l in (links(),) if l] + ['']
    try:
        sys.path.insert(0, B)
        import fleet
        d = get() if get else fleet.fleet(json.load(open(fleet.ROSTER, encoding='utf-8')))
    except Exception as e:
        return ['## The fleet', '', f'- could not look: fleet.py failed ({type(e).__name__})', ''] + tail()
    md = ['## The fleet', '', f"- {fleet.render(d)[0]}"]
    md += [f"- **{m['name']}:** could not look ({m['error']})" for m in d['machines'] if not m['reachable']]
    for f in d['flags'][:5]:
        name = f['name'] if f['kind'] in ('UNLISTED', 'OVER') else (f['name'] or '')[-8:]
        md.append(f"- {f['kind']} {f['machine']} `{name}`: {f.get('why') or ''}".rstrip(': '))
    if len(d['flags']) > 5:
        md.append(f"- and {len(d['flags']) - 5} more (`bin/factory fleet`)")
    return md + [''] + tail()


def mini_disk_line(read=None):
    """The Mini's disk alarm: `mini-disk-floor` (launchd, hourly) writes disk-floor.low when the Mini is still under
    25 GB free after clearing the safe tiers. The line shows only then, or "could not look" when the Mini is unread."""
    try:
        env = dict(os.environ, GIT_PAGER='cat', PAGER='cat', LESS='-FRX')
        txt = read() if read else subprocess.run(
            ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=10', CONFIG.get('mini') or 'mac-mini',
             'export GIT_PAGER=cat PAGER=cat LESS=-FRX; cat ~/.local/state/machines/disk-floor.low 2>/dev/null; true'],
            capture_output=True, text=True, timeout=20, check=True, stdin=subprocess.DEVNULL, env=env).stdout
    except Exception as e:
        return [f'- **Mini disk:** could not look ({type(e).__name__}).']
    txt = txt.strip()
    return [f'- **Mini disk low:** {txt[:220]}'] if txt else []


def down_line(read=None):
    """What `keep-check` finds down. Nothing else runs it since zero-wake was switched off on 15 Dec, so eleven things were down
    on 22 Dec and nobody had been told. Disk space has its own lines."""
    try:
        r = read() if read else subprocess.run([os.path.join(R, 'bin/keep-check'), '--json'], capture_output=True, text=True,
                                               timeout=180, stdin=subprocess.DEVNULL).stdout
        items = json.loads(r)['items']
    except Exception as e:
        return [f'- **Down now:** could not look ({type(e).__name__}).']
    down = [i for i in items if i['ok'] is False and i['kind'] != 'disk']
    unread = sum(i['ok'] is None for i in items)
    if not down and not unread:
        return []
    names = [f"{os.path.basename(i['name'].rstrip('/'))} on the {i['machine']} ({i['seen'][:40]})" for i in down[:6]]
    names += [f'and {len(down) - 6} more'] * (len(down) > 6) + [f'{unread} not read'] * (unread > 0)
    return [f'- **Down now:** {len(down)} of {len(items)} things people rely on: ' + '; '.join(names) + '. `bin/keep-check` says who each one hurts.']


def access_line(read=None):
    """Logins `siso access check` finds broken. On 22 Dec the disk cleaner removed wrangler, so no agent on the laptop could
    deploy; nothing looked, and the next morning this page failed to publish."""
    try:
        said = read() if read else subprocess.run(['siso', 'access', 'check'], capture_output=True, text=True, timeout=90,
                                                  stdin=subprocess.DEVNULL).stdout
        rows = [r for r in said.splitlines() if re.match(r'(ok|-|FAIL) ', r)]
        if not rows:
            raise ValueError
    except Exception as e:
        return [f'- **Logins agents use:** could not look ({type(e).__name__}).']
    bad = [r[5:] for r in rows if r.startswith('FAIL')]
    return [f"- **Logins agents cannot use:** {'; '.join(bad)}. `siso access <name>` shows how each should work."] if bad else []


AUDITED = ('sisodias/siso-omarchy', 'sisodias/siso', 'siso-os/siso-ecosystem', *CONFIG.get('audited', []))


def red_merges_line(read=None, now=None):
    """Merges of the last day whose required check had not passed. `factory audit-merges` could tell since 14 Dec, and nothing ran it."""
    since = ((now or NOW) - timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%SZ')
    read = read or (lambda repo: subprocess.run([sys.executable, os.path.join(R, 'bin/audit-merges.py'), repo, '--limit', '60', '--since', since, '--json'],
                                                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL).stdout)
    said, unread = [], []
    for repo in AUDITED:
        name = repo.split('/')[1]
        try:
            red = [f"#{m['number']}" for m in json.loads(read(repo))['merges'] if m['red'] and m['merged_at'] >= since]
        except Exception:
            unread.append(name)
            continue
        if red:
            said.append(f"{name} {len(red)} ({', '.join(red[:4])}{f' and {len(red) - 4} more' if len(red) > 4 else ''})")
    said += [f"could not read {', '.join(unread)}"] * bool(unread)
    return [f"- **Merged without a green check, last day:** {'; '.join(said)}. `factory audit-merges <repo>` says which check."] if said else []


def laptop_disk_line(usage=None, floor_gb=25):
    """The laptop's disk alarm: daily.py runs on the laptop, so it reads /home directly. Shows only under 25 GB free
    (3 Dec: 17 GB fell to 11.4 GB unflagged; snapper snapshots hold deleted data for up to 2 days)."""
    try:
        free = (usage or shutil.disk_usage)('/home').free / 1e9
    except Exception as e:
        return [f'- **Laptop disk:** could not look ({type(e).__name__}).']
    if free >= floor_gb:
        return []
    return [f'- **Laptop disk low:** {free:.1f} GB free on /home (floor {floor_gb} GB). '
            'Biggest holders first: `sudo snapper -c siso list`, `du -xsh ~/*_Workspace/*` (skill disk-cleanup).']


def learn_score():
    """kit/score/score.py of the release this file is in. Not R: a measuring run points R at a copy without kit/."""
    spec = importlib.util.spec_from_file_location('learn_score', os.path.join(os.path.dirname(B), 'kit', 'score', 'score.py'))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def corrections_line(run=True):
    """Agent quality as one number (decision 101): SISO last-250 correction rate (A + B) from kit/score/score.py.
    A count that could not run says so, and the page still renders."""
    try:
        return learn_score().morning_line(YDAY, run=run)
    except Exception as e:
        return f'- **Corrections:** not counted today (kit/score/score.py failed: {type(e).__name__}).'


MISTAKES = ('-R', 'sisodias/siso-omarchy', '--label', 'repeated-mistake')


def mistake_text(score, rows, group, count, of):
    cases = [r for r in reversed(rows) if r.get('group') == group and r.get('summary')][:8]
    return '\n'.join([f'{OWNER} had to step in for this {count} times in his last {of} messages. The morning job counts it (`kit/score/score.py`) '
                      'and keeps this number current.', '', 'Latest cases, in neutral words:', '',
                      *(f"- {r.get('day') or '?'}: {score.clean_summary(r['summary'])}" for r in cases), '',
                      '**Done when** a design change, a type, a check or a test makes the mistake impossible or catches it. A sentence in a rules '
                      'file does not count. The `correct` skill says how. Link the pull request here and close this; the next morning opens the '
                      'next biggest cause.'])


def hand_on_mistake(rows=None, gh=None):
    """The biggest repeated mistake becomes one issue, so an agent fixes it. One is open at a time, and its count stays
    current. A cause closed in the last 14 days is left out, because the messages counted are older than its fix."""
    try:
        score = learn_score()
        rows = sorted(score.read_jsonl(score.DEFAULT_LABELS) if rows is None else rows, key=lambda r: str(r.get('ts') or ''))
        gh = gh or (lambda *a: subprocess.run(['gh', *a], capture_output=True, text=True, timeout=60, check=True).stdout)
        now = score._window_stats(rows[-score.WINDOW:])
        if now['prompts'] < score.MIN_PROMPTS:
            return '- **Being fixed:** nothing yet, too few messages to judge.'
        title = {g: f'Repeated mistake: {label}' for g, label in score.GROUP_LABELS.items()}
        seen = json.loads(gh('issue', 'list', *MISTAKES, '--state', 'all', '--limit', '50', '--json', 'number,title,state,closedAt'))
        live = next((i for i in seen if i['state'] == 'OPEN'), None)
        if live:
            group = next((g for g in title if title[g] == live['title']), None)
            count = now['by_group'].get(group, 0)
            if group:
                gh('issue', 'edit', str(live['number']), *MISTAKES[:2], '--body', mistake_text(score, rows, group, count, now['prompts']))
            return f"- **Being fixed:** {live['title'].split(': ', 1)[-1]}, {count} of the last {now['prompts']} messages (siso-omarchy #{live['number']})."
        fresh = (NOW - timedelta(days=14)).strftime('%Y-%m-%dT%H:%M:%SZ')
        rest = {i['title'] for i in seen if (i.get('closedAt') or '') >= fresh}
        top = next((t for t in now['top3'] if t['count'] >= 5 and title.get(t['group']) not in (None, *rest)), None)
        if not top:
            return '- **Being fixed:** nothing, no cause came up five times.'
        url = gh('issue', 'create', *MISTAKES, '--title', title[top['group']],
                 '--body', mistake_text(score, rows, top['group'], top['count'], now['prompts'])).strip()
        return f"- **Being fixed:** {top['label']}, {top['count']} of the last {now['prompts']} messages ({url})."
    except Exception as e:
        return f'- **Being fixed:** unknown, the list could not be read ({type(e).__name__}).'


def stopped_line():
    """Lanes stopped with work they can do, from pulse.py; UNKNOWN with the why when pulse cannot be read."""
    try:
        p = json.loads(subprocess.run([sys.executable, os.path.join(B, 'pulse.py'), '--json'],
                                      capture_output=True, text=True, timeout=60).stdout)
        lane_rows = [r for r in p['threads'] if r['name'].startswith('lane ')]
        return f"{sum(bool(r.get('stopped')) for r in lane_rows)} of {len(lane_rows)} at {p['at'][11:]}"
    except Exception as e:
        return unknown(f'pulse failed: {type(e).__name__}')


def landing_read(o):
    """One house's landing numbers: PRs merged in the last 24 h, ready and draft PRs open (gh), and its owner thread's
    idle minutes (`t3 thread show`; 0 while a turn runs). Reports the owner separately when T3 is unavailable."""
    def run(*a):
        r = subprocess.run(list(a), capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise RuntimeError(f'{a[0]} failed: {(r.stderr or r.stdout).strip()[:80]}')
        return json.loads(r.stdout)
    since = (NOW - timedelta(hours=24)).strftime('%Y-%m-%dT%H:%M:%SZ')
    merged = run('gh', 'pr', 'list', '-R', o['repo'], '--state', 'merged', '--search', f'merged:>={since}',
                 '--limit', '500', '--json', 'number')
    open_ = run('gh', 'pr', 'list', '-R', o['repo'], '--state', 'open', '--limit', '500', '--json', 'number,isDraft')
    try:
        t = run('t3', 'thread', 'show', o['thread'], '--messages', '0', '--json').get('thread') or {}
        idle = 0 if t.get('status') == 'running' else (NOW - D.fromisoformat(t['updatedAt'].replace('Z', '+00:00'))).total_seconds() / 60
    except (AttributeError, KeyError, TypeError, ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        idle = None  # A retired or remote owner must not hide independently measured PR counts.
    return {'merged': len(merged), 'ready': sum(not p['isDraft'] for p in open_),
            'drafts': sum(bool(p['isDraft']) for p in open_), 'idle_min': idle}


def landing_block(get=None, owners=None):
    """Unlanded work per house with a `repo` in fleet.json `owners`: merged in 24 h, ready and drafts open, and how
    long the owner thread has been idle (5 Dec: one owner sat idle ten hours over 48 open PRs and nothing noticed).
    A house whose repo or owner cannot be read shows UNKNOWN with its why, never zero (INV-11)."""
    md = ['## Landing (last 24 h)', '']
    rows = owners if owners is not None else [o for o in load('fleet.json').get('owners') or [] if o.get('repo')]
    if not rows:
        return md + [f'- {unknown("fleet.json has no owner with a repo")}', '']
    for o in rows:
        try:
            n = (get or landing_read)(o)
        except Exception as e:
            md.append(f"- **{o['house']}:** {unknown(f'{type(e).__name__}: {e}'[:120])}")
            continue
        m = n['idle_min']
        if m is None:
            reason = clean(o.get('thread_status') or '')
            idle = f'owner status UNKNOWN ({reason} thread)' if reason else 'owner status UNKNOWN'
        else:
            idle = 'owner busy' if m < 1 else f'owner idle {m:.0f} min' if m < 120 else f'owner idle {m / 60:.0f} h'
        md.append(f"- **{o['house']}:** landed {n['merged']} in 24 h · {n['ready']} ready · {n['drafts']} drafts · {idle}")
    return md + ['']


def cost_block(get=None):
    """Cost per clean PR, per house, from `bin/pr-cost.py --json` (Agent OS v2 step 2): dollars per clean PR on the
    active seats' Claude spend, with Codex at proxy rates beside it, and the median lines per PR that keep the headline
    honest. Every figure carries MEASURED or PROXY; anything pr-cost could not read shows UNKNOWN with its why."""
    md = ['## Cost per clean PR (7 days)', '']
    try:
        if get:
            d = get()
        else:
            fixed_path = os.path.join(R, 'factory', 'fixed-twice.json')
            r = subprocess.run([sys.executable, os.path.join(B, 'pr-cost.py'), '--json', '--fixed', fixed_path],
                               capture_output=True, text=True, timeout=900)
            d = json.loads(r.stdout)
    except Exception as e:
        return md + [f'- {unknown(f"pr-cost failed: {type(e).__name__}")}', '']
    show = lambda c, money=False: (
        'n/a' if 'na' in c else unknown(c['unknown']) if 'unknown' in c else
        (f"${c['v']:,.2f}" if money else f"{c['v']:,g}") + f" {c['tag']}")
    for r in d.get('rows') or []:
        h = (d.get('houses') or {}).get(r['house']) or {}
        if 'na' in r['per_clean']:
            md.append(f"- **{r['label']}:** {show(r['merged'])} merged, {show(r['clean'])} clean, "
                      f"median {show(r['median_lines'])} lines.")
            continue
        md.append(f"- **{r['label']}:** {show(r['per_clean'], True)} per clean PR "
                  f"({show(r['clean'])} clean of {show(r['merged'])} merged; active Claude "
                  f"{show(h.get('claude_active', {'unknown': 'no house'}), True)}, retired "
                  f"{show(h.get('claude_retired', {'unknown': 'no house'}), True)}); with Codex "
                  f"{show(r['per_clean_with_codex'], True)}; median {show(r['median_lines'])} lines.")
    md.append(f"- Laptop seats at list price; not read: {(d.get('not_read') or '?').split(';')[0]}. "
              f"Retired list: {d.get('retired_from', '?')}.")
    return md + ['']


def parse_usage(text):
    """`agy usage` lines are 'pool<TAB>limit<TAB>NN%<TAB>reset'. Returns {'pool / limit': {'left': NN, 'resets': iso}};
    a limit shown as 'disabled' or without a percent is left out, never read as 0."""
    out = {}
    for line in text.splitlines():
        cells = [c.strip() for c in line.split('\t')]
        if len(cells) < 3 or not (m := re.fullmatch(r'(\d{1,3})%', cells[2])):
            continue
        out[f'{cells[0]} / {cells[1]}'] = {'left': int(m.group(1)), 'resets': (cells[3:4] or [None])[0] or None}
    return out


def iso(s):
    return D.fromisoformat(s.replace('Z', '+00:00'))


def pace(prev, now, key=WEEK):
    """Hours until `key` reaches 0 at the pace between two readings, or None: no earlier reading of the same window
    (a reset in between starts a new window, not a gain), or no use since."""
    a, b = (prev or {}).get('limits', {}).get(key), now.get('limits', {}).get(key)
    if not (a and b) or a.get('resets') != b.get('resets'):
        return None
    hours = (iso(now['at']) - iso(prev['at'])).total_seconds() / 3600
    used = a['left'] - b['left']
    return round(b['left'] / (used / hours), 1) if hours > 0 and used > 0 else None


def read_quota():
    """The Ultra plan's limits now, from `agy usage` on this laptop (every Neon thread in T3 runs on that plan), appended
    to QUOTA_LOG. Returns (readings, None), or ([], why) when agy gave nothing: unknown, never zero."""
    try:
        r = subprocess.run(['agy', 'usage'], capture_output=True, text=True, timeout=90)
        limits = parse_usage(r.stdout) if r.returncode == 0 else {}
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f'agy usage failed: {type(e).__name__}'
    if not limits:
        return [], 'agy usage showed no limits'
    try:
        rs = [json.loads(l) for l in open(QUOTA_LOG, encoding='utf-8') if l.strip()]
    except (OSError, ValueError):
        rs = []
    rs.append({'at': NOW.strftime('%Y-%m-%dT%H:%M:%SZ'), 'limits': limits})
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(QUOTA_LOG, 'a', encoding='utf-8') as f:
        f.write(json.dumps(rs[-1]) + '\n')
    return rs, None


def quota_line(rs, why):
    """The newest Gemini reading on the Ultra plan, and when the weekly limit runs dry at the pace since a reading at
    least an hour older, if that comes before it resets (SPEC §5b: Neon is the brain in front; builders run on the Claude seats)."""
    if why or not rs:
        return f"- **Ultra plan (Neon) left:** {unknown(why or 'no reading')}."
    now = rs[-1]
    wk, h5 = now['limits'].get(WEEK), now['limits'].get('Gemini Models / Five Hour Limit Remaining')
    if not wk:
        return f"- **Ultra plan (Neon) left:** {unknown('agy usage showed no weekly Gemini limit')}."
    line = f"- **Ultra plan (Neon) left:** weekly {wk['left']}%"
    if wk.get('resets'):
        line += f", resets {iso(wk['resets']).strftime('%d %b %H:%M')}Z"
    if h5:
        line += f"; 5-hour {h5['left']}%"
    # a reading under an hour old moves in 1% steps, so its pace is noise: take the newest one at least an hour back
    prev = next((r for r in reversed(rs[:-1]) if (iso(now['at']) - iso(r['at'])).total_seconds() >= 3600), None)
    hrs = pace(prev, now)
    if hrs is not None and wk.get('resets'):
        dry = iso(now['at']) + timedelta(hours=hrs)
        if dry < iso(wk['resets']):
            line += f". At the pace since the last reading it runs dry {dry.strftime('%d %b %H:%M')}Z, before it resets"
    return line + f" (read at {now['at'][11:16]}Z)."


def ci_line(name, prof, why):
    """The house's CI limiting factor from bin/ci-profile.py: its newest day, or UNKNOWN with why (INV-11)."""
    days = (prof.get('repos') or {}).get(CI_REPO[name]) or {}
    if why or not days:
        return f"- **CI's limiting factor:** {unknown(why or f'ci-profile.json has no {CI_REPO[name]}')}."
    o = days[max(days)]
    nums = f" ({o['runs_per_landed']} workflow runs per landed PR)" if o.get('sampled') else ''
    return f"- **CI's limiting factor:** {o['limiting']}{nums}."


def slowest_tenth(xs):
    """Where the slowest tenth begins."""
    return sorted(xs)[max(0, -(-len(xs) * 9 // 10) - 1)]


def span(mins):
    return f'{mins:.0f} min' if mins < 120 else f'{mins / 60:.1f} h'


def speed_block(yday, ship, why):
    """How fast work lands, per repo, from bin/ship-times.py: yesterday beside the seven days before it. A repo with no numbers is UNKNOWN."""
    md = ['## How fast work lands', '']
    if why:
        return md + [f'- {unknown(why)}.', '']
    typical = lambda xs: span(median(xs)) if xs else '-'
    week = [(D.fromisoformat(yday) - timedelta(days=i)).strftime('%Y-%m-%d') for i in range(1, 8)]
    md += ['| | Landed | Ready to landed, typical | Slowest tenth over | Typical, 7 days before | One check run | Runs thrown away |', '|---|---|---|---|---|---|---|']
    for name, h in (ship.get('houses') or {}).items():
        days = h.get('days') or {}
        d = days.get(yday)
        if d is None or 'ready_mins' not in d:
            md += [f'| {name} | {unknown("not measured")} | | | | | |']
            continue
        ready, before = d['ready_mins'], [m for w in week for m in (days.get(w) or {}).get('ready_mins', [])]
        runs = '-' if not d.get('ci_runs') else f"{d['ci_cancelled']} of {d['ci_runs']}"
        md += [f"| {name} | {d['landed']} | {typical(ready)} | {span(slowest_tenth(ready)) if ready else '-'} | {typical(before)} "
               f"| {typical(d.get('ci_mins') or [])} | {runs} |"]
    return md + ['']


def page(now=None, status=None, timer=None, hand_on=None):
    run_now = now or NOW
    yday = (run_now - timedelta(days=1)).strftime('%Y-%m-%d')
    cutoff = run_now.strftime('%Y-%m-%dT%H:%M:%SZ')
    (rel, rel_why), (asks, asks_why) = read('releases.json', now=run_now), read('asks.json', now=run_now)
    ci, ship = read('ci-profile.json', now=run_now), read('ship-times.json', now=run_now)
    ls = lanes()
    md = [f'# Factory: {yday}', '',
          f'What reached LIVE yesterday ({yday}, UTC), what broke, what waits, and what waits on you. '
          f'Data cutoff {cutoff}; measured {rel.get("measured_at") or unknown(rel_why)}; '
          f'made by `bin/daily.py` with no agent turn.', '']
    his = [(l['lane'], n) for l in ls for n in l['needs'] if n.startswith(f'{OWNER}:')]
    md += ['## Waits on you', '']
    md += waits_lines(his)
    md += [backlog_line()]
    md += ['', '## Overnight', '']
    md += down_line()
    md += access_line()
    md += red_merges_line()
    md += night_lines(ls, closed_stale=closed_night_count())
    md += ['']
    for name in CI_REPO:
        h = rel.get('houses', {}).get(name)
        h_why = rel_why or (None if h is not None else f'releases.json has no {name}')
        h = h or {}
        live = [pr for pr, v in (h.get('live') or {}).items() if (v.get('live') or '').startswith(yday)]
        rels = [r for r in h.get('releases') or [] if r['at'].startswith(yday)]
        bad = [r for r in rels if r['outcome'] not in OK]
        broke = [b for b in h.get('broke') or [] if b['at'].startswith(yday)]
        md += [f'## {name}', '']
        if h_why:
            md += [f'- **Reached LIVE:** {unknown(h_why)}.', f'- **Broke LIVE:** {unknown(h_why)}.']
        else:
            md += [f'- **Reached LIVE:** {len(live)} change{"s" * (len(live) != 1)}'
                   + (f' ({prs(live)})' if live else '') + f', in {len(rels)} release{"s" * (len(rels) != 1)}'
                   + (f', {len(bad)} not ok' if bad else '') + '.']
        if h_why:
            pass   # the UNKNOWN line above stands for Broke LIVE too
        elif broke:
            md += [f'- **Broke LIVE:** {len(broke)}: ' + '; '.join(
                f"{b['sha'][:8]} at {b['at'][11:16]}Z, {b['how']}"
                + (f", put back in {b['restore_min']} min" if b.get('restore_min') else '') for b in broke) + '.']
        else:
            md += ['- **Broke LIVE:** none seen' + (' (nothing checks SISO LIVE yet, register row 26)'
                                                    if name == 'SISO' else '') + '.']
        suites = [s for s in (rel.get('suites') or {}).get(name, []) if (s.get('end') or '').startswith(yday)]
        if suites:
            fails = sum(s['outcome'] != 'PASS' for s in suites)
            md += [f'- **Test suite:** {len(suites)} runs, {fails} failed.']
        wait = h.get('not_live_yet') or []
        md += [f'- **Merged, not LIVE yet:** ' + (unknown(h_why) if h_why else prs([str(x) for x in wait]) if wait
                                                   else 'none') + '.']
        md += [ci_line(name, *ci)]
        a_house = asks.get('houses', {}).get(name)
        day = ((a_house or {}).get('days') or {}).get(yday)
        if asks_why or a_house is None:
            md += [f"- **Asks that reached you:** {unknown(asks_why or f'asks.json has no {name}')}."]
        elif day:
            md += [f"- **Asks that reached you:** {day['asks']}, {day['not_his']} not yours to answer."]
        nx = [l for l in ls if l['house'] == name and l['next']]
        if nx:
            md += ['- **Next, per lane:**'] + [f"  - {l['lane']}: {l['next'][:220]}" for l in nx]
        md += ['']
    stopped = stopped_line()
    calls = unknown(asks_why) if asks_why else (asks.get('calls_to_agent_zero') or {}).get(yday, 0)
    md += ['## The factory', '',
           f'- **Data cutoff:** {cutoff}.',
           publication_line(status),
           timer_health_line(timer),
           f'- **Lanes stopped with work they can do:** {stopped} (world-class: none).',
           f'- **Calls sent to Agent Zero that were a lane\'s own:** {calls} yesterday (world-class: none).',
           f'- **Board:** `bin/factory board`; the scorecard is factory/GOAL.md.']
    md += [quota_line(*read_quota())]
    md += [corrections_line()] + ([hand_on()] if hand_on else []) + mini_disk_line() + laptop_disk_line() + ['']
    md += speed_block(yday, *ship)
    md += landing_block()
    md += cost_block()
    md += fleet_block()
    return '\n'.join(md)


def _has_read_kit(mjs_path):
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(mjs_path)))))
    return os.path.isfile(os.path.join(root, 'packages', 'ui', 'kit', 'siso.css'))


def _wrapper_target_missing(wrapper_path):
    """Detect a broken sh wrapper whose `exec node "<path>"` target no longer exists."""
    try:
        if os.path.getsize(wrapper_path) > 4096:
            return False
        with open(wrapper_path, encoding='utf-8', errors='replace') as f:
            txt = f.read()
    except OSError:
        return True
    if not txt.startswith('#!'):
        return False
    m = re.search(r'exec\s+node\s+"?([^"\n\s]+\.mjs)"?', txt)
    if m:
        target = os.path.expanduser(m.group(1))
        return not os.path.isfile(target)
    return False


def resolve_read_cmd(env=None, home=None, read_path=None, which=None):
    """Find a working siso-read command, preferring explicit env/installed release over deleted ephemeral worktrees."""
    env = env if env is not None else os.environ
    home = os.path.expanduser(home) if home else os.path.expanduser('~')
    which = which or shutil.which
    explicit = env.get('SISO_READ_MJS')
    if explicit:
        p = os.path.expanduser(explicit)
        if os.path.isfile(p):
            return ['node', p], None
        return None, f'SISO_READ_MJS points to missing file: {p}'
    candidates = [
        read_path or READ,
        os.path.join(home, '.local', 'share', 'siso-read', 'agents', 'harness', 'read', 'siso-read.mjs'),
    ]
    for p in candidates:
        if p and os.path.isfile(p):
            return ['node', p], None
    for repo_cand in (
        os.path.join(home, 'SISO_Workspace', '_data', 'worktrees', 'siso', 'main', 'agents', 'harness', 'read', 'siso-read.mjs'),
        os.path.join(home, 'Projects', 'siso', 'agents', 'harness', 'read', 'siso-read.mjs'),
    ):
        if os.path.isfile(repo_cand) and _has_read_kit(repo_cand):
            return ['node', repo_cand], None
    cmd = which('siso-read')
    if cmd and not _wrapper_target_missing(cmd):
        return [cmd], None
    return None, (
        'siso-read not installed or target missing '
        f'(checked SISO_READ_MJS, ~/.local/share/siso-read, siso/main, PATH, and {read_path or READ})'
    )


def _err_summary(proc):
    raw = (proc.stderr or proc.stdout or '').strip()
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for ln in lines:
        if re.search(r'(?:Error:|Cannot find module|ENOENT|MODULE_NOT_FOUND)', ln):
            return ln[:240]
    for ln in lines:
        if not ln.startswith(('at ', 'Node.js v')):
            return ln[:240]
    return (raw[-240:] if raw else f'exit {proc.returncode}')


def publish(path, day=None, read_cmd=None, runner=None):
    day = day or YDAY
    run_proc = runner or subprocess.run
    if read_cmd is None:
        read_cmd, why = resolve_read_cmd()
        if read_cmd is None:
            return False, f'publish:resolve: {why}'
    for slug in ('factory-today', f'factory-daily/{day}'):
        r = run_proc([*read_cmd, 'add', path, slug, '--label', 'Factory'], capture_output=True, text=True)
        if r.returncode:
            return False, f'publish:add({slug}): {_err_summary(r)}'
    r = run_proc([*read_cmd, 'deploy'], capture_output=True, text=True, timeout=600)
    if r.returncode:
        return False, f'publish:deploy: {_err_summary(r)}'
    c = run_proc(['curl', '-s', '-o', '/dev/null', '-w', '%{http_code}', '--max-time', '15', '--doh-url',
                  'https://cloudflare-dns.com/dns-query', 'https://read.sisolabs.space/factory-today/'],
                 capture_output=True, text=True).stdout.strip()
    if c != '302':
        return False, f'publish:verify: signed-out {c or "empty"}'
    return True, f'signed-out {c}'


def run_daily(argv=None, now=None, out_dir=None, publish_fn=None, measure_fn=None, page_fn=None, timer_fn=None):
    """Execute one isolated, atomic daily refresh. On any failure, prior daily-latest and last_success date stay intact."""
    global NOW, YDAY, R, OUT_DIR
    argv = list(sys.argv[1:] if argv is None else argv)
    no_measure = '--no-measure' in argv
    no_publish = '--no-publish' in argv
    run_now = now or D.now(timezone.utc)
    NOW = run_now
    day = (run_now - timedelta(days=1)).strftime('%Y-%m-%d')
    YDAY = day
    cutoff = run_now.strftime('%Y-%m-%dT%H:%M:%SZ')

    original_out_dir = OUT_DIR
    base_out = out_dir or OUT_DIR
    OUT_DIR = base_out
    os.makedirs(base_out, exist_ok=True)
    st_file = os.path.join(base_out, 'status.json') if out_dir else STATUS
    lg_file = os.path.join(base_out, 'daily.jsonl') if out_dir else LOG
    latest_file = os.path.join(base_out, 'daily-latest.md') if out_dir else LATEST
    page_path = os.path.join(base_out, f'daily-{day}.md')

    prior_status = load_status(status_file=st_file, log_file=lg_file)
    prior_success = prior_status.get('last_success')
    prior_published = prior_status.get('last_published')
    t_health = (timer_fn or timer_health)()

    rec = {'at': cutoff, 'cutoff_at': cutoff, 'day': day, 'stages': {}, 'failed_stage': None}
    stages = rec['stages']
    failed_stage = None
    error = None
    staged_path = None
    md = None
    original_root, isolated = R, None
    cache = os.path.join(base_out, 'measurements.json')

    try:
        if not no_measure:
            try:
                # Never overwrite files in a release checkout to measure the fleet.
                # Each collector writes relative to its own __file__.
                branch = git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip()
                if not measure_fn and branch != 'main':
                    isolated = tempfile.TemporaryDirectory(dir=base_out)
                    for part in ('bin', 'factory', 'tools'):
                        shutil.copytree(os.path.join(R, part), os.path.join(isolated.name, part),
                                        symlinks=True, ignore=shutil.ignore_patterns('__pycache__'))
                    R = isolated.name
                    if any(os.path.islink(os.path.join(R, rel)) for rel in DATA):
                        raise ValueError("refusing a redirected measurement output")
                    if os.path.isfile(cache):
                        read_snapshot(R, cache)
                if measure_fn:
                    rc = measure_fn()
                else:
                    rc = subprocess.run([os.path.join(R, 'bin', 'factory'), 'measure'], capture_output=True, timeout=2100).returncode
                rec['measure_rc'] = rc
                stages['measure'] = {'status': 'ok' if rc == 0 else 'partial', 'rc': rc}
                if rc != 0:
                    raise RuntimeError(f'collector failed (exit {rc})')
                if isolated:
                    save_measurements(R, cache)
                    nums = 'local snapshot'
                else:
                    nums = 'isolated' if measure_fn else keep_numbers()
                rec['numbers'] = nums
                stages['keep_numbers'] = {'status': 'ok' if nums != 'push failed' else 'failed', 'result': nums}
            except Exception as e:
                failed_stage = 'measure'
                error = f'{type(e).__name__}: {e}'
                stages['measure'] = {'status': 'failed', 'error': error}
        else:
            stages['measure'] = {'status': 'skipped'}

        if failed_stage is None:
            try:
                if (no_measure and os.path.isfile(cache)
                        and git('rev-parse', '--abbrev-ref', 'HEAD').stdout.strip() != 'main'):
                    isolated = tempfile.TemporaryDirectory(dir=base_out)
                    shutil.copytree(os.path.join(R, 'factory'), os.path.join(isolated.name, 'factory'), symlinks=True)
                    R = isolated.name
                    read_snapshot(R, cache)
                if page_fn:
                    md = page_fn(run_now, prior_status, t_health)
                else:
                    md = page(now=run_now, status=prior_status, timer=t_health,
                              hand_on=None if no_publish or publish_fn else hand_on_mistake)
                fd, staged_path = tempfile.mkstemp(prefix=f'.daily-{day}.', suffix='.tmp', dir=base_out)
                with os.fdopen(fd, 'w', encoding='utf-8') as f:
                    f.write(md)
                    f.flush()
                    os.fsync(f.fileno())
                stages['render'] = {'status': 'ok'}
            except Exception as e:
                failed_stage = 'render'
                error = f'{type(e).__name__}: {e}'
                stages['render'] = {'status': 'failed', 'error': error}

        if failed_stage is None:
            rec['page'] = page_path
            rec['night'] = [x[2:] for x in night_lines(lanes(), closed_stale=closed_night_count())]
            if '## Landing (last 24 h)' in md:
                rec['landing'] = [
                    x[2:] for x in md.split('## Landing (last 24 h)')[1].split('\n## ')[0].splitlines()
                    if x.startswith('- ')
                ]
            else:
                rec['landing'] = []
            print('\n'.join(rec['night'] + rec['landing']))

        if failed_stage is None and not no_publish:
            try:
                if publish_fn:
                    ok, why = publish_fn(staged_path, day)
                else:
                    ok, why = publish(staged_path, day=day)
            except Exception as e:
                ok, why = False, f'publish:exception: {type(e).__name__}: {e}'
            rec.update(arrived=ok, check=why)
            stages['publish'] = {'status': 'ok' if ok else 'failed', 'check': why}
            if not ok:
                failed_stage = 'publish'
                error = why
        elif failed_stage is None:
            stages['publish'] = {'status': 'skipped'}

        if failed_stage is None:
            os.replace(staged_path, page_path)
            staged_path = None
            atomic_write_text(latest_file, md)
            new_success = {
                'day': day,
                'cutoff_at': cutoff,
                'at': cutoff,
                'page': page_path,
                'numbers': rec.get('numbers'),
                'published': not no_publish,
            }
            if not no_publish:
                new_published = {
                    'day': day,
                    'cutoff_at': cutoff,
                    'published_at': D.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
                    'page': page_path,
                    'check': rec.get('check'),
                }
            else:
                new_published = prior_published
        else:
            rec['failed_stage'] = failed_stage
            rec['error'] = error
            if not no_publish:
                rec.setdefault('arrived', False)
                rec.setdefault('check', error)
            new_success = prior_success
            new_published = prior_published

        recorded_at = D.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        receipt = build_outcome_receipt(
            day=day,
            cutoff=cutoff,
            recorded_at=recorded_at,
            stages=stages,
            failed_stage=failed_stage,
            error=error,
            night=rec.get('night'),
            landing=rec.get('landing'),
        )
        rec['outcome_receipt'] = receipt
        status_doc = {
            'schema': STATUS_SCHEMA,
            'last_success': new_success,
            'last_published': new_published,
            'last_attempt': {
                'at': cutoff,
                'day': day,
                'cutoff_at': cutoff,
                'status': 'ok' if failed_stage is None else 'failed',
                'failed_stage': failed_stage,
                'error': error,
                'stages': stages,
            },
            'timer_health': t_health,
            'outcome_receipt': receipt,
        }
        atomic_write_text(st_file, json.dumps(status_doc, indent=2) + '\n')

        rec['last_success_day'] = (new_success or {}).get('day')
        rec['last_published_day'] = (new_published or {}).get('day')
        if not no_publish:   # the arrival log holds real mornings only, never a dry run
            with open(lg_file, 'a', encoding='utf-8') as f:
                f.write(json.dumps(rec) + '\n')
        print(json.dumps(rec))
        return 0 if failed_stage is None else 1
    finally:
        if staged_path and os.path.lexists(staged_path):
            os.unlink(staged_path)
        R = original_root
        OUT_DIR = original_out_dir
        if isolated:
            isolated.cleanup()


def main(argv=None):
    return run_daily(argv=argv)


if __name__ == '__main__':
    sys.exit(main())
