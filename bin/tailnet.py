#!/usr/bin/env python3
"""Every machine on the tailnet in one line each: online, T3 link both ways, ssh. Read-only, under 10 s.

Usage: tailnet.py [--json]
Reads `tailscale status --json` (each peer: name, OS, online, last seen, owner, whether it is shared in from another
tailnet), this laptop's T3 links (`t3 environment list --json`: → this laptop to it, reachable or not;
`t3 auth session list --json`: ← its "T3 Code · <machine>" link to this laptop, by expiry), then for each online
peer of our own tailnet probes TCP 22 and T3's ports 3773/3774, and, where 22 is open, `ssh -o BatchMode=yes <alias>
true` (5 s). The ssh alias is the roster's `ssh_alias` for that tailnet name, else the tailnet name. A device shared
in from another tailnet (a partner's Mini) is listed, never probed: that tailnet is read-only for us.
It never prints a token: the CLI output is parsed in memory and only labels, statuses and dates leave it.
Used by `factory fleet` (a network block under the threads) and `factory links` (the same block above the links).
"""
import json, os, shutil, socket, subprocess, sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
ROSTER = os.path.join(os.path.dirname(HERE), 'factory', 'fleet.json')
T3_PORTS = (3773, 3774)
PROBE_S = 3
SSH_S = 5
INCOMING_PREFIX = 'T3 Code · '


def norm(name):
    """'Alice’s MacBook Pro', "alices-macbook-pro" and "alices-macbook-pro.tail1234.ts.net." match."""
    s = str(name or '').split('.')[0].lower().replace('’', '').replace("'", '')
    return ''.join(c for c in s if c.isalnum())


def run_json(argv, timeout=20):
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def tailscale_status():
    exe = shutil.which('tailscale') or '/Applications/Tailscale.app/Contents/MacOS/Tailscale'
    return run_json([exe, 'status', '--json'])


def peers(status):
    """Our own devices first, then shared-in ones. Self is included (online, never probed)."""
    if not status:
        return []
    suffix = (status.get('MagicDNSSuffix') or '').strip('.')
    users = status.get('User') or {}
    out = []
    for p, me in [(status.get('Self') or {}, True)] + [(p, False) for p in (status.get('Peer') or {}).values()]:
        dns = (p.get('DNSName') or '').strip('.')
        short = dns[:-len(suffix) - 1] if suffix and dns.endswith('.' + suffix) else dns
        out.append({'name': short or p.get('HostName'), 'host': p.get('HostName'), 'os': p.get('OS'),
                    'online': bool(p.get('Online')) or me, 'self': me,
                    'shared_in': bool(suffix) and not dns.endswith('.' + suffix),
                    'last_seen': None if p.get('Online') or me else p.get('LastSeen'),
                    'owner': (users.get(str(p.get('UserID'))) or {}).get('LoginName'),
                    'tags': p.get('Tags') or [], 'tailscale_ssh': bool(p.get('sshHostKeys'))})
    return out


def t3_links():
    """(outgoing by normalised label, incoming expiry by normalised label); either may be None when unreadable."""
    t3 = os.environ.get('T3_BIN') or shutil.which('t3')
    if not t3:
        return None, None
    out_rows = run_json([t3, 'environment', 'list', '--json'], 60)
    sess = run_json([t3, 'auth', 'session', 'list', '--json'], 60)
    outgoing = None if out_rows is None else {norm(r.get('label')): {'status': r.get('status'),
                                                                      'expires': r.get('expiresAt')} for r in out_rows}
    incoming = None
    if sess is not None:
        incoming = {}
        for s in sess if isinstance(sess, list) else sess.get('sessions', []):
            label = (s.get('client') or {}).get('label') or ''
            if s.get('subject') == 'mcp-client' and label.startswith(INCOMING_PREFIX):
                k = norm(label[len(INCOMING_PREFIX):])
                if str(s.get('expiresAt')) > str(incoming.get(k) or ''):
                    incoming[k] = s.get('expiresAt')
    return outgoing, incoming


def port_open(host, port):
    try:
        with socket.create_connection((host, port), timeout=PROBE_S):
            return True
    except OSError:
        return False


def ssh_ok(alias):
    """'ok', or the last line of ssh's refusal cut to 50 characters (never a secret: ssh prints none)."""
    env = dict(os.environ, GIT_PAGER='cat', PAGER='cat', LESS='-FRX')
    try:
        r = subprocess.run(['ssh', '-T', '-o', 'BatchMode=yes', '-o', f'ConnectTimeout={SSH_S}',
                            '-o', 'StrictHostKeyChecking=accept-new', alias,
                            'export GIT_PAGER=cat PAGER=cat LESS=-FRX; true'],
                           capture_output=True, text=True, timeout=SSH_S + 5, stdin=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return 'no answer'
    if r.returncode == 0:
        return 'ok'
    err = (r.stderr.strip().splitlines() or ['refused'])[-1]
    return 'refused (publickey)' if 'Permission denied' in err else err[:50]


def probe(peer, alias):
    """Fill t3_port and ssh for one online peer of our own tailnet."""
    if peer['self'] or peer['shared_in'] or not peer['online']:
        return peer
    host = peer['name']
    peer['t3_port'] = next((p for p in T3_PORTS if port_open(host, p)), None)
    peer['ssh_alias'] = alias or host
    peer['ssh'] = ssh_ok(peer['ssh_alias']) if port_open(host, 22) else 'port 22 closed'
    return peer


def days(expires, now):
    try:
        return round((datetime.fromisoformat(str(expires).replace('Z', '+00:00')) - now).total_seconds() / 86400, 1)
    except ValueError:
        return None


def network(roster=None, status=None, links=None, probe_fn=probe, now=None):
    roster = roster if roster is not None else json.load(open(ROSTER, encoding='utf-8'))
    now = now or datetime.now(timezone.utc)
    status = tailscale_status() if status is None else status
    outgoing, incoming = t3_links() if links is None else links
    aliases = roster.get('ssh_alias', {})
    rows = peers(status)
    for p in rows:
        k, kh = norm(p['name']), norm(p['host'])
        o = (outgoing or {}).get(k) or (outgoing or {}).get(kh)
        i = (incoming or {}).get(k) or (incoming or {}).get(kh)
        p['t3_out'] = None if outgoing is None else (o and {**o, 'days': days(o['expires'], now)}) or 'none'
        p['t3_in'] = None if incoming is None else (i and {'expires': i, 'days': days(i, now)}) or 'none'
    with ThreadPoolExecutor(8) as ex:
        rows = list(ex.map(lambda p: probe_fn(p, aliases.get(p['name'])), rows))
    rows.sort(key=lambda p: (not p['self'], p['shared_in'], not p['online'], p['name']))
    return {'tailnet_read': bool(status), 't3_read': outgoing is not None, 'devices': rows}


def line(p):
    if p['self']:
        state = 'this machine'
    elif p['online']:
        state = 'online'
    else:
        seen = str(p.get('last_seen') or '')[:10]
        state = f'offline since {seen}' if seen and not seen.startswith('0001') else 'offline'
    t3 = []
    o, i = p.get('t3_out'), p.get('t3_in')
    if isinstance(o, dict):
        t3.append(f"→ {o['status']}, {o['days']} d")
    if isinstance(i, dict):
        t3.append(f"← {i['days']} d")
    t3s = '; '.join(t3) or ('unread' if o is None and i is None else 'no link')
    if p['self']:
        net = ''
    elif p['shared_in']:
        net = f"shared in ({p.get('owner') or 'another tailnet'}), not probed"
    elif not p['online']:
        net = 'not probed'
    else:
        port = f"T3 port {p['t3_port']} open" if p.get('t3_port') else 'T3 ports closed'
        net = f"{port}; ssh {p.get('ssh_alias')}: {p.get('ssh')}"
    return f"  NET   {p['name'][:22]:22} {(p.get('os') or '?')[:7]:7} {state[:24]:24} T3 {t3s[:34]:34} {net}".rstrip()


def render(d):
    if not d['tailnet_read']:
        return ['network: tailscale status could not be read (tailscale down or not installed)']
    on = sum(p['online'] for p in d['devices'])
    return [f"network: {on} of {len(d['devices'])} tailnet devices online"
            + ('' if d['t3_read'] else ' (T3 links unread)')] + [line(p) for p in d['devices']]


def main(argv=sys.argv[1:]):
    d = network()
    print(json.dumps(d, ensure_ascii=False, indent=1) if '--json' in argv else '\n'.join(render(d)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
