"""Stdio MCP server (newline-delimited JSON-RPC 2.0): lease_claim, lease_check, lease_release, lease_list,
friction_report,
leverage_map, leverage_pool, leverage_graveyard, leverage_next.
Honours SISO_LEASE_URL / SISO_CONTROL_TOKEN / SISO_LEASE_DB / SISO_LEVERAGE_DIR like the CLI."""
import json
import socket
import sys
from functools import lru_cache
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

from . import friction as F
from . import leases as L

PROTOCOL = "2024-11-05"
_READER = Path(__file__).resolve().with_name("leverage.py")


@lru_cache(maxsize=1)
def _atlas_reader(source):
    """Compile the installed reader once per revision, independent of pyc timestamps.

    Only the sibling Python module is code. The caller and the Atlas data directory
    cannot select the file. Build a new namespace so a bad update never mutates the
    last complete one or affects unrelated control tools.
    """
    class Reader(SourceFileLoader):
        def get_code(self, fullname):
            return self.source_to_code(source, self.path)

    name = f"{__package__}.leverage"
    loader = Reader(name, str(_READER))
    module = module_from_spec(spec_from_loader(name, loader))
    loader.exec_module(module)
    required = ("benchmark_map", "idea_pool", "check_graveyard", "next_actions")
    if not issubclass(module.LeverageError, Exception) or not all(callable(getattr(module, k)) for k in required):
        raise ValueError("incomplete Atlas reader")
    return module


def _leverage(name, args):
    try:
        if _READER.is_symlink():
            raise ValueError("unexpected reader path")
        reader = _atlas_reader(_READER.read_bytes())
    except Exception:
        raise ValueError("Atlas reader unavailable during update. Retry after installation.") from None
    try:
        if name == "leverage_map":
            return reader.benchmark_map(domain=args.get("domain"))
        if name == "leverage_pool":
            return reader.idea_pool(domain=args.get("domain"), status=args.get("status"), limit=int(args.get("limit", 30)))
        if name == "leverage_graveyard":
            return reader.check_graveyard(query=str(args.get("query") or ""), domain=args.get("domain"))
        return reader.next_actions(limit=int(args.get("limit", 8)))
    except reader.LeverageError as e:
        raise ValueError(str(e)) from e


def _obj(props, required=()):
    return {"type": "object", "properties": props, "required": list(required)}


S = {"type": "string"}
TOOLS = [
    {"name": "lease_claim", "description": "Claim repo paths + a short goal on the shared Mini list before editing, "
     "so peers on any machine see you. Returns status conflict (with the other owner, machine, paths, PR, expiry) "
     "on overlap. Retries once if the Mini does not answer, then returns an error without recording locally.",
     "inputSchema": _obj({"owner": S, "repo": S, "paths": {"type": "string", "description": "comma-separated paths/globs"},
                          "goal": S, "machine": S, "branch": S, "pr": S, "work_id": S, "thread_id": S,
                          "ttl_min": {"type": "number"}, "force": {"type": "boolean"}}, ("owner", "repo", "paths", "goal"))},
    {"name": "lease_check", "description": "Read-only pre-flight: would this repo/paths/goal conflict with another owner "
     "on the shared Mini list?",
     "inputSchema": _obj({"repo": S, "paths": S, "goal": S, "owner": S, "branch": S}, ("repo",))},
    {"name": "lease_release", "description": "Release a lease by id, or all of an owner's leases.",
     "inputSchema": _obj({"id": S, "owner": S, "repo": S})},
    {"name": "lease_list", "description": "List active leases across machines.",
     "inputSchema": _obj({"repo": S, "include_expired": {"type": "boolean"}})},
    {"name": "friction_report", "description": "Aggregate-only friction report (T3 runs, token-heavy sessions, "
     "corrections, machine chokepoints) with a ranked fix queue. Never contains prompt or transcript text.",
     "inputSchema": _obj({"days": {"type": "integer"}, "top": {"type": "integer"}})},
    {"name": "leverage_map", "description": "SISO Leverage Atlas benchmark map: baseline -> current -> physics ceiling "
     "and remaining headroom_x across every SISO domain so scouts see what is harvested vs wide open.",
     "inputSchema": _obj({"domain": S})},
    {"name": "leverage_pool", "description": "Compounding idea pool with transitive stacks_on chains (A x B x C) and "
     "measured vs estimated multipliers across all SISO domains. Ideas with est_multiplier_x null "
     "(estimate_status unmeasured) carry combined_x/roi_score null, sort last, and are listed under 'unmeasured'.",
     "inputSchema": _obj({"domain": S, "status": S, "limit": {"type": "integer"}})},
    {"name": "leverage_graveyard", "description": "Check dead/falsified SISO optimization ideas before proposing or "
     "re-hunting, with killed_reason and resurrect_if conditions.",
     "inputSchema": _obj({"query": S, "domain": S})},
    {"name": "leverage_next", "description": "Highest-headroom untouched benchmarks, top stackable ROI ideas, and "
     "domains due for a fresh multi-vendor scout pass. Unmeasured ideas are never ranked; they appear "
     "in 'unmeasured_ideas' (with 'unmeasured_total').",
     "inputSchema": _obj({"limit": {"type": "integer"}})},
]


def call_tool(name, args, store=None):
    if name == "friction_report":
        return F.report(int(args.get("days", 7)), int(args.get("top", 5)))
    if name in ("leverage_map", "leverage_pool", "leverage_graveyard", "leverage_next"):
        return _leverage(name, args)
    store = store or L.get_store()
    if name == "lease_claim":
        args = dict(args)
        args.setdefault("machine", socket.gethostname())
        return store.dispatch("claim", args)
    if name in ("lease_check", "lease_release", "lease_list"):
        return store.dispatch(name.split("_", 1)[1], args)
    raise L.LeaseError(f"unknown tool {name}", 404)


def handle(msg, store=None):
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:  # notification
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": params.get("protocolVersion") or PROTOCOL, "capabilities": {"tools": {}},
            "serverInfo": {"name": "siso-control", "version": "1.0.0"}}}
    if method == "ping":
        return {"jsonrpc": "2.0", "id": mid, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": mid, "result": {"tools": TOOLS}}
    if method == "tools/call":
        try:
            res = call_tool(params.get("name"), params.get("arguments") or {}, store)
            err = res.get("status") == "error"
        except (L.LeaseError, ValueError, TypeError) as e:
            res, err = {"status": "error", "error": str(e)}, True
        return {"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": json.dumps(res, indent=2)}], "isError": err}}
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}


def serve(stdin=None, stdout=None):
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
            resp = handle(msg) if isinstance(msg, dict) else {
                "jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
        except ValueError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if resp is not None:
            stdout.write(json.dumps(resp) + "\n")
            stdout.flush()
    return 0
