#!/usr/bin/env python3
"""Asks that reached the owner, and how many weren't his to answer, per house per day, from T3's database. Read-only.

Usage: asks.py [days]   (default 14)
Reads T3's database (~/.t3/userdata) read-only in place (6.7 GB; a copy costs 50 s and its size in disk), then counts:
  an ask   = a turn's last reply, in a thread the owner writes in, with a question to the reader (a line ending in "?"
             outside code and quotes), or a T3 user-input request. Subagent and delegated threads don't reach him.
  his      = the ask is one of the four that wait for him: a sign-in, a physical step, money, or a message sent as
             him to a person (labels below). Anything else wasn't his to answer.
Writes factory/asks.json: per house per day the counts, plus each ask's time, thread id and label. No message text
is stored: the replies can quote clients.
"""
import json, os, re, sqlite3, sys
from datetime import datetime as D, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, 'factory', 'asks.json')
DATA = Path.home() / '.t3/userdata'
# state.sqlite, or statev<N>.sqlite after a schema change: the newest one
SRC = str(max([*DATA.glob('state.sqlite'), *DATA.glob('statev[0-9].sqlite')], default=DATA / 'state.sqlite'))
DAYS = int(sys.argv[1]) if len(sys.argv) > 1 else 14
SINCE = (D.now(timezone.utc) - timedelta(days=DAYS)).strftime('%Y-%m-%d')
CONFIG = fleet_overlay.load('asks')
OWNER = fleet_overlay.load('fleet_overlay').get('owner', 'the owner')
HOUSES = CONFIG.get('houses', [])                                   # each one's name, and the word its folders carry
PEOPLE = '|'.join([*map(re.escape, CONFIG.get('people', [])), 'her', 'him', 'the client', 'the group'])
HIS = [  # (label, pattern) for the four things that wait for the owner
    ('sign-in', r'\b(sign(ed)?[ -]?in|log ?in|login|password|2fa|otp|one-time code|verification code|passkey|oauth|'
                r'authori[sz]e|re-?auth|recovery)'),
    ('physical', r'\b(plug|unplug|cable|usb|power (it )?(on|off)|press the|physical|hardware|on your phone|scan the qr)'),
    ('money', r'(\$\d|£\d|€\d|\b(pay|payment|purchase|buy|billing|invoice|subscription|credit card|top ?up|spend)\b)'),
    ('message-as-him', r'(in your name|as you\b|from you\b|\b(send|reply|text|message|email|whatsapp|post)\b.{0,40}\bto '
                       rf'({PEOPLE}))'),
]


def open_db():
    """Read-only in place: the file is 6.7 GB, and a WAL-mode reader never blocks T3 (see bin/pulse.py)."""
    return sqlite3.connect(f'file:{SRC}?mode=ro', uri=True, timeout=5)


def house(root):
    r = (root or '').lower()
    return next((h['name'] for h in reversed(HOUSES) if h['folder'] in r), 'SISO')


def questions(text):
    out, fence = [], False
    for line in (text or '').splitlines():
        s = line.strip()
        if s.startswith('```'):
            fence = not fence
            continue
        if fence or s[:1] in ('>', '"', '#') or not s.endswith('?'):  # quotes and headings aren't asks
            continue
        out.append(s)
    return out


db = open_db()
roots = dict(db.execute('select project_id, workspace_root from projection_projects'))
thread_house = {t: house(roots.get(pid)) for t, pid in db.execute(
    'select thread_id, project_id from orchestration_v2_projection_threads')}
items = db.execute(
    "select thread_id, run_id, ordinal, type, payload_json from orchestration_v2_projection_turn_items "
    "where type in ('assistant_message', 'user_message', 'user_input_request') "
    "and thread_id not like 'thread:subagent%' and thread_id not like 'thread:delegated-task%' "
    "and json_extract(payload_json, '$.startedAt') >= ?", (SINCE,)).fetchall()
human_threads, last, inputs = set(), {}, []
for tid, run, ordinal, typ, pj in items:
    d = json.loads(pj)
    if typ == 'user_message' and d.get('createdBy') != 'agent' and not (d.get('text') or '').startswith('[from '):
        human_threads.add(tid)
    elif typ == 'assistant_message' and run and (run not in last or ordinal > last[run][0]):
        last[run] = (ordinal, tid, d.get('startedAt'), d.get('text'))
    elif typ == 'user_input_request':
        inputs.append((tid, d.get('startedAt'), ' '.join(q.get('question', '') for q in d.get('questions') or [])))

asks = []
for _, tid, at, text in last.values():
    q = questions(text)
    if tid in human_threads and q and at:
        asks.append((tid, at, ' '.join(q)))
asks += [(tid, at, text) for tid, at, text in inputs if at]
data = {'measured_at': D.now(timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'days': DAYS, 'houses': {}}
for tid, at, text in sorted(asks, key=lambda a: a[1]):
    label = next((name for name, pat in HIS if re.search(pat, text, re.I)), None)
    h = data['houses'].setdefault(thread_house.get(tid, 'SISO'), {'days': {}, 'asks': []})
    day = h['days'].setdefault(at[:10], {'asks': 0, 'not_his': 0})
    day['asks'] += 1
    day['not_his'] += label is None
    h['asks'].append({'at': at, 'thread': tid, 'his': label})
for name in (*(h['name'] for h in HOUSES), 'SISO'):
    h = data['houses'].setdefault(name, {'days': {}, 'asks': []})
    week = [a for a in h['asks'] if a['at'] >= (D.now(timezone.utc) - timedelta(days=7)).isoformat()[:10]]
    print(f"{name}: last 7 days {len(week)} asks reached {OWNER}, {sum(a['his'] is None for a in week)} not his to answer")
# Calls sent to Agent Zero by other threads (a request or a blocker). Since DECISIONS row 22 every lane decides its
# own calls, so each one is a call that was the lane's own. World-class: none. Time and sender thread only.
az = [t for t, in db.execute("select thread_id from orchestration_v2_projection_threads where title like 'Agent Zero%' "
                             "and archived_at is null")]
calls = {}
for tid in az:
    for pj, in db.execute("select payload_json from orchestration_v2_projection_turn_items where thread_id = ? "
                          "and type = 'user_message' and json_extract(payload_json, '$.startedAt') >= ?", (tid, SINCE)):
        d = json.loads(pj)
        if d.get('senderThreadId') and re.match(r'\[from [^\]]+\] (request|blocked):', d.get('text') or ''):
            calls.setdefault(d['startedAt'][:10], []).append(d['senderThreadId'])
data['calls_to_agent_zero'] = {day: len(v) for day, v in sorted(calls.items())}
print(f"calls sent to Agent Zero by other threads, by day: {data['calls_to_agent_zero']}")
json.dump(data, open(OUT, 'w', encoding='utf-8'), ensure_ascii=False)
print(OUT)
