"""Daily friction-to-fix compiler: aggregate numbers only.

Privacy wall: every source is reduced to counts, token totals, ids and timestamps. T3's SQLite is opened
`mode=ro` and only status / count / timestamp columns of the thread, run and item-count tables are selected; the
message, payload and title columns are never named in a query. Session logs are scanned with narrow numeric regexes
(token counts) plus one boolean per Codex rollout (did it call an MCP tool), and no other part of a line is kept.
Session discovery is newest-first and capped at MAX_SESSION_FILES (env SISO_FRICTION_MAX_SESSION_FILES); the report
always states files_discovered / files_scanned / files_truncated, so a cap can never silently drop sessions. corrections.jsonl contributes only its `cause`/`label`/`at` fields.
"""
import contextlib
import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timedelta, timezone

BLOAT_ITEMS = 500
BLOAT_RUNS = 15
# Uncompacted context hard limits & early-warning thresholds (shared by bin/t3-fleet-audit and bin/fleet.py).
CONTEXT_WARN_TOKENS = 280_000
CONTEXT_MAX_TOKENS = 350_000
CONTEXT_WARN_ITEMS = 3_200
CONTEXT_MAX_ITEMS = 4_000
# Minutes a delegated child with pendingRequestCount > 0 may wait before it is treated as effectively frozen.
CHILD_PENDING_FROZEN_MIN = 10
# Minutes a waiting parent's pendingBackgroundTasks / active subagent may sit before it is treated as hung.
CHILD_BG_TASK_HUNG_MIN = 15
# Lookback window (hours) and structured failure codes for unrecovered OOM crashes.
OOM_WINDOW_HOURS = 24
OOM_FAILURE_CODES = ("oom_kill", "oom_killed", "out_of_memory", "oom", "enomem", "sigkill", "exit_137")
# Terminal runtime request statuses (mirrors receiver_recovery.py).
TERMINAL_REQUEST_STATUSES = ("resolved", "cancelled", "completed", "expired")
# The relay line: a thread past BLOAT_ITEMS or BLOAT_RUNS hands off to a fresh one (bin/fleet.py shows it as RELAY).
RELAY_HOW = 'siso-chain relay-pack --goal "<goal>" --next "<next>", then continue in a fresh thread'
RELAY_LOG = "~/.local/state/siso-chain/relays.jsonl"   # one receipt per relay-pack (ids and sizes, no text)
# A thread nobody settled is still in use (T3's own rule; bin/fleet.py reads lanes with it). `t` is the threads table.
UNSETTLED_SQL = ("coalesce(json_extract(t.payload_json,'$.settledOverride'),'') <> 'settled' and "
                 "(json_extract(t.payload_json,'$.settledOverride') = 'unsettled' "
                 "or json_extract(t.payload_json,'$.settledAt') is null "
                 "or json_extract(t.payload_json,'$.unsettledAt') > json_extract(t.payload_json,'$.settledAt'))")
CTX_LIMIT = 100_000
REQ_LIMIT = 200
STALE_RUN_H = 6
MAX_SESSION_FILES = 2000  # newest-first; override with SISO_FRICTION_MAX_SESSION_FILES (truncation is always reported)
MARATHON_TURNS = 200
# Estimated input-side price weights (relative to 1.0 = uncached input). Claude: cache write 1.25x, cache read 0.1x.
# Codex: cached input 0.1x; cache_write_input_tokens priced like a Claude write when the field is present.
W_CACHE_WRITE = 1.25
W_CACHE_READ = 0.1

T3_TABLES = {
    "orchestration_v2_projection_threads": {"thread_id", "updated_at", "archived_at", "deleted_at"},
    "orchestration_v2_projection_runs": {"run_id", "thread_id", "status", "requested_at"},
    "orchestration_v2_projection_thread_item_counts": {"thread_id", "item_count"},
}


def iso_z(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


# ---------------------------------------------------------------- T3 (aggregate only)

def find_t3_db(explicit=None):
    if explicit:
        return explicit
    for p in sorted(glob.glob(os.path.expanduser("~/.t3/userdata/*.sqlite")), key=os.path.getsize, reverse=True):
        try:
            c = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=3)
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            c.close()
        except sqlite3.Error:
            continue
        if set(T3_TABLES) <= names:
            return p
    return None


def t3_stats(db_path, days, now):
    if not db_path or not os.path.exists(db_path):
        return {"available": False, "reason": "no T3 database found"}
    cleanup = contextlib.ExitStack()
    try:
        c = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
        cleanup.callback(c.close)
        c.execute("PRAGMA query_only=ON")
        # schema first: refuse anything that is not the expected shape
        payload = False
        for table, cols in T3_TABLES.items():
            have = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
            if not cols <= have:
                cleanup.close()
                return {"available": False, "reason": f"unexpected schema for {table}"}
            payload = payload or (table == "orchestration_v2_projection_threads" and "payload_json" in have)
        since = iso_z(now - timedelta(days=days))
        stale = iso_z(now - timedelta(hours=STALE_RUN_H))
        threads = c.execute("SELECT COUNT(*) FROM orchestration_v2_projection_threads WHERE updated_at>=? "
                            "AND deleted_at IS NULL", (since,)).fetchone()[0]
        by_status = dict(c.execute("SELECT status, COUNT(*) FROM orchestration_v2_projection_runs "
                                   "WHERE requested_at>=? GROUP BY status", (since,)).fetchall())
        stale_running = c.execute("SELECT COUNT(*) FROM orchestration_v2_projection_runs "
                                  "WHERE status='running' AND requested_at<?", (stale,)).fetchone()[0]
        stuck_queued = c.execute("SELECT COUNT(*) FROM orchestration_v2_projection_runs "
                                 "WHERE status='queued' AND requested_at<?", (stale,)).fetchone()[0]
        bloated = c.execute(
            "SELECT t.thread_id, COALESCE(i.item_count,0), (SELECT COUNT(*) FROM orchestration_v2_projection_runs r "
            "WHERE r.thread_id=t.thread_id) AS runs, "
            + (f"CASE WHEN {UNSETTLED_SQL} THEN 1 ELSE 0 END" if payload else "NULL") +
            " AS unsettled FROM orchestration_v2_projection_threads t "
            "LEFT JOIN orchestration_v2_projection_thread_item_counts i ON i.thread_id=t.thread_id "
            "WHERE t.updated_at>=? AND t.deleted_at IS NULL AND t.archived_at IS NULL "
            "AND (COALESCE(i.item_count,0)>? OR runs>?) ORDER BY COALESCE(i.item_count,0) DESC LIMIT 200",
            (since, BLOAT_ITEMS, BLOAT_RUNS)).fetchall()
        cleanup.close()
    except sqlite3.Error as e:
        cleanup.close()
        return {"available": False, "reason": f"T3 database unreadable: {type(e).__name__}"}
    total = sum(by_status.values())
    bad = by_status.get("failed", 0) + by_status.get("interrupted", 0)
    return {
        "available": True, "threads_in_window": threads, "runs_in_window": total,
        "runs_by_status": by_status, "failed_or_interrupted": bad,
        "failure_rate": round(bad / total, 3) if total else 0.0,
        "running": by_status.get("running", 0), "waiting": by_status.get("queued", 0),
        "stale_running_gt_6h": stale_running, "stuck_queued_gt_6h": stuck_queued,
        "bloated_thread_count": len(bloated),
        "bloated_threads": [{"thread": t[-8:], "items": n, "runs": r} for t, n, r, _ in bloated[:10]],
        "bloated_unsettled_count": sum(u or 0 for *_, u in bloated) if payload else None,
    }


# ---------------------------------------------------------------- session token aggregates (numbers only)

_CODEX = re.compile(r'"last_token_usage":\s*\{([^{}]*)\}')
_CODEX_NUM = {k: re.compile(r'"%s":\s*(\d+)' % k) for k in
              ("input_tokens", "cached_input_tokens", "cache_write_input_tokens")}
_OUT = re.compile(r'"output_tokens":\s*(\d+)')
_USAGE = re.compile(r'"usage":\s*\{')
_NUM = {k: re.compile(r'"%s":\s*(\d+)' % k) for k in
        ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
# a Codex MCP tool CALL is a function_call line naming an `mcp…` namespace or tool (tool *definitions* in the
# session header also mention mcp namespaces, so both must match); only the fact that it matched is kept (a boolean)
_MCP = re.compile(r'"(?:namespace|name)":\s*"mcp[_:]')
_CALL = re.compile(r'"type":\s*"(?:function_call|mcp_tool_call_begin|mcp_tool_call)"')


def max_session_files():
    try:
        return max(1, int(os.environ.get("SISO_FRICTION_MAX_SESSION_FILES") or MAX_SESSION_FILES))
    except ValueError:
        return MAX_SESSION_FILES


def _empty_detail():
    return {"requests": 0, "ctx": 0, "ctx_gt_100k": 0, "cost_units": 0.0, "cache_write_units": 0.0,
            "codex": False, "mcp": False}


# Codex writes each request twice (event_msg token_count + a top-level token_usage_record) and repeats the last usage
# inside a `compacted` record; Claude repeats one request's usage on every content-block line. Count each once.
_CODEX_DUP = re.compile(r'^\{[^{]{0,160}?"type":\s*"(?:token_usage_record|compacted)"')
_REQ_ID = re.compile(r'"requestId":\s*"(req_[A-Za-z0-9_-]{1,80})"')


def _request_usage(line, seen):
    """One model request's usage from a log line, or None. Returns digits only:
    (is_codex, ctx, output, cached_or_read, cache_write). `seen` holds Claude requestIds already counted (ids are kept
    in memory for de-duplication and never returned)."""
    m = _CODEX.search(line)
    if m:
        body = m.group(1)
        v = {k: int(r.search(body).group(1)) if r.search(body) else 0 for k, r in _CODEX_NUM.items()}
        ctx = v["input_tokens"]
        write = min(v["cache_write_input_tokens"], ctx)
        cached = min(v["cached_input_tokens"], ctx - write)
        om = _OUT.search(body)
        return True, ctx, int(om.group(1)) if om else 0, cached, write
    u = _USAGE.search(line)
    if not u or _CODEX_DUP.match(line):
        return None
    window = line[u.start():u.start() + 600]
    vals = {}
    for k, r in _NUM.items():
        mm = r.search(window)
        vals[k] = int(mm.group(1)) if mm else 0
    if not (vals["output_tokens"] or vals["input_tokens"] or vals["cache_read_input_tokens"]):
        return None
    rid = _REQ_ID.search(line)
    if rid:
        if rid.group(1) in seen:
            return None
        seen.add(rid.group(1))
    ctx = vals["input_tokens"] + vals["cache_creation_input_tokens"] + vals["cache_read_input_tokens"]
    return False, ctx, vals["output_tokens"], vals["cache_read_input_tokens"], vals["cache_creation_input_tokens"]


def scan_session_detail(path):
    """Numbers only: requests, total context, context in >100K requests, estimated input-side cost units,
    cache-write cost units, whether it is a Codex rollout, and whether any MCP tool was called (bool)."""
    d = _empty_detail()
    seen = set()
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if not d["mcp"] and "mcp" in line and _MCP.search(line) and _CALL.search(line):
                    d["mcp"] = True
                r = _request_usage(line, seen)
                if r is None:
                    continue
                is_codex, ctx, _out, cached, write = r
                if is_codex:
                    d["codex"] = True
                    d["cache_write_units"] += write * W_CACHE_WRITE
                    d["cost_units"] += (ctx - cached - write) + cached * W_CACHE_READ + write * W_CACHE_WRITE
                else:
                    d["cache_write_units"] += write * W_CACHE_WRITE
                    d["cost_units"] += (ctx - cached - write) + write * W_CACHE_WRITE + cached * W_CACHE_READ
                d["requests"] += 1
                d["ctx"] += ctx
                if ctx > CTX_LIMIT:
                    d["ctx_gt_100k"] += ctx
    except OSError:
        return _empty_detail()
    return d


# ---------------------------------------------------------------- per-request timeline (numbers + enums only)
# Used by `siso-session-guard measure`. Every value that leaves scan_session_timeline is a digit, a bool, or a member
# of a fixed enum below (tool category, compaction trigger, model family). Tool names are matched against fixed sets
# and reduced to a category; unknown names become "other", so a tool name is never emitted. Model strings must match
# a vendor prefix + [a-z0-9.-]; anything else becomes "unknown". A Codex `compacted` record is the one line parsed as
# JSON (it nests lists the regexes cannot count); it is reduced to integer lengths inside _codex_compaction.
TOOL_CATEGORIES = {
    "write": {"Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "str_replace_based_edit_tool"},
    "read": {"Read", "Grep", "Glob", "LS", "WebFetch", "WebSearch", "view_image", "read_file", "ToolSearch"},
    "exec": {"Bash", "BashOutput", "exec", "shell", "exec_command", "local_shell", "write_stdin", "Monitor"},
    "agent": {"Agent", "Task", "spawn_agent", "delegate_task", "send_message", "wait", "wait_agent", "list_agents"},
}
USEFUL_TOOL_CATEGORY = "write"  # "useful action" = first write/edit/apply tool call, by tool name only
_TOOL_TO_CAT = {n: c for c, names in TOOL_CATEGORIES.items() for n in names}
_TS = re.compile(r'"timestamp":\s*"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)')
_MODEL = re.compile(r'"model":\s*"((?:claude|gpt|o\d|codex)[a-z0-9.-]{0,40})"')
# a model id is emitted only if every part is a version number or a known word; otherwise just its family
_MODEL_STRICT = re.compile(r'^(?:claude-(?:opus|sonnet|haiku|fable)|gpt|o\d|codex)'
                           r'(?:-(?:\d+(?:\.\d+)*|codex|mini|nano|pro|max|astra|sol|neon|spark|turbo|preview|latest|high|low))*$')


def model_label(raw):
    if not raw:
        return None
    if _MODEL_STRICT.match(raw):
        return raw
    return re.match(r"(claude|gpt|o\d|codex)", raw).group(1) + "-other"
_C_TOOL = re.compile(r'"type":\s*"tool_use",\s*"id":\s*"[A-Za-z0-9_-]{1,80}",\s*"name":\s*"([A-Za-z0-9_.-]{1,80})"')
_X_TOOL = re.compile(r'"payload":\s*\{\s*"type":\s*"(?:function_call|custom_tool_call)"[^{}]{0,400}?'
                     r'"name":\s*"([A-Za-z0-9_.-]{1,80})"')
_C_COMPACT = re.compile(r'"type":\s*"system".{0,400}?"subtype":\s*"compact_boundary"|'
                        r'"subtype":\s*"compact_boundary".{0,400}?"type":\s*"system"')
_X_COMPACT = re.compile(r'^\{[^{]{0,160}?"type":\s*"compacted"')
_X_TURN_CTX = re.compile(r'^\{[^{]{0,160}?"type":\s*"turn_context"')
_PRE = re.compile(r'"preTokens":\s*(\d+)')
_POST = re.compile(r'"postTokens":\s*(\d+)')
_TRIGGER = re.compile(r'"trigger":\s*"(auto|manual)"')
_ALL_UUIDS = re.compile(r'"allUuids":\s*\[([^\]]*)\]')
_DISCOVERED = re.compile(r'"preCompactDiscoveredTools":\s*\[([^\]]*)\]')
_QUOTED = re.compile(r'"[^"]*"')


def tool_category(name):
    if name.startswith("mcp__") or name.startswith("mcp_"):
        return "mcp"
    return _TOOL_TO_CAT.get(name, "other")


def _ts(line):
    m = _TS.search(line[:400]) or _TS.search(line)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def _list_len(rx, line):
    m = rx.search(line)
    return len(_QUOTED.findall(m.group(1))) if m else None


def _codex_compaction(line):
    """Integers only from a Codex `compacted` record; the parsed object is dropped before returning."""
    out = {"pre": None, "post_meta": None, "trigger": "auto", "retained_user_msgs": None,
           "retained_assistant_msgs": None, "retained_verified_answers": None, "retained_history_items": None,
           "retained_preserved_msgs": None, "discovered_tools": None}
    try:
        o = json.loads(line)
    except ValueError:
        return out
    pl = o.get("payload") if isinstance(o, dict) else None
    if isinstance(pl, dict):
        rec = pl.get("latest_token_usage_record")
        usage = rec.get("usage") if isinstance(rec, dict) else None
        if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int):
            out["pre"] = usage["input_tokens"]
        rc = pl.get("retained_context")
        if isinstance(rc, dict):
            for key, field in (("retained_user_msgs", "user_messages"), ("retained_assistant_msgs", "assistant_messages"),
                               ("retained_verified_answers", "verified_answers")):
                if isinstance(rc.get(field), list):
                    out[key] = len(rc[field])
        if isinstance(pl.get("replacement_history"), list):
            out["retained_history_items"] = len(pl["replacement_history"])
    del o, pl
    return out


def scan_session_timeline(path):
    """Ordered events for one session file, numbers and enums only:
      ("req", ts|None, ctx, output_tokens, model|None)
      ("tool", ts|None, category)
      ("compact", ts|None, info)   info: pre/post_meta tokens, trigger enum, retained-evidence counts (ints|None)
    Returns (source, events) with source "codex" | "claude" | None, or (None, None) if unreadable."""
    events, seen, model, source = [], set(), None, None
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if _X_TURN_CTX.match(line):
                    m = _MODEL.search(line)
                    model = model_label(m.group(1)) if m else model
                    source = "codex"
                    continue
                if _X_COMPACT.match(line):
                    events.append(("compact", _ts(line), _codex_compaction(line)))
                    source = "codex"
                    continue
                if "compact_boundary" in line and _C_COMPACT.search(line):
                    pre, post, trig = _PRE.search(line), _POST.search(line), _TRIGGER.search(line)
                    events.append(("compact", _ts(line), {
                        "pre": int(pre.group(1)) if pre else None, "post_meta": int(post.group(1)) if post else None,
                        "trigger": trig.group(1) if trig else "unknown",
                        "retained_preserved_msgs": _list_len(_ALL_UUIDS, line),
                        "discovered_tools": _list_len(_DISCOVERED, line),
                        "retained_user_msgs": None, "retained_assistant_msgs": None,
                        "retained_verified_answers": None, "retained_history_items": None}))
                    source = source or "claude"
                    continue
                r = _request_usage(line, seen)
                if r is not None:  # the request is recorded before the tool calls it carries on the same line
                    is_codex, ctx, out, _c, _w = r
                    if is_codex:
                        source = "codex"
                    else:
                        source = source or "claude"
                        m = _MODEL.search(line)
                        model = model_label(m.group(1)) if m else model
                    events.append(("req", _ts(line), ctx, out, model))
                for rx in (_C_TOOL, _X_TOOL):
                    for tm in rx.finditer(line):
                        events.append(("tool", _ts(line), tool_category(tm.group(1))))
    except OSError:
        return None, None
    return source, events


def discover_session_files(dirs, since_ts):
    """[(mtime, path)] newest first for every *.jsonl modified at/after since_ts."""
    files = []
    for d in dirs:
        for p in glob.iglob(os.path.join(d, "**", "*.jsonl"), recursive=True):
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if mt >= since_ts:
                files.append((mt, p))
    files.sort(reverse=True)
    return files


def session_id(path):
    return os.path.splitext(os.path.basename(path))[0][-12:]


def pct(part, whole):
    return round(100.0 * part / whole, 1) if whole else 0.0


def default_session_dirs():
    dirs = [os.path.expanduser("~/.codex/sessions"), os.path.expanduser("~/.claude/projects")]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects"))
    return dirs


def session_stats(dirs, days, now):
    dirs = [d for d in (default_session_dirs() if dirs is None else dirs) if os.path.isdir(d)]
    if not dirs:
        return {"available": False, "reason": "no session directories found"}
    files = discover_session_files(dirs, now.timestamp() - days * 86400)
    cap = max_session_files()
    to_scan = files[:cap]
    scanned, flagged = 0, []
    total_reqs = total_ctx = gt100 = 0
    marathon_n = marathon_ctx = 0
    cost = write_cost = 0.0
    codex_n = codex_zero_mcp = 0
    for _, p in to_scan:
        d = scan_session_detail(p)
        reqs, ctx = d["requests"], d["ctx"]
        if not reqs:
            continue
        scanned += 1
        total_reqs += reqs
        total_ctx += ctx
        gt100 += d["ctx_gt_100k"]
        cost += d["cost_units"]
        write_cost += d["cache_write_units"]
        if reqs >= MARATHON_TURNS:
            marathon_n += 1
            marathon_ctx += ctx
        if d["codex"]:
            codex_n += 1
            codex_zero_mcp += 0 if d["mcp"] else 1
        avg = ctx // reqs
        if avg > CTX_LIMIT or reqs > REQ_LIMIT:
            flagged.append({"session": session_id(p), "requests": reqs,
                            "avg_context_tokens": avg, "total_input_tokens": ctx})
    flagged.sort(key=lambda s: s["total_input_tokens"], reverse=True)
    return {"available": True, "files_found": len(files),
            "files_discovered": len(files), "files_scanned": len(to_scan), "files_truncated": len(files) - len(to_scan),
            "max_session_files": cap, "sessions_scanned": scanned,
            "total_requests": total_reqs, "total_input_tokens": total_ctx,
            "flagged_count": len(flagged), "flagged": flagged[:10],
            "marathon": {
                "turn_threshold": MARATHON_TURNS,
                "marathon_200t_sessions": marathon_n,
                "marathon_200t_token_share_pct": pct(marathon_ctx, total_ctx),
                "gt_100k_ctx_token_share_pct": pct(gt100, total_ctx),
                "cache_write_cost_share_est_pct": pct(write_cost, cost),
                "codex_sessions": codex_n,
                "zero_mcp_codex_sessions": codex_zero_mcp,
            }}


# ---------------------------------------------------------------- founder corrections (category counts only)

def default_corrections():
    base = os.environ.get("CORRECTIONS_DIR") or os.path.expanduser("~/SISO_Workspace/_data/intent")
    return [os.path.join(base, "corrections.jsonl")]  # SISO's house only; a client's file is never read here


def correction_stats(paths, days, now):
    found = [p for p in (default_corrections() if paths is None else paths) if os.path.exists(p)]
    if not found:
        return {"available": False, "reason": "no corrections.jsonl found"}
    since = iso_z(now - timedelta(days=days))
    causes, total = {}, 0
    for p in found:
        try:
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(row, dict) or str(row.get("at", "9"))[:10] < since[:10]:
                        continue
                    if row.get("label") == "CORRECTION":
                        key = re.sub(r"[^a-z0-9_-]", "", str(row.get("cause") or "other").lower())[:32] or "other"
                        causes[key] = causes.get(key, 0) + 1
                        total += 1
        except OSError:
            continue
    return {"available": True, "total": total, "by_cause": dict(sorted(causes.items(), key=lambda kv: -kv[1]))}


# ---------------------------------------------------------------- machine chokepoints

_LAUNCHD_PREFIXES = ("com.siso.", "actions.runner", "space.sisolabs.")
_SYSTEMD_UNIT = re.compile(r"^[A-Za-z0-9@._:-]+\.(?:service|timer|socket|path|scope|target|mount)$")
_SYSTEMD_STATE = re.compile(r"^[a-z0-9-]+$")


def launchctl_failures(text):
    bad, seen = [], set()
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        pid, status, label = parts
        if not label.startswith(_LAUNCHD_PREFIXES) or label in seen:
            continue
        try:
            code = int(status)
        except ValueError:
            continue
        if pid == "-" and code != 0:
            seen.add(label)
            bad.append({"label": label, "last_exit": code, "killed": code < 0})
    return bad


def systemd_failures(text):
    """Parse `systemctl --user --failed --plain --no-legend` into unit name + fixed states only.
    Descriptions are discarded so command lines or local paths never enter aggregate reports."""
    bad, seen = [], set()
    for raw_line in text.splitlines():
        line = raw_line.lstrip(" \t●×*")
        parts = line.split()
        if len(parts) < 4:
            continue
        unit, load, active, sub = parts[0], parts[1].lower(), parts[2].lower(), parts[3].lower()
        if unit in seen or not _SYSTEMD_UNIT.match(unit):
            continue
        if not (_SYSTEMD_STATE.match(load) and _SYSTEMD_STATE.match(active) and _SYSTEMD_STATE.match(sub)):
            continue
        if active != "failed" and sub != "failed":
            continue
        seen.add(unit)
        bad.append({"unit": unit, "load": load, "active": active, "sub": sub})
    return bad


def _probe_services(sysname, launchctl_text=None, systemd_text=None, run_probe=None):
    runner = run_probe or (lambda argv: subprocess.run(argv, capture_output=True, text=True, timeout=8))
    if sysname == "Darwin":
        manager = "launchd"
        if launchctl_text is not None:
            raw = launchctl_text
            probe = {"manager": manager, "status": "ok", "available": True, "reason": None}
        else:
            raw = None
            try:
                res = runner(["launchctl", "list"])
            except (OSError, subprocess.TimeoutExpired) as e:
                probe = {"manager": manager, "status": "unavailable", "available": False,
                         "reason": f"launchctl unavailable ({type(e).__name__})"}
            else:
                if res.returncode != 0:
                    probe = {"manager": manager, "status": "unavailable", "available": False,
                             "reason": f"launchctl exited {res.returncode}"}
                else:
                    raw = res.stdout or ""
                    probe = {"manager": manager, "status": "ok", "available": True, "reason": None}
        failed_launch = launchctl_failures(raw) if raw else []
        failed_services = [{"manager": manager, "unit": a["label"], **a} for a in failed_launch]
        return probe, failed_services, failed_launch, []
    if sysname == "Linux":
        manager = "systemd-user"
        if systemd_text is not None:
            raw = systemd_text
            probe = {"manager": manager, "status": "ok", "available": True, "reason": None}
        else:
            raw = None
            try:
                res = runner(["systemctl", "--user", "--failed", "--plain", "--no-legend", "--no-pager"])
            except (OSError, subprocess.TimeoutExpired) as e:
                probe = {"manager": manager, "status": "unavailable", "available": False,
                         "reason": f"systemctl unavailable ({type(e).__name__})"}
            else:
                if res.returncode != 0 and not (res.stdout or "").strip():
                    probe = {"manager": manager, "status": "unavailable", "available": False,
                             "reason": f"systemctl --user exited {res.returncode}"}
                else:
                    raw = res.stdout or ""
                    probe = {"manager": manager, "status": "ok", "available": True, "reason": None}
        failed_systemd = systemd_failures(raw) if raw else []
        failed_services = [{"manager": manager, **u} for u in failed_systemd]
        return probe, failed_services, [], failed_systemd
    probe = {"manager": None, "status": "unsupported", "available": False,
             "reason": f"unsupported service manager for {sysname}"}
    return probe, [], [], []


def machine_stats(disk_path="/", launchctl_text=None, systemd_text=None, system=None, run_probe=None):
    out = {}
    try:
        u = shutil.disk_usage(disk_path)
        out["disk_free_gib"] = round(u.free / 2**30, 1)
        out["disk_used_pct"] = round(100 * (u.total - u.free) / u.total, 1)
    except OSError:
        out["disk_free_gib"] = None
    if system is not None:
        sysname = system
    elif launchctl_text is not None and systemd_text is None:
        sysname = "Darwin"
    elif systemd_text is not None and launchctl_text is None:
        sysname = "Linux"
    else:
        sysname = os.uname().sysname
    probe, failed_services, failed_launch, failed_systemd = _probe_services(
        sysname, launchctl_text=launchctl_text, systemd_text=systemd_text, run_probe=run_probe)
    out["os"] = sysname
    out["service_manager"] = probe["manager"] or "unsupported"
    out["service_probe"] = probe
    out["failed_services"] = failed_services
    out["failed_launch_agents"] = failed_launch
    out["failed_systemd_units"] = failed_systemd
    return out


# ---------------------------------------------------------------- ranked action queue

def action_queue(t3, sessions, corrections, machine, top, relay=None):
    q = []

    def add(sev, sink, evidence, fix):
        q.append({"severity": min(100, int(sev)), "sink": sink, "evidence": evidence, "fix": fix})

    free = machine.get("disk_free_gib")
    if free is not None and free < 40:
        add(95 if free < 10 else 80 if free < 20 else 55, "boot disk low",
            f"{free} GiB free on /", "bin/mini-disk-floor   # clears proven-safe caches; then `estate doctor`")
    services = machine.get("failed_services")
    if services is None:
        services = [{"manager": "launchd", "unit": a["label"], **a} for a in machine.get("failed_launch_agents", [])]
    seen_services = set()
    emitted_services = 0
    for svc in services:
        name = svc.get("label") or svc.get("unit")
        if not name or name in seen_services:
            continue
        seen_services.add(name)
        emitted_services += 1
        if emitted_services > 5:
            break
        if svc.get("manager") == "systemd-user" or ("unit" in svc and "label" not in svc):
            add(55, f"systemd user unit failing: {name}", f"state {svc.get('active', 'failed')}/{svc.get('sub', 'failed')}",
                f"systemctl --user status {name} && journalctl --user -u {name} -n 50")
        else:
            add(70 if svc.get("killed") else 50, f"LaunchAgent failing: {name}", f"last exit {svc.get('last_exit')}",
                f"launchctl kickstart -k gui/$(id -u)/{name}")
    if t3.get("available"):
        if t3["stale_running_gt_6h"]:
            add(60 + min(30, t3["stale_running_gt_6h"] * 5), "T3 runs stuck in running >6h",
                f"{t3['stale_running_gt_6h']} runs", "siso-stalled   # the chats that stopped, and why")
        if t3["stuck_queued_gt_6h"]:
            add(50 + min(30, t3["stuck_queued_gt_6h"] * 5), "T3 runs queued >6h",
                f"{t3['stuck_queued_gt_6h']} runs", "bin/siso-owner-status   # find owners that never started")
        if t3["failure_rate"] >= 0.03 and t3["failed_or_interrupted"] >= 3:
            add(40 + t3["failure_rate"] * 300, "failed / interrupted T3 runs",
                f"{t3['failed_or_interrupted']} of {t3['runs_in_window']} runs ({t3['failure_rate']:.1%})",
                "bin/siso-resume --help   # resume or re-launch interrupted owners from checkpoints")
        if t3["bloated_thread_count"]:
            worst = t3["bloated_threads"][0]
            live = t3.get("bloated_unsettled_count")
            relayed = (relay or {}).get("relays_in_window")
            add(35 + min(40, t3["bloated_thread_count"] * 2), "bloated T3 threads (>500 items or >15 runs)",
                f"{t3['bloated_thread_count']} threads" + (f" ({live} still unsettled)" if live is not None else "")
                + f"; worst {worst['thread']} = {worst['items']} items / {worst['runs']} runs"
                + (f"; {relayed} relay-packs in the window" if relayed is not None else ""),
                RELAY_HOW + " (bin/fleet.py lists them as RELAY); settle or archive the old thread")
    if sessions.get("available") and sessions["flagged_count"]:
        worst = sessions["flagged"][0]
        add(45 + min(40, sessions["flagged_count"] * 3), "token-heavy sessions (>100K avg context or >200 requests)",
            f"{sessions['flagged_count']} sessions; worst {worst['session']}: {worst['requests']} reqs @ "
            f"{worst['avg_context_tokens']:,} avg ctx", "split long sessions at a checkpoint: bin/siso-resume save, then start fresh")
    if sessions.get("available") and sessions.get("files_truncated"):
        add(30, "session scan truncated", f"{sessions['files_truncated']} of {sessions['files_discovered']} files skipped "
            f"(cap {sessions['max_session_files']})", "re-run with SISO_FRICTION_MAX_SESSION_FILES raised so no session is dropped")
    mar = sessions.get("marathon") or {}
    if sessions.get("available") and mar.get("marathon_200t_token_share_pct", 0) >= 50:
        add(50 + min(40, mar["marathon_200t_token_share_pct"] / 2.5), "marathon sessions (>=200 turns) dominate input",
            f"{mar['marathon_200t_sessions']} sessions = {mar['marathon_200t_token_share_pct']}% of input tokens; "
            f"{mar['gt_100k_ctx_token_share_pct']}% sent at >100K ctx",
            "bin/siso-session-guard audit   # cap context at 80-120K and relay at 60-100 turns")
    if corrections.get("available") and corrections["total"]:
        top_cause, n = next(iter(corrections["by_cause"].items()))
        add(40 + min(40, corrections["total"] * 2), f"founder corrections ({top_cause} leads)",
            f"{corrections['total']} in window; " + ", ".join(f"{k}={v}" for k, v in list(corrections["by_cause"].items())[:4]),
            "kit/score/score.py   # then fix the top cause at its source (hook, brief or prompt)")
    q.sort(key=lambda r: -r["severity"])
    for i, r in enumerate(q, 1):
        r["rank"] = i
    return q[:top]


def relay_stats(t3, days, now, path=None):
    """The relay line against what happened: threads past it, how many are still in use, and how many relay-packs
    ran in the window (siso-chain's receipts: time, hop, ids, bytes; never the goal). A missing log counts 0."""
    path = os.path.expanduser(path or os.environ.get("SISO_CHAIN_RELAY_LOG") or RELAY_LOG)
    since = (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    relays, hops, logged = 0, {}, True
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and str(row.get("ts") or "") >= since:
                    relays += 1
                    hop = str(row.get("hop") or "?")
                    hops[hop] = hops.get(hop, 0) + 1
    except OSError:
        logged = False
    return {"line": {"items": BLOAT_ITEMS, "runs": BLOAT_RUNS}, "how": RELAY_HOW,
            "over_line": t3.get("bloated_thread_count") if t3.get("available") else None,
            "over_line_unsettled": t3.get("bloated_unsettled_count") if t3.get("available") else None,
            "relays_in_window": relays, "relays_by_hop": dict(sorted(hops.items())), "relay_log_found": logged}


def report(days=7, top=5, t3_db=None, sessions_dirs=None, corrections_paths=None, now=None,
           disk_path="/", launchctl_text=None, systemd_text=None, system=None, run_probe=None, relays_path=None):
    now = now or datetime.now(timezone.utc)
    t3 = t3_stats(find_t3_db(t3_db), days, now)
    relay = relay_stats(t3, days, now, relays_path)
    sessions = session_stats(sessions_dirs, days, now)
    corr = correction_stats(corrections_paths, days, now)
    machine = machine_stats(disk_path, launchctl_text, systemd_text=systemd_text, system=system, run_probe=run_probe)
    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "window_days": days,
        "privacy": {"aggregate_only": True, "message_text_read": False, "transcript_text_kept": False,
                    "credentials_read": False},
        "t3": t3, "sessions": sessions, "corrections": corr, "machine": machine, "relay": relay,
        "action_queue": action_queue(t3, sessions, corr, machine, top, relay),
    }


def render(rep):
    lines = [f"siso-friction  last {rep['window_days']}d  ({rep['generated_at']})  aggregate numbers only", ""]
    t3 = rep["t3"]
    if t3.get("available"):
        lines.append(f"T3        {t3['threads_in_window']} threads, {t3['runs_in_window']} runs; running {t3['running']}, "
                     f"waiting {t3['waiting']}, failed/interrupted {t3['failed_or_interrupted']}, "
                     f"bloated threads {t3['bloated_thread_count']}")
    else:
        lines.append(f"T3        unavailable ({t3.get('reason')})")
    r = rep.get("relay")
    if r:
        past = "?" if r["over_line"] is None else r["over_line"]
        live = "" if r["over_line_unsettled"] is None else f", {r['over_line_unsettled']} still unsettled"
        lines.append(f"Relay     line >{r['line']['items']} items or >{r['line']['runs']} runs: {past} threads past it{live}; "
                     f"{r['relays_in_window']} relay-packs in the window")
    s = rep["sessions"]
    lines.append(f"Sessions  {s['sessions_scanned']} scanned, {s['flagged_count']} token-heavy, "
                 f"{s['total_input_tokens']:,} input tokens" if s.get("available") else f"Sessions  unavailable ({s.get('reason')})")
    if s.get("available"):
        mar = s["marathon"]
        lines.append(f"Files     {s['files_discovered']} discovered, {s['files_scanned']} scanned, {s['files_truncated']} truncated")
        lines.append(f"Marathon  {mar['marathon_200t_sessions']} sessions >=200t = {mar['marathon_200t_token_share_pct']}% of input; "
                     f">100K ctx {mar['gt_100k_ctx_token_share_pct']}%; cache-write cost ~{mar['cache_write_cost_share_est_pct']}%; "
                     f"Codex with zero MCP {mar['zero_mcp_codex_sessions']}/{mar['codex_sessions']}")
    c = rep["corrections"]
    lines.append(f"Founder   {c['total']} corrections " + str(c["by_cause"]) if c.get("available") else f"Founder   unavailable ({c.get('reason')})")
    m = rep["machine"]
    probe = m.get("service_probe")
    if probe and not probe.get("available"):
        svc_summary = f"service probe {probe.get('status')} ({probe.get('reason')})"
    else:
        mgr = (probe or {}).get("manager") or "launchd"
        failing = m["failed_services"] if "failed_services" in m else m.get("failed_launch_agents", [])
        svc_summary = f"failing services ({mgr}) {len(failing)}"
    lines.append(f"Machine   disk free {m.get('disk_free_gib')} GiB; {svc_summary}")
    lines += ["", "Ranked action queue:"]
    for r in rep["action_queue"] or []:
        lines += [f"  {r['rank']}. [{r['severity']}] {r['sink']}: {r['evidence']}", f"       fix: {r['fix']}"]
    if not rep["action_queue"]:
        lines.append("  nothing above threshold")
    return "\n".join(lines)
