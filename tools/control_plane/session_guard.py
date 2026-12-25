"""siso-session-guard: advisory session-size meter and context-cap auditor.

  audit [--json]                          read-only: context-cap keys in Claude/Codex configs + long sessions
  check --turns N --ctx TOKENS [--json]   advisory band ok / high / very-high; always exit 0 on valid input
  decide --ctx TOKENS --turns N [...]     seam-aware relay decision (0 continue / 1 defer to seam / 2 relay now)
  measure [--days N] [--json]             per model + machine: context growth, compactions, recovery vs fresh start
                                          (+ an `adoption` block, below)
  adoption [--days N] [--json]            efficiency-tool calls per UTC day x model: codegraph find/slice,
                                          lease_check, quiet-pass, siso-chain, token-factory; nested-call aware;
                                          plus `denominators`: W1 wrapped tests, W2 factory pr, W3 codegraph search,
                                          W4 seat hooks, FF-3 META vs PRODUCT sessions/tokens (UNMEASURED, never 0)

Advisory only (the owner, 13 Dec 2026): nothing here resets, compacts, moves or ends a session, and no exit code is meant
to block a hook or wrapper. Exit 2 means bad input; exit 3 means `measure`/`adoption` found more session files than the
cap and refused to count a silent subset. The thresholds are lines for a human to read. The
"1.74x" gain once claimed for cutting sessions short is a hypothesis; `measure` reports what this machine shows.

Privacy wall: config files are reduced to an allowlist of numeric/boolean context-tuning keys
(autoCompactWindow, subagentPromptCacheTtl, model_context_window, model_auto_compact_token_limit). Nothing else is
returned, printed or kept: no auth/secret keys, env blocks, paths, prompts or message text. Codex TOML is never parsed
as a whole; only top-level `key = <digits>` lines for the two allowlisted keys are matched. Configs are labelled by
seat name, never by path. Session logs go through friction.scan_session_detail (digits and booleans only).
"""
import argparse
import calendar
import glob
import json
import os
import re
import sys
import time

from . import friction as F

# advisory lines (not limits). They came from Dec 12-13 Mini forensics whose turn counts were inflated by the
# duplicate-usage bug fixed in friction._request_usage; treat them as reading aids until `measure` says otherwise.
HIGH_CTX, VERY_HIGH_CTX = 100_000, 120_000
HIGH_TURNS, VERY_HIGH_TURNS = 60, 100
# config audit thresholds
MAX_AUTO_COMPACT_WINDOW = 160_000
MAX_CODEX_WINDOW_UNCAPPED = 200_000
CODEX_COMPACT_LIMIT = 120_000
# active marathon detection
ACTIVE_HOURS = 6
ACTIVE_TURNS = 80
ACTIVE_AVG_CTX = 120_000

CLAUDE_KEYS = ("autoCompactWindow", "subagentPromptCacheTtl")
CODEX_KEYS = ("model_context_window", "model_auto_compact_token_limit")
_TOML_KEY = re.compile(r"^\s*(model_context_window|model_auto_compact_token_limit)\s*=\s*(\d+)\s*(?:#.*)?$")
_TOML_SECTION = re.compile(r"^\s*\[")
_TTL_STR = re.compile(r"^\d{1,7}[smhd]?$")

IDLE_GAP_S = 30 * 60  # request pairs further apart than this are idle time, not growth rate
# Seam-aware relay economics (IDEA-095 / SCOUT-014):
# Seam resume costs p50 4 requests vs mid-task resume p50 11 requests (extra r = 7 requests) at base prefix c0 = 16.6k.
DEFAULT_BASE_CTX = 16_600
DEFAULT_RESUME_REQS = 7
ACCRETION_CTX = 40_000
ACCRETION_IDLE_S = 3600
RELAY_COMMAND = "siso-chain relay-pack"
ADVISORY_NOTE = ("advisory only: nothing is changed automatically. Larger context makes every later turn re-send "
                 "more tokens; whether stopping early pays off is unproven here (the 1.74x figure is a hypothesis). "
                 "See `siso-session-guard measure` for this machine's numbers.")


# ---------------------------------------------------------------- advisory band

def band_for(turns, ctx):
    if ctx >= VERY_HIGH_CTX or turns >= VERY_HIGH_TURNS:
        return "very-high"
    if ctx >= HIGH_CTX or turns >= HIGH_TURNS:
        return "high"
    return "ok"


def check(turns, ctx):
    """Advisory reading for one session. Never blocks: exit_code is 0 for every valid input."""
    turns, ctx = int(turns), int(ctx)
    if turns < 0 or ctx < 0:
        raise ValueError("turns and ctx must be >= 0")
    band = band_for(turns, ctx)
    over = []
    for metric, value, high, very in (("ctx_tokens", ctx, HIGH_CTX, VERY_HIGH_CTX),
                                      ("turns", turns, HIGH_TURNS, VERY_HIGH_TURNS)):
        if value >= high:
            over.append({"metric": metric, "value": value, "line": very if value >= very else high,
                         "band": "very-high" if value >= very else "high"})
    return {"advisory": True, "band": band, "exit_code": 0, "turns": turns, "ctx_tokens": ctx,
            "measured": {"ctx_per_turn_avg": round(ctx / turns) if turns else None,
                         "ctx_vs_high_line": round(ctx / HIGH_CTX, 3), "turns_vs_high_line": round(turns / HIGH_TURNS, 3)},
            "over": over,
            "lines": {"high_ctx": HIGH_CTX, "very_high_ctx": VERY_HIGH_CTX,
                      "high_turns": HIGH_TURNS, "very_high_turns": VERY_HIGH_TURNS},
            "note": ADVISORY_NOTE}


# ---------------------------------------------------------------- seam-aware relay decision (IDEA-095)

def defer_window(ctx, start_ctx=None, resume_reqs=DEFAULT_RESUME_REQS):
    """Max remaining requests to a task seam where finishing beats relaying mid-task: floor(r * c0 / (ctx - c0)).
    Returns None when ctx <= c0 (no carried-context savings over a fresh prefix)."""
    ctx, r = int(ctx), int(resume_reqs)
    if ctx < 0 or r < 0:
        raise ValueError("ctx and resume_reqs must be >= 0")
    c0 = DEFAULT_BASE_CTX if start_ctx is None else int(start_ctx)
    if c0 < 0:
        raise ValueError("start_ctx must be >= 0")
    if c0 == 0:
        c0 = DEFAULT_BASE_CTX
    if ctx <= c0:
        return None
    return (r * c0) // (ctx - c0)


def decide(ctx, turns, seam=False, remaining=None, idle_s=None, same_artifact=False,
           start_ctx=None, resume_reqs=DEFAULT_RESUME_REQS):
    """Pure numeric seam-aware relay decision (IDEA-095) beside `check`.

    Rules (same 100k/120k and 60/100 thresholds; exit codes 0=continue, 1=defer_to_seam, 2=relay_now):
      - Warn band (100k-120k ctx or 60-99 turns) mid-task: defer relay to the next seam instead of /compact (exit 1).
      - Past 120k ctx or >=100 turns mid-task: relay now (exit 2), UNLESS a seam is within
        floor(r * c0 / (ctx - c0)) requests (1 <= remaining <= defer_window), in which case defer to seam (exit 1).
      - At a task seam (seam=True): relay now (exit 2) if over warn threshold OR if reusing violates the
        task-accretion floor (only reuse when same_artifact=True AND ctx < 40k AND idle_s < 3600, or fresh 0/0).
    Names `siso-chain relay-pack` as the relay command; never recommends /compact.
    """
    ctx, turns, r = int(ctx), int(turns), int(resume_reqs)
    if ctx < 0 or turns < 0 or r < 0:
        raise ValueError("ctx, turns and resume_reqs must be >= 0")
    if remaining is not None:
        remaining = int(remaining)
        if remaining < 0:
            raise ValueError("remaining must be >= 0")
    if idle_s is not None:
        idle_s = float(idle_s)
        if idle_s < 0:
            raise ValueError("idle_s must be >= 0")
    if start_ctx is not None:
        start_ctx = int(start_ctx)
        if start_ctx < 0:
            raise ValueError("start_ctx must be >= 0")

    c0 = DEFAULT_BASE_CTX if not start_ctx else start_ctx
    band = band_for(turns, ctx)
    window = defer_window(ctx, c0, r)
    seam_flag = bool(seam)
    same_flag = bool(same_artifact)

    if seam_flag:
        if band in ("high", "very-high"):
            action, exit_code, reason = "relay_now", 2, "at_seam_over_threshold"
        elif ctx == 0 and turns == 0:
            action, exit_code, reason = "continue", 0, "fresh_session"
        elif same_flag and ctx < ACCRETION_CTX and (idle_s is None or idle_s < ACCRETION_IDLE_S):
            action, exit_code, reason = "continue", 0, "seam_reuse_allowed"
        else:
            action, exit_code, reason = "relay_now", 2, "seam_new_task_relay"
    else:
        if band == "ok":
            action, exit_code, reason = "continue", 0, "within_budget"
        elif band == "high":
            action, exit_code, reason = "defer_to_seam", 1, "warn_band_defer_to_seam"
        else:
            if remaining is not None and remaining > 0 and window is not None and remaining <= window:
                action, exit_code, reason = "defer_to_seam", 1, "seam_within_defer_window"
            else:
                action, exit_code, reason = "relay_now", 2, "past_threshold_relay_now"

    return {
        "schema": "siso.session-decide/1",
        "action": action,
        "exit_code": exit_code,
        "band": band,
        "reason": reason,
        "command": RELAY_COMMAND if action != "continue" else None,
        "use_compact": False,
        "inputs": {
            "ctx": ctx,
            "turns": turns,
            "seam": seam_flag,
            "remaining": remaining,
            "idle_s": idle_s,
            "same_artifact": same_flag,
            "start_ctx": c0,
            "resume_reqs": r,
        },
        "math": {
            "c0": c0,
            "r": r,
            "defer_window": window,
            "carried_per_req": max(0, ctx - c0),
            "mid_task_penalty_tokens": r * c0,
        },
        "lines": {
            "accretion_ctx": ACCRETION_CTX,
            "accretion_idle_s": ACCRETION_IDLE_S,
            "high_ctx": HIGH_CTX,
            "very_high_ctx": VERY_HIGH_CTX,
            "high_turns": HIGH_TURNS,
            "very_high_turns": VERY_HIGH_TURNS,
        },
    }


# ---------------------------------------------------------------- config audit (allowlist only)

def _num_or_bool(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v
    if isinstance(v, str) and _TTL_STR.match(v.strip()):
        return v.strip()  # e.g. "1h" / "3600": a short duration, never free text
    return None


def claude_config_dirs():
    """[(seat_label, dir)] — labels only ever leave this module."""
    env = os.environ.get("SISO_GUARD_CLAUDE_DIRS")
    if env:
        dirs = [d for d in env.split(os.pathsep) if d]
    else:
        dirs = [os.path.expanduser("~/.claude")] + sorted(glob.glob(os.path.expanduser("~/.config/claude-*")))
        if os.environ.get("CLAUDE_CONFIG_DIR"):
            dirs.append(os.environ["CLAUDE_CONFIG_DIR"])
    out, seen = [], set()
    for d in dirs:
        real = os.path.realpath(d)
        if real in seen:
            continue
        seen.add(real)
        base = os.path.basename(d.rstrip("/"))
        label = "default" if base == ".claude" else re.sub(r"^claude-", "", base)
        out.append(("claude:" + re.sub(r"[^A-Za-z0-9_.-]", "", label)[:32], d))
    return out


def codex_config_path():
    env = os.environ.get("SISO_GUARD_CODEX_CONFIG")
    if env:
        return env
    return os.path.join(os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex"), "config.toml")


def read_claude_keys(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    keys = {k: _num_or_bool(data.get(k)) for k in CLAUDE_KEYS}  # everything else is dropped right here
    del data
    return keys


def read_codex_keys(path):
    keys = {k: None for k in CODEX_KEYS}
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if _TOML_SECTION.match(line):
                    break  # top-level keys only; tables (profiles, mcp servers, env) are never read
                m = _TOML_KEY.match(line)
                if m:
                    keys[m.group(1)] = int(m.group(2))
    except OSError:
        return None
    return keys


def audit_configs():
    rows = []
    for label, d in claude_config_dirs():
        path = os.path.join(d, "settings.json")
        if not os.path.isfile(path):
            continue
        keys = read_claude_keys(path)
        if keys is None:
            rows.append({"config": label, "kind": "claude", "readable": False, "keys": {}, "flags": []})
            continue
        flags = []
        acw = keys["autoCompactWindow"]
        if isinstance(acw, (int, float)) and not isinstance(acw, bool) and acw > MAX_AUTO_COMPACT_WINDOW:
            flags.append({"flag": "auto_compact_window_high", "value": acw, "limit": MAX_AUTO_COMPACT_WINDOW,
                          "fix": (f"window above {MAX_AUTO_COMPACT_WINDOW}; no measured gain from a lower compact window yet "
                                  "(laptop 14d: work after a compaction cost 0.6x a fresh start). "
                                  "Run `siso-session-guard measure` before changing it")})
        if keys["subagentPromptCacheTtl"] is None:
            flags.append({"flag": "subagent_prompt_cache_ttl_missing",
                          "fix": "set subagentPromptCacheTtl so subagent prompts reuse cache instead of re-writing it"})
        rows.append({"config": label, "kind": "claude", "readable": True, "keys": keys, "flags": flags})
    cpath = codex_config_path()
    if os.path.isfile(cpath):
        keys = read_codex_keys(cpath)
        if keys is None:
            rows.append({"config": "codex", "kind": "codex", "readable": False, "keys": {}, "flags": []})
        else:
            flags = []
            win, lim = keys["model_context_window"], keys["model_auto_compact_token_limit"]
            if win is not None and win > MAX_CODEX_WINDOW_UNCAPPED and not (lim is not None and lim <= CODEX_COMPACT_LIMIT):
                flags.append({"flag": "codex_window_uncapped", "value": win, "compact_limit": lim,
                              "fix": ("no auto-compact limit; no measured gain from adding one yet "
                                      "(laptop 14d: work after a compaction cost 0.6x a fresh start). "
                                      "Run `siso-session-guard measure` before changing it")})
            rows.append({"config": "codex", "kind": "codex", "readable": True, "keys": keys, "flags": flags})
    return rows


# ---------------------------------------------------------------- active marathon sessions

def active_marathons(dirs=None, now=None, hours=ACTIVE_HOURS):
    now = time.time() if now is None else now
    dirs = [d for d in (dirs or F.default_session_dirs()) if os.path.isdir(d)]
    files = F.discover_session_files(dirs, now - hours * 3600)
    cap = F.max_session_files()
    hot = []
    for _, p in files[:cap]:
        d = F.scan_session_detail(p)
        if not d["requests"]:
            continue
        avg = d["ctx"] // d["requests"]
        if d["requests"] > ACTIVE_TURNS or avg > ACTIVE_AVG_CTX:
            sid = F.session_id(p)
            hot.append({"session": sid, "kind": "codex" if d["codex"] else "claude", "turns": d["requests"],
                        "avg_ctx_tokens": avg, "total_input_tokens": d["ctx"],
                        "advisory_band": band_for(d["requests"], avg)})
    hot.sort(key=lambda h: -h["total_input_tokens"])
    return {"window_hours": hours, "files_discovered": len(files), "files_scanned": min(len(files), cap),
            "files_truncated": max(0, len(files) - cap), "active_marathon_count": len(hot), "sessions": hot[:10]}


def audit(session_dirs=None, now=None):
    cfg = audit_configs()
    mar = active_marathons(session_dirs, now)
    flags = sum(len(r["flags"]) for r in cfg)
    status = "attention" if flags or mar["active_marathon_count"] else "ok"
    return {"status": status, "privacy": {"allowlisted_keys_only": True, "paths_printed": False,
                                          "secrets_read": False, "message_text_read": False},
            "configs": cfg, "config_flag_count": flags, "marathons": mar}


# ---------------------------------------------------------------- measure (numbers + enums only)

UNKNOWN_FIELDS = ("requests_without_timestamp", "sessions_without_model", "compactions_without_fired_at",
                  "compactions_without_post_request", "recovery_unknown_codex_exec_only",
                  "fresh_unknown_codex_exec_only", "growth_pairs_untimed", "growth_pairs_idle_excluded")


def machine_label(explicit=None):
    import socket
    raw = explicit or os.environ.get("SISO_MACHINE") or socket.gethostname()
    return re.sub(r"[^a-z0-9-]", "", raw.lower().split(".")[0])[:32] or "unknown"


def measure_session_dirs():
    dirs = list(F.default_session_dirs()) + [os.path.join(d, "projects") for _, d in claude_config_dirs()]
    out, seen = [], set()
    for d in dirs:
        real = os.path.realpath(d)
        if real not in seen and os.path.isdir(d):
            seen.add(real)
            out.append(d)
    return out


def _q(vals, q):
    vals = sorted(v for v in vals if v is not None)
    if not vals:
        return None
    return vals[min(len(vals) - 1, int(round(q * (len(vals) - 1))))]


def _ratio(a, b, nd=2):
    return round(a / b, nd) if a is not None and b else None


def _first_useful(events, start, stop, source):
    """(requests, tokens) from events[start:stop] up to the first useful tool call, or None if none occurs.
    Claude logs a request before its tool calls; Codex logs it after, so Codex also counts the next request."""
    reqs = toks = 0
    for i in range(start, stop):
        e = events[i]
        if e[0] == "req":
            reqs += 1
            toks += e[2] + e[3]
        elif e[0] == "tool" and e[2] == F.USEFUL_TOOL_CATEGORY:
            if source == "codex":
                for j in range(i + 1, stop):
                    if events[j][0] == "req":
                        reqs += 1
                        toks += events[j][2] + events[j][3]
                        break
            return reqs, toks
    return None


def analyse_session(source, events, subagent=False):
    """One session's numbers. Never imputes: a value that cannot be measured is None and counted in `unknown`."""
    unk = dict.fromkeys(UNKNOWN_FIELDS, 0)
    reqs = [i for i, e in enumerate(events) if e[0] == "req"]
    models = {}
    for i in reqs:
        if events[i][4]:
            models[events[i][4]] = models.get(events[i][4], 0) + 1
        if events[i][1] is None:
            unk["requests_without_timestamp"] += 1
    if not models:
        unk["sessions_without_model"] = 1
    cats = {}
    for e in events:
        if e[0] == "tool":
            cats[e[2]] = cats.get(e[2], 0) + 1
    # Codex in code mode sends edits through `exec`; with no write-category call the enum cannot see useful work.
    blind = source == "codex" and not cats.get(F.USEFUL_TOOL_CATEGORY) and bool(cats.get("exec"))
    comp_idx = [i for i, e in enumerate(events) if e[0] == "compact"]
    first_req = reqs[0] if reqs else len(events)
    # growth: consecutive requests with no compaction between them
    d_sum = pairs = d_timed = secs = 0
    for a, b in zip(reqs, reqs[1:]):
        if any(a < c < b for c in comp_idx):
            continue
        delta = events[b][2] - events[a][2]
        d_sum += delta
        pairs += 1
        ta, tb = events[a][1], events[b][1]
        if ta is None or tb is None or tb < ta:
            unk["growth_pairs_untimed"] += 1
        elif tb - ta > IDLE_GAP_S:
            unk["growth_pairs_idle_excluded"] += 1
        else:
            d_timed += delta
            secs += tb - ta
    comps = []
    bounds = comp_idx + [len(events)]
    for k, ci in enumerate(comp_idx):
        info = events[ci][2]
        at_start = ci < first_req
        before = [i for i in reqs if i < ci]
        after = [i for i in reqs if ci < i < bounds[k + 1]]
        fired = info.get("pre")
        if fired is None and before and not at_start:
            fired = events[before[-1]][2]
        post = events[after[0]][2] if after else None
        if fired is None and not at_start:
            unk["compactions_without_fired_at"] += 1
        if post is None:
            unk["compactions_without_post_request"] += 1
        if blind:
            rec, recovered = None, None
            unk["recovery_unknown_codex_exec_only"] += 1
        else:
            rec = _first_useful(events, ci + 1, bounds[k + 1], source)
            recovered = rec is not None
        retained = {key: info.get(key) for key in ("retained_preserved_msgs", "discovered_tools", "retained_user_msgs",
                                                    "retained_assistant_msgs", "retained_verified_answers",
                                                    "retained_history_items")}
        comps.append({"at_start": at_start, "trigger": info.get("trigger") or "unknown",
                      "fired_at": None if at_start else fired, "post": post,
                      "drop": fired - post if fired is not None and post is not None and not at_start else None,
                      "recovered": recovered, "recovery_requests": rec[0] if rec else None,
                      "recovery_tokens": rec[1] if rec else None,
                      "requests_after": len(after),
                      "useful_after": sum(1 for i in range(ci + 1, bounds[k + 1])
                                          if events[i][0] == "tool" and events[i][2] == F.USEFUL_TOOL_CATEGORY),
                      "retained": retained})
    fresh = not (comp_idx and comp_idx[0] < first_req)
    fresh_cost, fresh_reached = None, None
    seg_end = comp_idx[0] if comp_idx else len(events)
    if fresh and reqs:
        if blind:
            unk["fresh_unknown_codex_exec_only"] = 1
        else:
            fresh_cost = _first_useful(events, 0, seg_end, source)
            fresh_reached = fresh_cost is not None
    return {"source": source or "unknown", "model": max(models, key=models.get) if models else None,
            "subagent": subagent, "requests": len(reqs), "input_tokens": sum(events[i][2] for i in reqs),
            "output_tokens": sum(events[i][3] for i in reqs), "tools": cats, "blind": blind,
            "growth": {"delta": d_sum, "pairs": pairs, "delta_timed": d_timed, "seconds": secs},
            "compactions": comps, "fresh": fresh and bool(reqs), "fresh_reached": fresh_reached,
            "fresh_requests": fresh_cost[0] if fresh_cost else None,
            "fresh_tokens": fresh_cost[1] if fresh_cost else None,
            "fresh_segment_requests": sum(1 for i in reqs if i < seg_end) if fresh else 0,
            "fresh_segment_useful": sum(1 for i in range(seg_end) if events[i][0] == "tool"
                                        and events[i][2] == F.USEFUL_TOOL_CATEGORY) if fresh else 0,
            "unknown": unk}


def _dist(vals):
    vals = [v for v in vals if v is not None]
    return {"n": len(vals), "p50": _q(vals, 0.5), "p90": _q(vals, 0.9), "max": max(vals) if vals else None}


def summarise(rows):
    comps = [c for r in rows for c in r["compactions"]]
    live = [c for c in comps if not c["at_start"]]
    rec_known = [c for c in live if c["recovered"] is not None]
    # fresh baseline: main sessions only (subagents start from a narrow task prompt, not a cold start)
    fresh = [r for r in rows if r["fresh"] and not r["subagent"]]
    fresh_known = [r for r in fresh if r["fresh_reached"] is not None]
    g = {k: sum(r["growth"][k] for r in rows) for k in ("delta", "pairs", "delta_timed", "seconds")}
    rec_req, rec_tok = _dist([c["recovery_requests"] for c in rec_known]), _dist([c["recovery_tokens"] for c in rec_known])
    fr_req, fr_tok = _dist([r["fresh_requests"] for r in fresh_known]), _dist([r["fresh_tokens"] for r in fresh_known])
    post_req = sum(c["requests_after"] for c in live if c["recovered"] is not None)
    post_use = sum(c["useful_after"] for c in live if c["recovered"] is not None)
    fr_seg_req = sum(r["fresh_segment_requests"] for r in fresh_known)
    fr_seg_use = sum(r["fresh_segment_useful"] for r in fresh_known)

    def evidence(c):
        vals = [v for v in c["retained"].values() if v is not None]
        return None if not vals else any(v > 0 for v in vals)
    with_ev = [c["recovery_tokens"] for c in rec_known if evidence(c) is True]
    no_ev = [c["recovery_tokens"] for c in rec_known if evidence(c) is False]
    unknown = {k: sum(r["unknown"][k] for r in rows) for k in UNKNOWN_FIELDS}
    trig = {}
    for c in live:
        trig[c["trigger"]] = trig.get(c["trigger"], 0) + 1
    tools = {}
    for r in rows:
        for k, v in r["tools"].items():
            tools[k] = tools.get(k, 0) + v
    return {
        "sessions": len(rows), "subagent_sessions": sum(1 for r in rows if r["subagent"]),
        "requests": sum(r["requests"] for r in rows), "input_tokens": sum(r["input_tokens"] for r in rows),
        "output_tokens": sum(r["output_tokens"] for r in rows), "tool_calls_by_category": tools,
        "context_growth": {
            "tokens_per_turn_mean": round(g["delta"] / g["pairs"]) if g["pairs"] else None,
            "tokens_per_minute_mean": round(g["delta_timed"] * 60 / g["seconds"]) if g["seconds"] else None,
            "turn_pairs": g["pairs"], "timed_minutes": round(g["seconds"] / 60, 1)},
        "compactions": {
            "count": len(live), "resume_starts": len(comps) - len(live), "by_trigger": trig,
            "fired_at_tokens": _dist([c["fired_at"] for c in live]), "drop_tokens": _dist([c["drop"] for c in live]),
            "post_tokens": _dist([c["post"] for c in live])},
        "recovery_after_compaction": {
            "measurable": len(rec_known), "resumed_useful_work": sum(1 for c in rec_known if c["recovered"]),
            "no_useful_action_after": sum(1 for c in rec_known if not c["recovered"]),
            "unknown": len(live) - len(rec_known),
            "requests_to_first_useful": rec_req, "tokens_to_first_useful": rec_tok},
        "fresh_start": {
            "sessions": len(fresh), "measurable": len(fresh_known),
            "reached_useful_work": sum(1 for r in fresh_known if r["fresh_reached"]),
            "unknown": len(fresh) - len(fresh_known),
            "requests_to_first_useful": fr_req, "tokens_to_first_useful": fr_tok},
        "comparison": {
            "recovery_over_fresh_requests_p50": _ratio(rec_req["p50"], fr_req["p50"]),
            "recovery_over_fresh_tokens_p50": _ratio(rec_tok["p50"], fr_tok["p50"]),
            "useful_resume_rate_after_compaction": _ratio(sum(1 for c in rec_known if c["recovered"]), len(rec_known), 3),
            "useful_reach_rate_fresh_start": _ratio(sum(1 for r in fresh_known if r["fresh_reached"]),
                                                    len(fresh_known), 3),
            "useful_actions_per_100_requests_after_compaction": _ratio(100 * post_use, post_req, 1),
            "useful_actions_per_100_requests_fresh_segment": _ratio(100 * fr_seg_use, fr_seg_req, 1)},
        "retained_task_evidence": {
            "preserved_messages": _dist([c["retained"]["retained_preserved_msgs"] for c in live]),
            "discovered_tools": _dist([c["retained"]["discovered_tools"] for c in live]),
            "retained_user_messages": _dist([c["retained"]["retained_user_msgs"] for c in comps]),
            "retained_assistant_messages": _dist([c["retained"]["retained_assistant_msgs"] for c in comps]),
            "retained_history_items": _dist([c["retained"]["retained_history_items"] for c in comps]),
            "recovery_tokens_with_evidence": _dist(with_ev), "recovery_tokens_without_evidence": _dist(no_ev)},
        "unknown": unknown}


# ---------------------------------------------------------------- adoption meter (fixed tool enums + counts only)
# How often agents reach for the efficiency tools, per UTC day and per model. Three channels:
#   direct_mcp   a top-level tool call whose name is mcp__<server>__<tool> (Claude, or Codex outside code mode)
#   nested_exec  Codex code mode: the `exec` tool's JS input calls tools.mcp__<server>__<tool>(...). A tool-name-only
#                meter sees just "exec" here and reported a false 0 (13 Dec 2026 re-measure: tf_work 20,
#                siso-control 15, codegraph 11 for Codex).
#   cli          a shell / exec input that runs the CLI at command position (siso-codegraph find, quiet-pass, ...)
# Only tool-CALL inputs are read; text, tool outputs and tool declarations are never scanned, so a session that
# merely mentions a tool name counts 0. Every emitted key is a member of ADOPTION_TOOLS / ADOPTION_CHANNELS; command
# text, arguments and raw tool names stay inside scan_adoption.

ADOPTION_TOOLS = ("codegraph.find", "codegraph.slice", "codegraph.slice_batch", "codegraph.other",
                  "siso-control.lease_check", "siso-control.other", "quiet-pass", "siso-chain",
                  "token-factory.tf_work", "token-factory.other")
ADOPTION_FAMILIES = ("codegraph", "siso-control", "quiet-pass", "siso-chain", "token-factory")
# the tools the routing line asks for; `efficiency_calls` sums these
ADOPTION_HEADLINE = ("codegraph.find", "codegraph.slice", "codegraph.slice_batch", "siso-control.lease_check",
                     "quiet-pass", "siso-chain", "token-factory.tf_work", "token-factory.other")
ADOPTION_CHANNELS = ("direct_mcp", "nested_exec", "cli")
_ADOPT_SERVERS = {"siso-codegraph": "codegraph", "siso_codegraph": "codegraph", "codegraph": "codegraph",
                  "siso-control": "siso-control", "siso_control": "siso-control",
                  "token-factory": "token-factory", "token_factory": "token-factory"}
_MCP_NAME = re.compile(r"^mcp__([A-Za-z0-9_-]+?)__([A-Za-z0-9_]+)$")
_NESTED_CALL = re.compile(r"\btools\s*\.\s*mcp__([A-Za-z0-9_]+?)__([A-Za-z0-9_]+)\s*\(")
# command position: start of input, after a shell separator / subshell, or at the start of a Codex code-mode
# `cmd:` string (tools.exec_command({cmd: `...`})); then optional VAR=value prefixes and a path to the binary.
# A quoted word elsewhere (grep "quiet-pass" f) is an argument, not a call.
_CMD_POS = (r"(?:^|[\n;&|(]|\$\(|\bcmd\s*:\s*[`'\"])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)*"
            r"(?:(?:timeout|nice|env|time)\s+(?:-\S+\s+)*(?:\d+\S*\s+)?)?(?:[\w./~-]*/)?")
_CLI = (
    (re.compile(_CMD_POS + r"(?:siso-)?codegraph(?:\s+--?[\w-]+)*\s+slice-batch\b"), "codegraph.slice_batch"),
    (re.compile(_CMD_POS + r"(?:siso-)?codegraph(?:\s+--?[\w-]+)*\s+slice\b"), "codegraph.slice"),
    (re.compile(_CMD_POS + r"(?:siso-)?codegraph(?:\s+--?[\w-]+)*\s+find\b"), "codegraph.find"),
    (re.compile(_CMD_POS + r"siso-lease(?:-plane)?(?:\s+--?[\w-]+(?:[= ](?!check\b)\S+)?)*\s+check\b"),
     "siso-control.lease_check"),
    (re.compile(_CMD_POS + r"quiet-pass(?=[\s'\"`)]|$)"), "quiet-pass"),
    (re.compile(_CMD_POS + r"siso-chain(?=[\s'\"`)]|$)"), "siso-chain"),
    (re.compile(_CMD_POS + r"tf\s+work\b"), "token-factory.tf_work"),
    (re.compile(_CMD_POS + r"tf\s+(?:ask|route|slice|fanout|status|team|verify|gpu|bench|break-even)\b"),
     "token-factory.other"),
)
_MODEL_RAW = re.compile(r"^(?:claude|gpt|o\d|codex)[a-z0-9.-]{0,40}$")
_SHELL_TOOLS = frozenset({"Bash", "exec", "exec_command", "shell", "local_shell", "container.exec"})


# Real-adoption denominators: each share is numerator / denominator, "UNMEASURED" when the denominator is 0.
DENOM_KEYS = ("test_runs", "test_runs_wrapped", "pr_looks", "pr_looks_factory", "code_searches",
              "code_searches_codegraph")
_TEST_RUN = re.compile(_CMD_POS + r"(?:(?:quiet-pass|siso-run)(?:\s+-[\w-]+(?:[= ][\w.]+)?)*\s+(?:--\s+)?)?(?:pytest|py\.test|vitest|jest|tsc|python3?(?:\.\d+)?\s+-m\s+(?:pytest|unittest)"
                       r"|node\s+--test|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:test|verify|check|ci)\b|cargo\s+test"
                       r"|go\s+test)(?=[\s;&|)'\"`]|$)")
_WRAPPED = re.compile(_CMD_POS + r"(?:quiet-pass|siso-run)(?=[\s'\"`)]|$)")
_PR_LOOK = re.compile(_CMD_POS + r"gh\s+pr\s+(?:view|checks|status)\b")
_FACTORY_PR = re.compile(_CMD_POS + r"factory\s+pr\b")
_SEARCH = re.compile(_CMD_POS + r"(?:rg|grep|egrep|fgrep|ag|ack)(?=\s)")
_PR_MCP = re.compile(r"^mcp__[A-Za-z0-9_-]+__pull_request_read$")
# FF-3: a session is PRODUCT only when its working directory sits in a known product/client checkout (strict
# allowlist); everything else (the agent platform's own repos, advisors, world graph, UI bank, scratch) is META.
# A denylist of META repos missed every new platform repo and reported a fake ~5% meta token share (FF-3 audit).
# The names are private, so they live in the overlay; without one, only a path under `_data/clients` is PRODUCT.
def _overlay(name):
    """factory/overlay/<name> under $SISO_OVERLAY (default: this repo), or {}. SISO_OVERLAY="" turns it off; bad JSON raises."""
    root = os.environ.get("SISO_OVERLAY", os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", ".."))
    for path in (os.path.join(root, "factory", "overlay", name), os.path.join(root, name)) if root.strip() else ():
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
    return {}


_PRODUCTS = _overlay("tools-session_guard.json")
PRODUCT_SEGMENTS = frozenset(_PRODUCTS.get("product_segments", ()))
PRODUCT_PREFIXES = tuple(_PRODUCTS.get("product_prefixes", ()))
GEMINI_SOURCE = "UNMEASURED"  # without a readable T3 ledger Gemini is unmeasured: never report its tokens as 0
# W9: an assistant turn whose final reply ends in `?` (after trailing whitespace/markdown) and carries no ⛔ pause.
PAUSE_MARK = "⛔"
ASK_TAIL_STRIP = " \t\r\n*_`\"')]"
_USER_LINE = re.compile(r'"type"\s*:\s*"user"')
_ROLE_LINE = re.compile(r'"role"\s*:\s*"(user|assistant)"')


def is_ask(text):
    """W9 predicate. Reads the text in memory only; nothing about it is kept or returned."""
    return isinstance(text, str) and PAUSE_MARK not in text and text.rstrip(ASK_TAIL_STRIP).endswith("?")


def _msg_text(content, kinds):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [c.get("text") for c in content if isinstance(c, dict) and c.get("type") in kinds]
        parts = [p for p in parts if isinstance(p, str)]
        return "\n".join(parts) if parts else None
    return None
_CWD = re.compile(r'"cwd"\s*:\s*"([^"]{1,1024})"')
# FF-3 meter (trim audit FF-3): one request = the four top-level counters of Claude `message.usage`. Never
# `usage.iterations[]` (it repeats the same request: equal on 5,402 of 5,402 lines) or nested sub-objects.
_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_CODEX_TOTAL = re.compile(r'"total_token_usage"\s*:\s*\{[^}]*"total_tokens"\s*:\s*(\d+)')


def _is_product_path(path):
    segs = [x for x in path.replace("\\", "/").split("/") if x]
    if any(x in PRODUCT_SEGMENTS or x.startswith(PRODUCT_PREFIXES) for x in segs):
        return True
    return any(a == "_data" and b == "clients" for a, b in zip(segs, segs[1:]))


_GITDIR_CACHE = {}


def _worktree_origin(cwd):
    """Main checkout path of a linked git worktree (its `.git` file's gitdir), or None. A T3 worktree path names
    the T3 project, not the repo, so the gitdir is the only honest product signal there. Cached; never raises."""
    if cwd in _GITDIR_CACHE:
        return _GITDIR_CACHE[cwd]
    origin = None
    try:
        with open(os.path.join(cwd, ".git"), "r", encoding="utf-8", errors="ignore") as f:
            line = f.readline(2048).strip()
        if line.startswith("gitdir:"):
            origin = line[7:].strip().split("/.git/worktrees/")[0]
    except OSError:
        pass
    _GITDIR_CACHE[cwd] = origin
    return origin


def cwd_class(cwd):
    """'META' | 'PRODUCT' | None. Only the enum leaves this module, never the path. PRODUCT needs a known
    product/client path segment (or a live worktree whose main checkout has one); anything else is META."""
    if not cwd:
        return None
    if _is_product_path(cwd):
        return "PRODUCT"
    origin = _worktree_origin(cwd)
    return "PRODUCT" if origin and _is_product_path(origin) else "META"


def classify_denominators(name, raw_input, hits):
    """[DENOM_KEYS member] for one tool call, from the same tool-call input classify_tool_call reads."""
    out = []
    tools = {t for t, _ in hits}
    if tools & {"codegraph.find", "codegraph.slice", "codegraph.slice_batch"}:
        out += ["code_searches", "code_searches_codegraph"]
    if name in ("Grep", "grep", "Glob"):
        out.append("code_searches")
    if _PR_MCP.match(name or ""):
        out.append("pr_looks")
    text = raw_input
    if isinstance(text, str) and text[:1] in "{[":
        try:
            text = json.loads(text)
        except ValueError:
            pass
    text = _input_text(text) if name in _SHELL_TOOLS else ""
    if not text:
        return out
    if _TEST_RUN.search(text):
        out.append("test_runs")
        if _WRAPPED.search(text):
            out.append("test_runs_wrapped")
    if _FACTORY_PR.search(text):
        out += ["pr_looks", "pr_looks_factory"]
    elif _PR_LOOK.search(text):
        out.append("pr_looks")
    if _SEARCH.search(text) and "code_searches" not in out:
        out.append("code_searches")
    return out


def _share(num, den):
    return {"numerator": num, "denominator": den,
            "share": round(num / den, 4) if den else "UNMEASURED"}


def seat_hook_coverage(dirs=None):
    """W4: SISO seats (Claude config dirs) with a settings.json, and with a SISO hook wired in it. Counts only."""
    seats = claude_config_dirs() if dirs is None else dirs
    with_settings = with_hook = 0
    for _label, d in seats:
        try:
            with open(os.path.join(d, "settings.json"), encoding="utf-8", errors="ignore") as f:
                text = f.read(1 << 20)
        except OSError:
            continue
        with_settings += 1
        with_hook += any(k in text for k in ("siso-diet-hook", "diet-router", "/.siso/agent-hooks/"))
    return {"seats": len(seats), "with_settings_json": _share(with_settings, len(seats)),
            "with_siso_hook": _share(with_hook, len(seats))}


def _adopt_mcp(server, tool):
    fam = _ADOPT_SERVERS.get(server.lower())
    if fam is None:
        return None
    tool = tool.lower()
    if fam == "codegraph":
        return {"codegraph_find": "codegraph.find", "codegraph_slice": "codegraph.slice",
                "codegraph_slice_batch": "codegraph.slice_batch"}.get(tool, "codegraph.other")
    if fam == "siso-control":
        return "siso-control.lease_check" if tool == "lease_check" else "siso-control.other"
    return "token-factory.tf_work" if tool == "tf_work" else "token-factory.other"


def _input_text(v):
    """The string an agent sent as a tool input (command / JS / JSON args). Never leaves this module."""
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("command", "cmd", "input", "script", "code"):
            if k in v:
                return _input_text(v[k])
        return ""
    if isinstance(v, list):
        return " ".join(x for x in v if isinstance(x, str))
    return ""


def classify_tool_call(name, raw_input):
    """[(tool_enum, channel)] for one tool call. name is the call's tool name; raw_input its input/arguments."""
    hits = []
    m = _MCP_NAME.match(name or "")
    if m:
        t = _adopt_mcp(m.group(1), m.group(2))
        if t:
            hits.append((t, "direct_mcp"))
        return hits
    text = raw_input
    if isinstance(text, str) and text[:1] in "{[":
        try:
            text = json.loads(text)
        except ValueError:
            pass
    text = _input_text(text)
    if not text or name not in _SHELL_TOOLS:
        return hits
    for nm in _NESTED_CALL.finditer(text):
        t = _adopt_mcp(nm.group(1), nm.group(2))
        if t:
            hits.append((t, "nested_exec"))
    for rx, t in _CLI:
        hits.extend((t, "cli") for _ in rx.finditer(text))
    return hits


class SessionCapExceeded(RuntimeError):
    """More session files in the window than the cap: the meter refuses to count a silent subset."""

    def __init__(self, found, cap):
        self.found, self.cap = found, cap
        super().__init__(f"{found} session files in the window exceed the cap of {cap}; counting a subset would "
                         f"understate the window. Raise SISO_FRICTION_MAX_SESSION_FILES, shorten --days, or pass "
                         f"--max-files N to take an explicit sample (its FF-3 token share is then UNMEASURED)")


def _in_window(ts, since, until):
    if since is None and until is None:
        return True
    return ts is not None and (since is None or ts >= since) and (until is None or ts <= until)


def _claude_request_usage(line):
    """(key|None, ts|None, tokens) for one Claude assistant line, or None. Counts message.usage's four top-level
    counters once; usage.iterations[] and nested objects are ignored. Only integers leave this function."""
    try:
        o = json.loads(line)
    except ValueError:
        return None
    msg = o.get("message") if isinstance(o, dict) else None
    usage = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(usage, dict):
        return None
    n = sum(v for k in _USAGE_KEYS if isinstance(v := usage.get(k), int) and not isinstance(v, bool))
    key = msg.get("id") if isinstance(msg.get("id"), str) else o.get("requestId")
    return (key if isinstance(key, str) else None), _iso_ts(o.get("timestamp")), n


def _iso_ts(v):
    """Epoch seconds of an ISO-8601 UTC log timestamp (second precision, as friction._ts), or None."""
    if not isinstance(v, str):
        return None
    try:
        return calendar.timegm(time.strptime(v[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return None


def scan_adoption(path, meta=None, since=None, until=None):
    """[(ts|None, model|None, source, hits, denominators)] per tool call in one session log; hits as
    classify_tool_call. JSON is parsed only for tool-call lines (Claude assistant tool_use, Codex response_item
    function/custom call); the parsed object is dropped before returning. Returns None if the file is unreadable.
    meta (a dict) receives "class" (cwd_class of the first cwd) and "tokens": usage events timestamped inside
    [since, until] only, each request once (None when no usage event falls in the window). Claude: message.usage per
    message id (last line of a message wins). Codex: increases of the cumulative total_token_usage, attributed to the
    event's own timestamp; token_usage_record / compacted repeats only move the baseline. meta also receives
    "usage_outside_window" and "usage_without_timestamp" (event counts; excluded, never imputed)."""
    calls, model, source = [], None, None
    meta = {} if meta is None else meta
    cwd, msg_tokens = None, {}
    codex = {"prev": 0, "tokens": 0, "in": 0, "out": 0, "no_ts": 0}
    w9 = {"turns": 0, "asks": 0, "last": None, "src": None}

    def close_turn():
        if w9["last"] is not None:
            w9["turns"] += 1
            w9["asks"] += is_ask(w9["last"])
            w9["last"] = None

    def turn_line(line):
        """W9 turn boundaries: a real user prompt closes a turn; the last assistant text in it is the reply."""
        claude_user = _USER_LINE.search(line) and '"tool_result"' not in line
        codex_msg = '"response_item"' in line and '"message"' in line and _ROLE_LINE.search(line)
        claude_text = '"assistant"' in line and '"text"' in line and not codex_msg
        if not (claude_user or codex_msg or claude_text):
            return
        try:
            o = json.loads(line)
        except ValueError:
            return
        if not isinstance(o, dict):
            return
        pl, msg = o.get("payload"), o.get("message")
        if o.get("type") == "response_item" and isinstance(pl, dict) and pl.get("type") == "message":
            w9["src"] = "codex"
            if pl.get("role") == "user":
                close_turn()
            elif pl.get("role") == "assistant":
                t = _msg_text(pl.get("content"), ("output_text", "text"))
                w9["last"] = t if t is not None else w9["last"]
        elif o.get("type") == "user" and isinstance(msg, dict) and not o.get("isMeta"):
            if _msg_text(msg.get("content"), ("text",)) is not None:
                close_turn()
        elif o.get("type") == "assistant" and isinstance(msg, dict):
            w9["src"] = w9["src"] or "claude"
            t = _msg_text(msg.get("content"), ("text",))
            w9["last"] = t if t is not None else w9["last"]
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                if cwd is None and (cm := _CWD.search(line)):
                    cwd = cm.group(1)
                turn_line(line)
                if '"usage"' in line and '"assistant"' in line:
                    if (u := _claude_request_usage(line)) is not None:
                        msg_tokens[u[0] if u[0] is not None else len(msg_tokens)] = (u[1], u[2])
                elif '"total_token_usage"' in line and (tm := _CODEX_TOTAL.search(line)):
                    total = int(tm.group(1))
                    inc = total - codex["prev"] if total >= codex["prev"] else total
                    codex["prev"] = total
                    if not F._CODEX_DUP.match(line):
                        ts = F._ts(line)
                        if _in_window(ts, since, until):
                            codex["tokens"] += inc
                            codex["in"] += 1
                        elif ts is None:
                            codex["no_ts"] += 1
                        else:
                            codex["out"] += 1
                if F._X_TURN_CTX.match(line):
                    mm = F._MODEL.search(line)
                    model = F.model_label(mm.group(1)) if mm else model
                    source = "codex"
                    continue
                codex_call = '"response_item"' in line and ('"function_call"' in line or '"custom_tool_call"' in line)
                claude_call = '"tool_use"' in line and '"assistant"' in line
                if not (codex_call or claude_call):
                    continue
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(o, dict):
                    continue
                ts = F._ts(line)
                pl = o.get("payload")
                if o.get("type") == "response_item" and isinstance(pl, dict) \
                        and pl.get("type") in ("function_call", "custom_tool_call"):
                    source = "codex"
                    name = pl.get("name") if isinstance(pl.get("name"), str) else ""
                    if pl.get("namespace") and isinstance(pl.get("namespace"), str) and not name.startswith("mcp__"):
                        name = f"mcp__{pl['namespace'].removeprefix('mcp__').strip('_')}__{name}"
                    raw = pl.get("input") if pl.get("type") == "custom_tool_call" else pl.get("arguments")
                    hits = classify_tool_call(name, raw)
                    calls.append((ts, model, "codex", hits, classify_denominators(name, raw, hits)))
                elif o.get("type") == "assistant" and isinstance(o.get("message"), dict):
                    msg = o["message"]
                    mm = msg.get("model")
                    cmodel = F.model_label(mm) if isinstance(mm, str) and _MODEL_RAW.match(mm) else None
                    source = source or "claude"
                    for c in msg.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "tool_use":
                            nm = str(c.get("name") or "")
                            hits = classify_tool_call(nm, c.get("input"))
                            calls.append((ts, cmodel or model, "claude", hits,
                                          classify_denominators(nm, c.get("input"), hits)))
                del o
    except OSError:
        return None
    close_turn()
    meta["class"] = cwd_class(cwd)
    inside = [n for ts, n in msg_tokens.values() if _in_window(ts, since, until)]
    no_ts = sum(1 for ts, _ in msg_tokens.values() if ts is None and not _in_window(ts, since, until))
    meta["usage_without_timestamp"] = no_ts + codex["no_ts"]
    meta["usage_outside_window"] = len(msg_tokens) - len(inside) - no_ts + codex["out"]
    meta["tokens"] = codex["tokens"] if codex["in"] else (sum(inside) if inside else None)
    meta["source"], meta["turns"], meta["asks"] = source or w9["src"], w9["turns"], w9["asks"]
    return calls


def t3_state_db():
    """T3's database: state.sqlite, or statev<N>.sqlite after a schema change. The newest one."""
    data = os.path.expanduser("~/.t3/userdata")
    return os.environ.get("SISO_T3_STATE_DB") or max(glob.glob(os.path.join(data, "statev[0-9].sqlite")),
                                                     default=os.path.join(data, "state.sqlite"))


def provider_family(provider):
    p = (provider or "").lower()
    for fam, keys in (("gemini", ("antigravity", "gemini")), ("codex", ("codex",)), ("claude", ("claude",))):
        if any(k in p for k in keys):
            return fam
    return "other"


# The W9 test runs inside SQLite: message text never enters Python. Mirrors is_ask (same strip set, same ⛔ rule).
_T3_LEDGER_SQL = """
WITH r AS (SELECT run_id, thread_id, provider FROM orchestration_v2_projection_runs WHERE requested_at >= :since),
last AS (SELECT r.run_id, (SELECT json_extract(m.payload_json, '$.text') FROM orchestration_v2_projection_messages m
           WHERE m.run_id = r.run_id AND m.role = 'assistant' AND m.streaming = 0
           ORDER BY m.created_at DESC, m.rowid DESC LIMIT 1) AS t FROM r),
tok AS (SELECT a.run_id, SUM(COALESCE(json_extract(p.payload_json, '$.turnTokenUsage.inputTokens'), 0)
           + COALESCE(json_extract(p.payload_json, '$.turnTokenUsage.outputTokens'), 0)) AS n,
           COUNT(json_extract(p.payload_json, '$.turnTokenUsage.inputTokens')) AS k
         FROM orchestration_v2_projection_provider_turns p
         JOIN orchestration_v2_projection_run_attempts a ON a.attempt_id = p.run_attempt_id
         WHERE a.run_id IN (SELECT run_id FROM r) GROUP BY a.run_id)
SELECT r.provider, r.thread_id,
       last.t IS NOT NULL AS turn,
       last.t IS NOT NULL AND instr(last.t, :pause) = 0
         AND substr(rtrim(last.t, :strip), -1, 1) = '?' AS ask,
       tok.n, COALESCE(tok.k, 0),
       COALESCE(json_extract(th.payload_json, '$.worktreePath'), pp.workspace_root) AS cwd
FROM r JOIN last ON last.run_id = r.run_id LEFT JOIN tok ON tok.run_id = r.run_id
LEFT JOIN orchestration_v2_projection_threads th ON th.thread_id = r.thread_id
LEFT JOIN projection_projects pp ON pp.project_id = th.project_id"""


def t3_ledger(db=None, days=14.0, now=None):
    """Per provider family from the T3 state DB (read-only): runs, W9 turns/asks, tokens, sessions by FF-3 class.
    Counts only; the cwd is reduced to its class here. None when the DB is missing or unreadable."""
    import sqlite3
    db = db or t3_state_db()
    if not os.path.isfile(db):
        return None
    now = time.time() if now is None else now
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - days * 86400))
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
        try:
            rows = con.execute(_T3_LEDGER_SQL, {"since": since, "pause": PAUSE_MARK,
                                                "strip": ASK_TAIL_STRIP}).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    out = {}
    for provider, thread, turn, ask, tokens, n_usage, cwd in rows:
        f = out.setdefault(provider_family(provider), {
            "runs": 0, "turns": 0, "asks": 0, "tokens": 0, "runs_with_tokens": 0, "_threads": {}})
        f["runs"] += 1
        f["turns"] += int(bool(turn))
        f["asks"] += int(bool(ask))
        if n_usage:
            f["tokens"] += int(tokens or 0)
            f["runs_with_tokens"] += 1
        cls = f["_threads"].setdefault(thread, {"class": cwd_class(cwd) or "UNMEASURED", "tokens": 0})
        cls["tokens"] += int(tokens or 0) if n_usage else 0
    for f in out.values():
        by = {c: {"sessions": 0, "tokens": 0} for c in ("META", "PRODUCT", "UNMEASURED")}
        for t in f.pop("_threads").values():
            by[t["class"]]["sessions"] += 1
            by[t["class"]]["tokens"] += t["tokens"]
        f["sessions"] = sum(v["sessions"] for v in by.values())
        f["ff3"] = by
    return out


def _w9(turns, asks):
    return {"turns": turns, "asks": asks,
            "asks_per_100_turns": round(100 * asks / turns, 2) if turns else "UNMEASURED"}


def _day(ts):
    return time.strftime("%Y-%m-%d", time.gmtime(ts)) if ts is not None else "unknown"


def adoption(session_dirs=None, days=14.0, now=None, max_files=None, files=None, t3_db=None):
    """Per UTC day x source x model: tool calls, efficiency-tool calls by enum and channel, sessions using them.
    Raises SessionCapExceeded when the window holds more files than the default cap; an explicit max_files is a
    sample, reported in `coverage`, and its FF-3 token share is UNMEASURED."""
    now = time.time() if now is None else now
    since = now - days * 86400
    files_given = files is not None
    if files is None:
        dirs = [d for d in (session_dirs or measure_session_dirs()) if os.path.isdir(d)]
        files = F.discover_session_files(dirs, since)
    cap = max_files or F.max_session_files()
    if max_files is None and len(files) > cap:
        raise SessionCapExceeded(len(files), cap)
    over_cap = max(0, len(files) - cap)
    buckets, sess_any, sess_use = {}, {}, {}
    unknown = {"calls_without_timestamp": 0, "calls_without_model": 0, "calls_before_window": 0,
               "unreadable_files": 0, "usage_outside_window": 0, "usage_without_timestamp": 0}
    den = dict.fromkeys(DENOM_KEYS, 0)
    ff3 = {c: {"sessions": 0, "tokens": 0, "sessions_with_tokens": 0} for c in ("META", "PRODUCT", "UNMEASURED")}
    w9 = {s: [0, 0] for s in ("claude", "codex")}
    for idx, (_, path) in enumerate(files[:cap]):
        meta = {}
        calls = scan_adoption(path, meta, since=since, until=now)
        if calls is None:
            unknown["unreadable_files"] += 1
            continue
        unknown["usage_outside_window"] += meta.get("usage_outside_window", 0)
        unknown["usage_without_timestamp"] += meta.get("usage_without_timestamp", 0)
        cls = ff3[meta.get("class") or "UNMEASURED"]
        cls["sessions"] += 1
        if meta.get("source") in w9:
            w9[meta["source"]][0] += meta.get("turns", 0)
            w9[meta["source"]][1] += meta.get("asks", 0)
        if meta.get("tokens") is not None:
            cls["tokens"] += meta["tokens"]
            cls["sessions_with_tokens"] += 1
        for ts, model, source, hits, dkeys in calls:
            if ts is not None and ts < since:
                unknown["calls_before_window"] += 1
                continue
            if ts is None:
                unknown["calls_without_timestamp"] += 1
            if model is None:
                unknown["calls_without_model"] += 1
            key = (_day(ts), source, model or "unknown")
            b = buckets.setdefault(key, {"tool_calls": 0, "by_tool": dict.fromkeys(ADOPTION_TOOLS, 0),
                                         "by_channel": dict.fromkeys(ADOPTION_CHANNELS, 0)})
            b["tool_calls"] += 1
            for k in dkeys:
                den[k] += 1
            sess_any.setdefault(key, set()).add(idx)
            for t, ch in hits:
                b["by_tool"][t] += 1
                b["by_channel"][ch] += 1
                if t in ADOPTION_HEADLINE:
                    sess_use.setdefault(key, set()).add(idx)

    def fams(by_tool):
        return {f: sum(v for t, v in by_tool.items() if t == f or t.startswith(f + ".")) for f in ADOPTION_FAMILIES}

    rows = []
    for (day, source, model), b in sorted(buckets.items(), key=lambda kv: (kv[0][0], kv[0][1], kv[0][2])):
        eff = sum(b["by_tool"][t] for t in ADOPTION_HEADLINE)
        rows.append({"day": day, "source": source, "model": model, "sessions": len(sess_any.get((day, source, model), ())),
                     "sessions_using": len(sess_use.get((day, source, model), ())), "tool_calls": b["tool_calls"],
                     "efficiency_calls": eff, "efficiency_per_100_calls": _ratio(100 * eff, b["tool_calls"], 2),
                     "by_family": fams(b["by_tool"]), "by_tool": b["by_tool"], "by_channel": b["by_channel"]})
    tot_tool = dict.fromkeys(ADOPTION_TOOLS, 0)
    tot_ch = dict.fromkeys(ADOPTION_CHANNELS, 0)
    for b in buckets.values():
        for k, v in b["by_tool"].items():
            tot_tool[k] += v
        for k, v in b["by_channel"].items():
            tot_ch[k] += v
    calls = sum(b["tool_calls"] for b in buckets.values())
    eff = sum(tot_tool[t] for t in ADOPTION_HEADLINE)
    # Gemini/Antigravity: no local transcript on SISO hosts, so the T3 ledger is its source. Only the gemini family is
    # folded into FF-3 and the W9 headline; claude/codex there are a cross-check (their JSONL is already counted).
    ledger = t3_ledger(t3_db, days, now) if (t3_db or (session_dirs is None and not files_given)) else None
    gem = (ledger or {}).get("gemini")
    gemini_source = "MEASURED" if gem is not None else GEMINI_SOURCE
    if gem:
        for c, v in gem["ff3"].items():
            ff3[c]["sessions"] += v["sessions"]
            if gem["runs_with_tokens"]:
                ff3[c]["tokens"] += v["tokens"]
                ff3[c]["sessions_with_tokens"] += v["sessions"]
    w9_by = {s: _w9(*v) for s, v in w9.items()}
    w9_by["gemini"] = _w9(gem["turns"], gem["asks"]) if gem else _w9(0, 0)
    w9_all = _w9(sum(v["turns"] for v in w9_by.values()), sum(v["asks"] for v in w9_by.values()))
    token_share = _share(ff3["META"]["tokens"], ff3["META"]["tokens"] + ff3["PRODUCT"]["tokens"])
    if over_cap:
        token_share = {**token_share, "share": "UNMEASURED", "reason": f"sample: {over_cap} files over --max-files"}
    return {
        "schema": "siso.adoption/1",
        "definitions": {
            "channels": "direct_mcp = top-level mcp__<server>__<tool> call; nested_exec = Codex code-mode "
                        "tools.mcp__<server>__<tool>(...) inside an exec input; cli = the CLI at command position "
                        "in a shell/exec input",
            "efficiency_calls": "sum of " + ", ".join(ADOPTION_HEADLINE),
            "efficiency_per_100_calls": "efficiency calls per 100 top-level tool calls; one exec can carry several "
                                        "nested calls, so this can exceed 100",
            "counted_from": "tool-call inputs only; message text, tool outputs and tool declarations are never "
                            "scanned, so a mention is not a call",
            "day": "UTC day of the call's log timestamp"},
        "privacy": {"fixed_tool_enums_only": True, "command_text_printed": False, "raw_tool_names_printed": False},
        "coverage": {"files_found": len(files), "files_scanned": min(len(files), cap), "over_cap": over_cap},
        "totals": {"tool_calls": calls, "efficiency_calls": eff,
                   "efficiency_per_100_calls": _ratio(100 * eff, calls, 2), "by_family": fams(tot_tool),
                   "by_tool": tot_tool, "by_channel": tot_ch},
        "by_day_model": rows,
        "denominators": {
            "W1_wrapped_test_share": _share(den["test_runs_wrapped"], den["test_runs"]),
            "W2_factory_pr_share": _share(den["pr_looks_factory"], den["pr_looks"]),
            "W3_codegraph_search_share": _share(den["code_searches_codegraph"], den["code_searches"]),
            "W4_seat_hook_coverage": seat_hook_coverage(),
            "FF3_meta_vs_product": {
                "sessions": {c: v["sessions"] for c, v in ff3.items()},
                "meta_session_share": _share(ff3["META"]["sessions"], ff3["META"]["sessions"] + ff3["PRODUCT"]["sessions"]),
                "tokens": {c: v["tokens"] if v["sessions_with_tokens"] else "UNMEASURED" for c, v in ff3.items()},
                "meta_token_share": token_share,
                "sources": {"claude": "MEASURED", "codex": "MEASURED", "gemini": gemini_source},
                "gemini_source": gemini_source},
            "W9_asks_per_100_turns": {
                "all": w9_all, "by_source": w9_by,
                "t3_ledger": {k: {**_w9(v["turns"], v["asks"]), "runs": v["runs"], "sessions": v["sessions"],
                                  "tokens": v["tokens"] if v["runs_with_tokens"] else "UNMEASURED"}
                              for k, v in sorted((ledger or {}).items())} if ledger is not None else "UNMEASURED"},
            "definitions": "W1 test/build runs at command position wrapped by quiet-pass or siso-run (calls the "
                           "siso-diet hook rewrites are logged unwrapped, so W1 is a floor); W2 PR status reads via "
                           "`factory pr` / all (gh pr view|checks|status, factory pr, pull_request_read); W3 codegraph "
                           "find/slice / all code searches (those + Grep/Glob + rg/grep); W4 Claude seats with "
                           "settings.json / with a SISO hook; FF-3 PRODUCT = session cwd in a known product/client "
                           "checkout (allowlist), META = everything else; tokens = each request once (Claude "
                           "message.usage, never usage.iterations[]; Codex increases of the cumulative total) from "
                           "usage events timestamped inside the window, not whole files; Gemini/"
                           "Antigravity sessions and tokens (input+output) come from the T3 state ledger, read-only "
                           "(gemini_source UNMEASURED, never 0, when it is unreadable); W9 asks per 100 assistant "
                           "turns = final replies ending in `?` without a pause mark, claude/codex from session "
                           "JSONL, gemini from the T3 ledger. share is UNMEASURED when its denominator is 0"},
        "unknown": unknown}


def render_adoption(rep):
    t = rep["totals"]
    lines = [f"adoption: {t['efficiency_calls']} efficiency calls / {t['tool_calls']} tool calls "
             f"({t['efficiency_per_100_calls']} per 100); channels "
             + ", ".join(f"{k}={v}" for k, v in t["by_channel"].items())]
    for r in rep["by_day_model"]:
        used = ", ".join(f"{k}={v}" for k, v in r["by_tool"].items() if v) or "none"
        lines.append(f"  {r['day']} {r['source']} {r['model']}: {r['efficiency_calls']}/{r['tool_calls']} calls, "
                     f"{r['sessions_using']}/{r['sessions']} sessions; {used}")
    dn = rep.get("denominators") or {}
    for k in ("W1_wrapped_test_share", "W2_factory_pr_share", "W3_codegraph_search_share"):
        if k in dn:
            lines.append(f"  {k}: {dn[k]['numerator']}/{dn[k]['denominator']} = {dn[k]['share']}")
    if dn:
        w4, ff = dn["W4_seat_hook_coverage"], dn["FF3_meta_vs_product"]
        lines.append(f"  W4_seat_hook_coverage: settings.json {w4['with_settings_json']['numerator']}/{w4['seats']}, "
                     f"SISO hook {w4['with_siso_hook']['numerator']}/{w4['seats']}")
        lines.append(f"  FF3: META sessions {ff['meta_session_share']['share']}, meta_token_share "
                     f"{ff['meta_token_share']['share']}; tokens " + ", ".join(f"{c}={v}" for c, v in ff["tokens"].items())
                     + f"; gemini {ff.get('gemini_source', 'UNMEASURED')}")
        w9 = dn.get("W9_asks_per_100_turns")
        if w9:
            lines.append("  W9_asks_per_100_turns: " + ", ".join(
                f"{k} {v['asks']}/{v['turns']} = {v['asks_per_100_turns']}"
                for k, v in [("all", w9["all"]), *w9["by_source"].items()]))
            if isinstance(w9.get("t3_ledger"), dict):
                lines.append("  W9 t3_ledger (cross-check): " + ", ".join(
                    f"{k} {v['asks']}/{v['turns']} = {v['asks_per_100_turns']} ({v['sessions']} sessions, "
                    f"{v['tokens']} tokens)" for k, v in w9["t3_ledger"].items()))
    unk = ", ".join(f"{k}={v}" for k, v in rep["unknown"].items() if v)
    if unk:
        lines.append("  unknown (never imputed): " + unk)
    return "\n".join(lines)


def measure(session_dirs=None, days=14.0, now=None, machine=None, max_files=None, with_adoption=True):
    now = time.time() if now is None else now
    dirs = [d for d in (session_dirs or measure_session_dirs()) if os.path.isdir(d)]
    files = F.discover_session_files(dirs, now - days * 86400)
    cap = max_files or F.max_session_files()
    if max_files is None and len(files) > cap:
        raise SessionCapExceeded(len(files), cap)
    skipped = {"over_cap": max(0, len(files) - cap), "unreadable": 0, "no_requests": 0}
    rows = []
    for _, path in files[:cap]:
        source, events = F.scan_session_timeline(path)
        if events is None:
            skipped["unreadable"] += 1
            continue
        if not any(e[0] == "req" for e in events):
            skipped["no_requests"] += 1
            continue
        rows.append(analyse_session(source, events, subagent=f"{os.sep}subagents{os.sep}" in path))
        del events
    label = machine_label(machine)
    # a second read of every file: callers that only need the totals (the daily delivery retrospective) skip it
    adopt = adoption(days=days, now=now, max_files=max_files, files=files,
                     t3_db=t3_state_db() if session_dirs is None else None) if with_adoption else None
    groups = {}
    for r in rows:
        groups.setdefault((r["source"], r["model"] or "unknown"), []).append(r)
    return {
        "schema": "siso.session-measure/1", "machine": label, "window_days": days,
        "privacy": {"numbers_and_enums_only": True, "message_text_read": False, "paths_printed": False,
                    "tool_names_printed": False, "imputed_values": False},
        "definitions": {
            "useful_action": f"first tool call in category {F.USEFUL_TOOL_CATEGORY!r}: "
                             + ", ".join(sorted(F.TOOL_CATEGORIES[F.USEFUL_TOOL_CATEGORY])),
            "request": "one model call (Claude de-duplicated by requestId; Codex token_count only)",
            "context": "input + cache-write + cache-read tokens of a request (Codex: input_tokens)",
            "growth": "context delta between consecutive requests with no compaction between them; per-minute "
                      f"uses pairs <= {IDLE_GAP_S // 60} min apart",
            "recovery": "requests and input+output tokens from a compaction to its first useful action",
            "fresh_start": "main session (not subagent) whose first request precedes any compaction",
            "resume_start": "Codex compacted record before a file's first request (resumed session)",
            "codex_exec_only": "Codex code mode sends edits through `exec`; such sessions have no tool-name "
                               "signal for useful work, so their recovery / fresh cost is unknown (null)",
            "hypothesis": "the claimed 1.74x gain is unverified; these ratios are measurements, not that claim"},
        "coverage": {"dirs_scanned": len(dirs), "sessions_found": len(files), "sessions_scanned": min(len(files), cap),
                     "sessions_measured": len(rows), "skipped": skipped},
        "totals": summarise(rows),
        "groups": [dict(machine=label, source=src, model=model, **summarise(rs))
                   for (src, model), rs in sorted(groups.items(), key=lambda kv: -len(kv[1]))],
        "adoption": adopt}


def render_measure(rep):
    t, cov = rep["totals"], rep["coverage"]

    def d(x):
        return "null" if x["p50"] is None else f"p50 {x['p50']:,} / p90 {x['p90']:,} (n={x['n']})"
    lines = [f"siso-session-guard measure [{rep['machine']}] last {rep['window_days']:g}d (numbers only)",
             f"coverage: found {cov['sessions_found']}, scanned {cov['sessions_scanned']}, measured "
             f"{cov['sessions_measured']}, skipped {cov['skipped']}", ""]
    for name, s in [("TOTAL", t)] + [(f"{g['source']} {g['model']}", g) for g in rep.get("groups", [])]:
        cg, cp, rc, fs, cm = (s["context_growth"], s["compactions"], s["recovery_after_compaction"],
                              s["fresh_start"], s["comparison"])
        lines += [f"{name}: {s['sessions']} sessions, {s['requests']:,} requests, {s['input_tokens']:,} input tokens",
                  f"  growth: {cg['tokens_per_turn_mean']} tok/turn, {cg['tokens_per_minute_mean']} tok/min",
                  f"  compactions: {cp['count']} (+{cp['resume_starts']} resume starts) fired at {d(cp['fired_at_tokens'])}"
                  f", drop {d(cp['drop_tokens'])}",
                  f"  recovery: {rc['resumed_useful_work']}/{rc['measurable']} resumed useful work "
                  f"({rc['unknown']} unknown); requests {d(rc['requests_to_first_useful'])}; "
                  f"tokens {d(rc['tokens_to_first_useful'])}",
                  f"  fresh start: {fs['reached_useful_work']}/{fs['measurable']} reached useful work "
                  f"({fs['unknown']} unknown); requests {d(fs['requests_to_first_useful'])}; "
                  f"tokens {d(fs['tokens_to_first_useful'])}",
                  f"  recovery/fresh p50: requests {cm['recovery_over_fresh_requests_p50']}, tokens "
                  f"{cm['recovery_over_fresh_tokens_p50']}; useful per 100 req after compaction "
                  f"{cm['useful_actions_per_100_requests_after_compaction']} vs fresh "
                  f"{cm['useful_actions_per_100_requests_fresh_segment']}", ""]
    lines.append("unknown (never imputed): " + ", ".join(f"{k}={v}" for k, v in t["unknown"].items() if v))
    if rep.get("adoption"):
        lines += ["", render_adoption(rep["adoption"])]
    return "\n".join(lines)


# ---------------------------------------------------------------- render + CLI

def render_audit(rep):
    lines = [f"siso-session-guard audit: {rep['status']}  (allowlisted keys + numbers only)", "", "Configs:"]
    for r in rep["configs"]:
        if not r["readable"]:
            lines.append(f"  {r['config']:22} unreadable")
            continue
        kv = ", ".join(f"{k}={v}" for k, v in r["keys"].items())
        lines.append(f"  {r['config']:22} {kv}")
        for f in r["flags"]:
            lines.append(f"      FLAG {f['flag']}: {f['fix']}")
    if not rep["configs"]:
        lines.append("  none found")
    m = rep["marathons"]
    lines += ["", f"Long sessions (last {m['window_hours']}h, >{ACTIVE_TURNS} turns or >{ACTIVE_AVG_CTX // 1000}K avg ctx): "
              f"{m['active_marathon_count']} of {m['files_scanned']} files"]
    for s in m["sessions"]:
        lines.append(f"  {s['session']} [{s['kind']}] {s['turns']} turns @ {s['avg_ctx_tokens']:,} avg ctx")
        lines.append(f"      band: {s['advisory_band']} (advisory)")
    return "\n".join(lines)


def render_check(r):
    s = f"{r['band']} (advisory): turns={r['turns']} ctx={r['ctx_tokens']}"
    if r["over"]:
        s += " (" + "; ".join(f"{o['metric']} {o['value']} >= {o['line']}" for o in r["over"]) + ")"
    return s + "\n" + r["note"]


def render_decide(r):
    inp, m = r["inputs"], r["math"]
    win = "none" if m["defer_window"] is None else str(m["defer_window"])
    head = (f"{r['action']} [{r['band']}] ({r['reason']}): "
            f"ctx={inp['ctx']} turns={inp['turns']} seam={inp['seam']} "
            f"remaining={inp['remaining']} defer_window={win}")
    if r["command"]:
        when = "at next task seam (do not /compact)" if r["action"] == "defer_to_seam" else "now"
        return f"{head}\ncommand ({when}): {r['command']}"
    return head


def main(argv=None):
    p = argparse.ArgumentParser(prog="siso-session-guard", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("audit", help="read-only context-cap + active-marathon audit")
    a.add_argument("--json", action="store_true")
    a.add_argument("--sessions-dir", action="append", help="Codex/Claude session dir (repeatable)")
    c = sub.add_parser("check", help="advisory band ok / high / very-high; exit 0 on valid input, 2 on bad input")
    c.add_argument("--turns", type=int, required=True)
    c.add_argument("--ctx", type=int, required=True, help="current context size in tokens")
    c.add_argument("--session", help="accepted for compatibility; not used or printed")
    c.add_argument("--json", action="store_true")
    d = sub.add_parser("decide", help="seam-aware relay decision (0=continue, 1=defer_to_seam, 2=relay_now)")
    d.add_argument("--ctx", type=int, required=True, help="current context size in tokens")
    d.add_argument("--turns", type=int, required=True, help="current request/turn count")
    d.add_argument("--seam", action="store_true", help="currently at a task seam")
    d.add_argument("--remaining", type=int, default=None, help="estimated requests until the next task seam")
    d.add_argument("--idle-s", type=float, default=None, help="idle seconds since previous turn")
    d.add_argument("--same-artifact", action="store_true", help="next task at seam touches the same artifact")
    d.add_argument("--start-ctx", type=int, default=None, help=f"fresh base prefix c0 (default {DEFAULT_BASE_CTX})")
    d.add_argument("--resume-reqs", type=int, default=DEFAULT_RESUME_REQS,
                   help=f"extra mid-task resume requests r (default {DEFAULT_RESUME_REQS})")
    d.add_argument("--json", action="store_true")
    m = sub.add_parser("measure", help="context growth, compactions, recovery vs fresh start (numbers only)")
    m.add_argument("--days", type=float, default=14.0)
    m.add_argument("--sessions-dir", action="append", help="Codex/Claude session dir (repeatable)")
    m.add_argument("--machine", help="machine label (default: SISO_MACHINE or the sanitised hostname)")
    m.add_argument("--max-files", type=int, help="explicit sample: newest N files only (FF-3 token share then UNMEASURED); without it, "
                        "more files than SISO_FRICTION_MAX_SESSION_FILES / 2000 exits 3")
    m.add_argument("--totals-only", action="store_true", help="drop the per-model groups")
    m.add_argument("--json", action="store_true")
    ad = sub.add_parser("adoption", help="efficiency-tool adoption per UTC day x model, nested-call aware (counts only)")
    ad.add_argument("--days", type=float, default=1.0)
    ad.add_argument("--sessions-dir", action="append", help="Codex/Claude session dir (repeatable)")
    ad.add_argument("--max-files", type=int, help="explicit sample: newest N files only (FF-3 token share then UNMEASURED); without it, "
                        "more files than SISO_FRICTION_MAX_SESSION_FILES / 2000 exits 3")
    ad.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        return _run(p, args)
    except SessionCapExceeded as e:
        print(f"siso-session-guard {args.cmd}: {e}", file=sys.stderr)
        return 3


def _run(p, args):
    if args.cmd == "adoption":
        if args.days <= 0 or (args.max_files is not None and args.max_files < 1):
            p.error("--days and --max-files must be positive")
        rep = adoption(args.sessions_dir, days=args.days, max_files=args.max_files)
        rep["machine"] = machine_label()
        rep["window_days"] = args.days
        print(json.dumps(rep, indent=2) if args.json else render_adoption(rep))
        return 0
    if args.cmd == "measure":
        if args.days <= 0 or (args.max_files is not None and args.max_files < 1):
            p.error("--days and --max-files must be positive")
        rep = measure(args.sessions_dir, days=args.days, machine=args.machine, max_files=args.max_files)
        if args.totals_only:
            rep.pop("groups", None)
        print(json.dumps(rep, indent=2) if args.json else render_measure(rep))
        return 0
    if args.cmd == "audit":
        rep = audit(args.sessions_dir)
        print(json.dumps(rep, indent=2) if args.json else render_audit(rep))
        return 0
    if args.cmd == "decide":
        try:
            r = decide(args.ctx, args.turns, args.seam, args.remaining, args.idle_s,
                       args.same_artifact, args.start_ctx, args.resume_reqs)
        except ValueError as e:
            p.error(str(e))
        print(json.dumps(r, indent=2) if args.json else render_decide(r))
        return r["exit_code"]
    if args.turns < 0 or args.ctx < 0:
        p.error("--turns and --ctx must be >= 0")  # exit 2: bad input is the only non-zero exit
    r = check(args.turns, args.ctx)
    print(json.dumps(r, indent=2) if args.json else render_check(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
