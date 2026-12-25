"""CLI for siso-lease-plane."""

import argparse
import json
import os
import socket
import sys

from . import leases as L


def build_parser():
    p = argparse.ArgumentParser(prog="siso-lease-plane", description=__doc__)
    p.add_argument("--db")
    p.add_argument("--url")
    p.add_argument("--token-file")
    p.add_argument("--expected-coordinator")
    p.add_argument("--json", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    def add(name, help_text, *specs):
        s = sub.add_parser(name, help=help_text)
        s.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        for flag, kw in specs:
            s.add_argument(flag, **kw)
        return s

    add(
        "claim",
        "claim paths + intent; exit 2 on conflict unless --force",
        ("--owner", {"required": True}),
        ("--machine", {"default": socket.gethostname()}),
        ("--repo", {"required": True}),
        ("--paths", {"required": True}),
        ("--goal", {"default": ""}),
        ("--branch", {}),
        ("--pr", {}),
        ("--id", {}),
        ("--ttl-min", {"type": float, "default": L.DEFAULT_TTL_MIN}),
        ("--force", {"action": "store_true"}),
    )
    add(
        "check",
        "read-only pre-flight conflict check",
        ("--repo", {"required": True}),
        ("--paths", {}),
        ("--goal", {}),
        ("--owner", {}),
        ("--branch", {}),
    )
    add(
        "heartbeat",
        "extend a lease",
        ("--id", {"required": True}),
        ("--ttl-min", {"type": float, "default": L.DEFAULT_TTL_MIN}),
    )
    add(
        "release",
        "release by --id or every lease of --owner",
        ("--id", {}),
        ("--owner", {}),
        ("--repo", {}),
    )
    add(
        "list",
        "list active leases",
        ("--repo", {}),
        ("--include-expired", {"action": "store_true"}),
    )
    add("health", "check lease server health and identity")
    add(
        "serve",
        "HTTP API (loopback or Tailscale IP only; Bearer token required off loopback)",
        ("--host", {"default": os.environ.get("SISO_LEASE_BIND_HOST") or "127.0.0.1"}),
        ("--port", {"type": int, "default": int(os.environ.get("SISO_LEASE_PORT") or L.DEFAULT_PORT)}),
        ("--token-file", {"dest": "serve_token_file"}),
        ("--coordinator-id", {}),
    )
    return p


def _scope_line(res):
    if not isinstance(res, dict) or "scope" not in res:
        return None
    coord = res.get("coordinator") or {}
    cid = coord.get("id") or "-"
    mach = coord.get("machine") or "-"
    if res.get("scope") == L.SCOPE_LOCAL:
        return f"  WARNING [local_only] coordinator={cid}@{mach}: {res.get('warning', L.LOCAL_WARNING)}"
    url = coord.get("url") or ""
    line = f"  scope={res['scope']} coordinator={cid}@{mach}"
    if url:
        line += f" ({url})"
    if res.get("warning"):
        line += f"\n  WARNING: {res['warning']}"
    return line


def fmt(res, cmd):
    lines = []
    if cmd in ("claim", "check"):
        tag = " (forced)" if res.get("forced") else ""
        lines.append(f"{cmd}: {res['status']}{tag}")
        for c in res.get("conflicts", []):
            reasons = []
            for r in c["reasons"]:
                if r["type"] == "path":
                    pairs = ", ".join(f"{a}~{b}" for a, b in r["overlap"][:2])
                    reasons.append("paths " + pairs)
                else:
                    reasons.append(f"goal similarity {r['similarity']}")
            why = "; ".join(reasons)
            lines.append(
                f"  CONFLICT {c['owner']}@{c['machine']} paths={','.join(c['paths'][:4])} "
                f"pr={c.get('pr') or '-'} expires={c['expires_at_iso']}  ({why})"
            )
        if res.get("lease"):
            lines.append(f"  lease {res['lease']['id']} until {res['lease']['expires_at_iso']}")
    elif cmd == "list":
        lines.append(f"{res['count']} active lease(s)")
        for lease in res["leases"]:
            lines.append(
                f"  {lease['id']} {lease['owner']}@{lease['machine']} {lease['repo']} "
                f"{','.join(lease['paths'][:3])} -> {lease['expires_at_iso']}  {lease['goal'][:60]}"
            )
        for ov in res.get("overlaps") or []:
            lines.append(f"  OVERLAP {ov['repo']} {' vs '.join(ov['owners'])} ({','.join(ov['lease_ids'])})")
    elif cmd == "health":
        lines.append(
            f"health: {res.get('status')} coordinator={res.get('coordinator_id', '-')}@"
            f"{res.get('machine', '-')} bind={res.get('bind_scope', '-')}"
        )
    else:
        lines.append(json.dumps(res))
    sl = _scope_line(res)
    if sl and cmd in ("claim", "check", "list"):
        lines.append(sl)
    return "\n".join(lines)


def main(argv=None):
    a = build_parser().parse_args(argv)
    try:
        if a.cmd == "serve":
            store = L.LeaseStore(a.db, coordinator_id=a.coordinator_id)
            srv = L.make_server(
                store,
                L.resolve_bind_host(a.host),
                a.port,
                token_file=a.serve_token_file or a.token_file,
            )
            bh, bp = srv.server_address[:2]
            print(
                f"siso-lease-plane serving on http://{bh}:{bp} scope={L.bind_scope(bh)} "
                f"coordinator={store.coordinator_id} db={store.db_path}",
                file=sys.stderr,
                flush=True,
            )
            try:
                srv.serve_forever()
            except KeyboardInterrupt:
                pass
            return 0
        store = L.get_store(
            a.db,
            url=a.url,
            token_file=a.token_file,
            expected_coordinator=a.expected_coordinator,
        )
        if a.cmd == "health":
            if isinstance(store, L.RemoteStore):
                res = store.health()
            else:
                res = {
                    "status": "ok",
                    "service": "siso-lease-plane",
                    "coordinator_id": store.coordinator_id,
                    "machine": socket.gethostname(),
                    "bind_scope": "local_only",
                    **store.scope_info(),
                }
        else:
            skip = {
                "cmd",
                "json",
                "db",
                "url",
                "token_file",
                "expected_coordinator",
                "serve_token_file",
                "coordinator_id",
            }
            payload = {k: v for k, v in vars(a).items() if k not in skip}
            if a.expected_coordinator:
                payload["expected_coordinator"] = a.expected_coordinator
            res = store.dispatch(a.cmd, payload)
    except L.LeaseError as e:
        out = json.dumps({"status": "error", "error": str(e)}) if a.json else f"error: {e}"
        print(out, file=sys.stderr)
        return 3
    print(json.dumps(res, indent=2) if a.json else fmt(res, a.cmd))
    if res.get("status") == "conflict":
        return 2
    if res.get("status") == "not_found":
        return 1
    return 0
