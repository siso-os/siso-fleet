"""Local T3 projections + existing Beads file. Read only metadata, never infer acceptance from activity.

Once a day the same sampler also runs the session measure (siso-session-guard measure, numbers only) after its
own sample is written, so compaction recovery vs fresh start rides on this meter instead of a second sampler."""
from __future__ import annotations

from collections import Counter, defaultdict
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import io
import os
from pathlib import Path
import re
import sqlite3
from statistics import median
import tempfile
import time

from .friction import USEFUL_TOOL_CATEGORY, find_t3_db
from . import receiver_recovery as RR
from .overlay import load_overlay_json

PREFIX = "orchestration_v2_projection_"
SCHEMA = "siso-delivery/1"
ACTIONS = {"command_execution", "file_change", "dynamic_tool", "subagent", "web_search", "file_search"}
LIMIT = 24 * 60 * 60
MAX_GAP = 30 * 60
RETRO = "siso-retrospective/1"
RETRO_KEEP = 14         # daily summaries
RETRO_RETRY = 60 * 60   # after a failed or interrupted measure; never on every sample
MIN_N = 10              # fewer cases: print the ratio, never raise it as an exception
# Private names come from the overlay; without one, made-up names keep every rule below in force.
EXCLUDED_SEATS = RR.EXCLUDED_SEATS or ("excluded",)   # seats whose runs we never read
CLIENT = load_overlay_json("factory/overlay/tools-control_plane.json", {}).get("client_house") or {
    "name": "client", "roots": ["CLIENT_Workspace"], "ideas": "CLIENT_Workspace/ideas-ledger.jsonl"}
CLIENT_IDEAS = CLIENT["ideas"]
INTENT_KEY = re.compile(r"[0-9a-f]{20}")


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def seconds(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def key(*names):
    return hashlib.sha256(json.dumps(names, separators=(",", ":")).encode()).hexdigest()[:20]


def not_excluded(column):
    """SQL for the end of a WHERE. LIKE's own wildcards cannot get in: a seat name has none."""
    if not all(re.fullmatch(r"[a-z0-9-]+", tag) for tag in EXCLUDED_SEATS):
        raise ValueError("an excluded seat's name is lower-case letters, digits and dashes")
    return "".join(f" AND lower({column}) NOT LIKE '%{tag}%'" for tag in EXCLUDED_SEATS)


def roots(home, house):
    if house == CLIENT["name"]:
        return [home / name for name in CLIENT["roots"]]
    if house != "siso":
        raise ValueError("unsupported house")
    return [home / name for name in ("SISO_Workspace", "Projects/siso-os", "Projects/siso-omarchy",
                                     "Projects/siso-ecosystem", "Projects/siso-agent-stack",
                                     "Projects/siso-world-graph", "Projects/siso-token-factory",
                                     "SISO_Workspace/_data/worktrees/siso-os/main",
                                     "SISO_Workspace/_data/worktrees/siso-omarchy/main")]


def ledger(path, committed=None):
    """Count shape only. An issue may reference several inputs, and one input several issues."""
    counts, intents, ids = Counter(), set(), set()
    if committed is None and (not path or not path.is_file()):
        return {"available": False}, None  # no ledger: links are unknown, not zero
    source = (path.open(encoding="utf-8") if committed is None else
              io.StringIO("\n".join(json.dumps(row) for row in committed.values())))
    with source as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
                raise ValueError("invalid ledger row")
            counts["duplicate_ids"] += row["id"] in ids
            ids.add(row["id"])
            counts["rows"] += 1
            refs = row.get("intentKeys", [])
            if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
                raise ValueError("invalid intentKeys")
            intents.update(refs)
            counts["rows_linked"] += bool(refs)
            if row.get("status") in ("open", "in_progress"):
                counts["open"] += 1
                owned = bool(str(row.get("owner") or "").strip())
                acceptance = bool(row.get("acceptance"))
                check = bool(row.get("verifierCmd") or row.get("check"))
                counts["without_owner"] += not owned
                counts["with_acceptance"] += acceptance
                counts["with_check"] += check
                counts["owned_with_acceptance"] += owned and acceptance
                counts["owned_with_check"] += owned and check
            elif row.get("status") == "closed":
                counts["closed"] += 1
                counts["no_receipt_or_revision"] += not (row.get("closedIn") or row.get("receipt"))
            else:
                counts["other"] += 1
    return {"available": True, **counts}, intents


def ideas(path):
    """One client house only: the private portfolio ledger, one row per status update. Read ids, intentKeys and whether the
    latest row names an owner. Never text, titles or status: a link is not completion. An idea keeps every key
    any of its rows ever carried, and an input cited by many ideas is still one linked input."""
    if not path.is_file():
        return {"available": False}, None  # no ledger: links are unknown, not zero
    cited, owned, counts = defaultdict(set), {}, Counter()
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"].strip():
                raise ValueError("invalid ledger row")
            refs = row.get("intentKeys", [])
            if not isinstance(refs, list) or not all(isinstance(ref, str) for ref in refs):
                raise ValueError("invalid intentKeys")
            counts["rows"] += 1
            counts["rows_linked"] += bool(refs)
            cited[row["id"]].update(refs)
            owned[row["id"]] = bool(str(row.get("owner") or "").strip())
    keys = set().union(*cited.values())
    good = {ref for ref in keys if INTENT_KEY.fullmatch(ref)}
    linked = [idea for idea, refs in cited.items() if refs & good]
    return {"available": True, "source": CLIENT["name"] + "-ideas", **counts, "ideas": len(cited), "ideas_linked": len(linked),
            "ideas_linked_owned": sum(owned[idea] for idea in linked), "keys": len(good),
            "keys_malformed": len(keys - good)}, good


def measurements(rows, now, previous):
    """Compare distinct observations of the same context. Wall time includes idle time."""
    totals = defaultdict(Counter)
    points, rates = {}, defaultdict(list)
    for thread, driver, model, updated, used, maximum, last_compact in rows:
        driver = driver if driver in ("codex", "claudeAgent", "antigravity") else "other"
        n = totals[driver]
        n["contexts"] += 1
        if type(used) is not int or used <= 0 or type(maximum) is not int or maximum <= 0 or used > maximum:
            n["unknown"] += 1
            continue
        n["observed"] += 1
        token = key(thread, driver, model)
        stamp = seconds(updated)
        if stamp > now + 5 or now - stamp > MAX_GAP:
            n["stale"] += 1
            continue
        n["recent"] += 1
        n["peak_used"] = max(n["peak_used"], used)
        n["peak_fill_pct"] = max(n["peak_fill_pct"], round(100 * used / maximum, 1))
        points[token] = [stamp, used, maximum, last_compact]
        old = previous.get(token)
        if old is None:
            continue
        delta = stamp - old[0]
        if not 0 < delta <= MAX_GAP:
            n["no_pair"] += 1
        elif maximum != old[2] or last_compact != old[3] or used < old[1]:
            n["discontinuities"] += 1
        elif delta < 60:
            points[token] = old  # wait for a long enough interval
        else:
            rates[driver].append(round((used - old[1]) * 60 / delta))
    for driver, n in totals.items():
        n["pairs"] = len(rates[driver])
        n["median_delta_per_wall_min"] = median(rates[driver]) if rates[driver] else None
    return {driver: dict(counts) for driver, counts in totals.items()}, points


def observe(db, allowed, now, previous, intents, lookup=None, keys=False, ledger_path=None, owner="owner-runtime"):
    """Count starts and steering independently. Exclude deleted projects, other roots and excluded seats."""
    def query(sql, *params):
        return db.execute(sql.replace("v2_", PREFIX), params)

    cutoff, until = iso(now - LIMIT), iso(now)
    projects = [row[0] for row in query("""SELECT project_id FROM projection_projects
        WHERE deleted_at IS NULL AND archived_at IS NULL AND workspace_root IN (SELECT value FROM json_each(?))""",
                                       json.dumps([str(p) for p in allowed]))]
    if not projects:
        raise ValueError("no matching project roots")
    threads = [row[0] for row in query("""SELECT thread_id FROM v2_threads
        WHERE project_id IN (SELECT value FROM json_each(?)) AND deleted_at IS NULL
        AND updated_at>=?""", json.dumps(projects), cutoff)]
    # A thread can switch providers. Filter the run or provider context that produced each
    # observation. Only orphaned messages lack a run and use the current thread identity.
    scope = json.dumps(threads)
    thread_cols = {row[1] for row in db.execute(f"PRAGMA table_info({PREFIX}threads)")}
    agent_thread_expr = (
        "(json_extract(t.payload_json,'$.createdBy')='agent' OR json_extract(t.payload_json,'$.delegatedFrom') IS NOT NULL)"
        if "payload_json" in thread_cols else "0"
    )
    contexts = query(f"""SELECT p.provider_thread_id, p.driver, s.model, p.updated_at,
        json_extract(p.payload_json,'$.contextUsage.usedTokens'),
        json_extract(p.payload_json,'$.contextUsage.maxTokens'),
        (SELECT max(i.updated_at) FROM v2_turn_items i WHERE i.thread_id=p.thread_id AND i.type='compaction'
         AND i.status='completed' AND i.provider_thread_id=p.provider_thread_id AND i.updated_at>=?)
        FROM v2_provider_threads p LEFT JOIN v2_provider_sessions s USING(provider_session_id)
        WHERE p.thread_id IN (SELECT value FROM json_each(?)) AND p.updated_at>=?
        {not_excluded("p.provider_instance_id")}""",
                     cutoff, scope, cutoff)
    metrics, points = measurements(contexts, now, previous)
    compactions = defaultdict(list)
    for driver, size in query(f"""SELECT json_extract(i.payload_json,'$.driver'),
        json_extract(i.payload_json,'$.beforeTokenCount') FROM v2_turn_items i
        JOIN v2_provider_threads p ON p.provider_thread_id=i.provider_thread_id
        WHERE i.thread_id IN (SELECT value FROM json_each(?)) AND i.type='compaction'
        AND i.status='completed' AND i.updated_at>=? AND i.updated_at<=?
        {not_excluded("p.provider_instance_id")}""",
                              scope, cutoff, until):
        compactions[driver if driver in ("codex", "claudeAgent", "antigravity") else "other"].append(size)
    for driver, sizes in compactions.items():
        known = [x for x in sizes if type(x) is int and x > 0]
        metrics.setdefault(driver, {}).update(compactions=len(sizes), known_before=len(known),
                                               median_before=median(known) if known else None)
    counts, reviews, matches = Counter(), [], []
    receiving, references, corrections = {}, [], []
    actions_json = json.dumps(sorted(ACTIONS))
    rows = query(f"""SELECT m.thread_id, m.run_id, m.message_id, m.created_at,
        json_extract(m.payload_json,'$.createdBy')='user',
        json_extract(m.payload_json,'$.senderThreadId') IS NOT NULL,
        json_extract(m.payload_json,'$.delegatedCompletion.taskIds') IS NOT NULL,
        r.status, r.completed_at,
        json_extract(r.payload_json,'$.userMessageId')=m.message_id,
        {agent_thread_expr}
        FROM v2_messages m JOIN v2_threads t ON t.thread_id=m.thread_id
        LEFT JOIN v2_runs r ON r.run_id=m.run_id AND r.thread_id=m.thread_id
        WHERE m.thread_id IN (SELECT value FROM json_each(?)) AND m.role='user'
        AND m.created_at>=? AND m.created_at<=?
        {not_excluded("CASE WHEN r.run_id IS NULL THEN t.provider_instance_id ELSE r.provider_instance_id END")}
        ORDER BY m.created_at""", scope, cutoff, until)
    for th, run, msg, at, human, cross, delivery, status, end, initial, agent_th in rows:
        code = key("input", th, msg)
        if lookup and code == lookup:
            matches.append({"threadId": th, "runId": run, "messageId": msg})
        if delivery:
            counts["return_messages"] += 1
            receiving[th, run] = status
        elif cross:
            counts["cross_thread_messages"] += 1
        elif not human:
            counts["other_automated" if human is not None else "unknown_author"] += 1
        if not human:
            continue
        linked = None if intents is None else code in intents
        is_agent_thread = bool(agent_th)
        is_mid_run = run is not None and not bool(initial)
        # A yes or no, so any earlier tool will do. T3 has no index on (thread_id, updated_at):
        # asking for the latest one read and sorted the whole thread, over a second each time.
        prior_tool = False
        if is_mid_run or is_agent_thread or keys:
            prior_tool = query("""SELECT 1 FROM v2_turn_items WHERE thread_id=?
                AND updated_at<=? AND type IN (SELECT value FROM json_each(?))
                LIMIT 1""", th, at, actions_json).fetchone() is not None
            if not prior_tool and is_mid_run:
                # A still-running action can span a correction. Inspect only this run.
                prior_tool = query("""SELECT 1 FROM v2_turn_items WHERE thread_id=? AND run_id=?
                    AND updated_at>? AND type IN (SELECT value FROM json_each(?))
                    AND json_extract(payload_json,'$.startedAt')<=? LIMIT 1""",
                                   th, run, at, actions_json, at).fetchone() is not None
        if is_mid_run:
            input_kind = "mid_run_correction"
        elif is_agent_thread and prior_tool:
            input_kind = "followup_correction"
        else:
            input_kind = "start"
        if keys:
            references.append({"key": code, "run_key": key("run", run) if run else None,
                               "at": at, "linked": linked, "kind": input_kind,
                               "agent_thread": is_agent_thread, "after_tool": prior_tool})
        counts["human_inputs"] += 1
        if linked is not None:
            counts["linked_inputs"] += linked
        counts["starts" if initial else "other_inputs"] += 1
        if is_mid_run:
            counts["mid_run_corrections"] += 1
        if is_agent_thread:
            counts["human_inputs_in_agent_threads"] += 1
            if initial:
                counts["starts_in_agent_threads"] += 1
        is_correction = is_mid_run or (is_agent_thread and prior_tool)
        if is_correction and prior_tool:
            counts["corrections_after_tool"] += 1
        if is_agent_thread and is_correction:
            counts["corrections_in_agent_threads"] += 1
        if is_correction:
            corrections.append({"key": code, "at": at, "kind": input_kind,
                                "agent_thread": is_agent_thread, "after_tool": prior_tool, "linked": linked})
        # An item finishing later may have started before a mid-turn correction.
        action = query("""SELECT 1 FROM v2_turn_items WHERE run_id=? AND thread_id=?
            AND type IN (SELECT value FROM json_each(?)) AND updated_at>=? AND updated_at<=?
            AND coalesce(json_extract(payload_json,'$.startedAt'),updated_at)>=? LIMIT 1""",
                       run, th, actions_json, at, until, at).fetchone()
        if action:
            counts["with_action_signal"] += 1
        elif status == "completed":
            counts["completed_no_action_signal"] += 1
        else:
            counts["other_no_action_signal"] += 1
        if status not in ("failed", "interrupted", None) or seconds(end or at) > now - 900:
            continue
        successor = query("""SELECT 1 FROM v2_runs WHERE thread_id=? AND requested_at>=?
            AND requested_at<=? AND run_id IS NOT ? AND status IN ('completed','running','starting','waiting','queued','preparing')
            LIMIT 1""", th, end or at, until, run).fetchone()
        if successor:
            counts["input_later_run"] += 1
        else:
            counts["input_inspect"] += 1
            reviews.append({"key": code, "kind": "input", "age_min": int((now - seconds(at)) / 60)})
    failed_receivers, unresolved_by_thread = RR.discover_failed_receivers(
        db, threads, now, cutoff, until, grace=900, ledger_path=ledger_path, owner=owner,
    )
    receiver_reviews = []
    for rec in failed_receivers:
        if rec["resolution"] == "resolved":
            counts["return_later_run"] += 1
            if rec["ledger_state"] == "acked":
                counts["return_recovered_acked"] += 1
        elif rec["needs_review"]:
            counts["return_inspect"] += 1
            reviews.append({"key": rec["key"], "kind": "return", "age_min": rec["age_min"],
                            "owner": rec["owner"], "recovery_hash": rec["recovery_hash"]})
            receiver_reviews.append({
                "key": rec["key"],
                "recovery_hash": rec["recovery_hash"],
                "thread_key": rec["thread_key"],
                "owner": rec["owner"],
                "resolution": rec["resolution"],
                "completed_workers": rec["completed_workers"],
                "saved_results": rec["saved_results"],
                "later_run_unproven": rec["later_run_unproven"],
                "claim_id": rec["claim_id"],
                "age_min": rec["age_min"],
                "rerun_worker": False,
            })
    thread_states, _ = RR.classify_threads(db, threads, now, unresolved_by_thread=unresolved_by_thread, grace=900)
    if intents is None:
        counts["linked_inputs"] = None
    counts["receiving_runs"] = len(receiving)
    counts["receiving_failed"] = sum(s == "failed" for s in receiving.values())
    counts["receiving_interrupted"] = sum(s == "interrupted" for s in receiving.values())
    counts["receiving_unknown"] = sum(s is None for s in receiving.values())
    if lookup:
        if not matches and RR._table_exists(db, "subagents"):
            for th, sid, provider in query("""SELECT thread_id, subagent_id, provider_instance_id
                FROM v2_subagents WHERE thread_id IN (SELECT value FROM json_each(?))
                AND status='completed'""", scope):
                if not RR._is_excluded(provider) and key("worker", th, sid) == lookup:
                    matches.append({"threadId": th, "taskId": sid})
        if len(matches) != 1:
            raise ValueError("input key is missing or ambiguous")
        return matches[0], {}
    return {"threads": len(threads), "projects": len(projects), "inputs": counts, "context": metrics,
            "inspect": reviews, "corrections": corrections, "receiver_reviews": receiver_reviews,
            "thread_states": thread_states, **({"intent_keys": references} if keys else {})}, points


def collect(home, house, now, previous, lookup=None, keys=False, database=None, ledger_path=None, owner="owner-runtime"):
    allowed = roots(home, house)
    db_path = database or find_t3_db()
    if not db_path:
        raise ValueError("T3 unavailable")
    if house == CLIENT["name"]:
        beads, intents = ideas(home / CLIENT_IDEAS)
    else:
        from . import work
        local = home / "Projects/siso-os" / work.FILE
        if (local.parent.parent / ".git").exists():
            items, info = work.snapshot(local=local)
            beads, intents = ledger(local, items)
            beads.update(revision=info["revision"], ids_sha256=info["ids_sha256"],
                         uncommitted=info.get("uncommitted"))
        else:
            beads, intents = ledger(local)
            beads["scope"] = "local_only"
    if ledger_path is None:
        default_ledger = RR.default_ledger_path(home, house)
        if default_ledger.exists():
            ledger_path = default_ledger
    with contextlib.closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        deadline = time.monotonic() + 60
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
        db.execute("BEGIN")
        result, points = observe(db, allowed, now, previous, intents, lookup, keys,
                                 ledger_path=ledger_path, owner=owner)
    if not lookup:
        result.update(schema=SCHEMA, house=house, at=iso(now), window_hours=24, beads=beads)
    return result, points


def state_path(home, house):
    return home / ".local/state" / (house + "-control") / "delivery.json"


def read_state(path, house):
    if not path.exists():
        return {"schema": SCHEMA, "house": house, "history": [], "points": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if state["schema"] != SCHEMA or state["house"] != house:
        raise ValueError("unexpected local state")
    return state


def write_json(path, doc):
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", delete=False, dir=path.parent) as f:
            tmp = f.name
            json.dump(doc, f, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            Path(tmp).unlink(missing_ok=True)


def retro_path(home, house):
    return home / ".local/state" / (house + "-control") / "retrospective.json"


def session_dirs(home):
    """Session roots under this home, minus excluded seats (the same rule the T3 queries apply)."""
    found = [home / ".codex/sessions", home / ".claude/projects"]
    found += sorted(p / "projects" for p in home.glob(".config/claude-*"))
    out, seen = [], set()
    for d in found:
        real = os.path.realpath(d)
        if d.is_dir() and real not in seen and not any(w in str(d.relative_to(home)).lower() for w in EXCLUDED_SEATS):
            seen.add(real)
            out.append(str(d))
    return out


def brief(s):
    """Numbers only, from one session-measure summary (the totals or one model)."""
    rec, fresh, growth, comp = (s["recovery_after_compaction"], s["fresh_start"], s["context_growth"],
                                s["compactions"])
    return {"sessions": s["sessions"], "requests": s["requests"], "input_tokens": s["input_tokens"],
            "useful_actions": s["tool_calls_by_category"].get(USEFUL_TOOL_CATEGORY, 0),
            "growth_per_turn": growth["tokens_per_turn_mean"], "growth_per_minute": growth["tokens_per_minute_mean"],
            "compactions": comp["count"], "compaction_at_p50": comp["fired_at_tokens"]["p50"],
            # *_n: the cases behind each p50 (those that reached a useful action), not every measurable case
            "recovery_measurable": rec["measurable"], "recovery_resumed": rec["resumed_useful_work"],
            "recovery_unknown": rec["unknown"], "recovery_n": rec["tokens_to_first_useful"]["n"],
            "recovery_tokens_p50": rec["tokens_to_first_useful"]["p50"],
            "fresh_measurable": fresh["measurable"], "fresh_reached": fresh["reached_useful_work"],
            "fresh_unknown": fresh["unknown"], "fresh_n": fresh["tokens_to_first_useful"]["n"],
            "fresh_tokens_p50": fresh["tokens_to_first_useful"]["p50"],
            "recovery_over_fresh_tokens_p50": s["comparison"]["recovery_over_fresh_tokens_p50"]}


def exceptions(totals, coverage):
    codes = []
    if totals["recovery_n"] >= MIN_N and totals["fresh_n"] >= MIN_N and \
            (totals["recovery_over_fresh_tokens_p50"] or 0) > 1:
        codes.append("recovery_costlier_than_fresh")
    if totals["recovery_unknown"] > totals["recovery_measurable"]:
        codes.append("recovery_mostly_unknown")
    if totals["fresh_unknown"] > totals["fresh_measurable"]:
        codes.append("fresh_mostly_unknown")
    if coverage["over_cap"] or coverage["unreadable"]:
        codes.append("coverage_partial")
    return codes


def retrospective(rep, now, previous=None):
    cov = rep["coverage"]
    coverage = {"dirs": cov["dirs_scanned"], "found": cov["sessions_found"], "measured": cov["sessions_measured"],
                **{k: cov["skipped"][k] for k in ("over_cap", "unreadable", "no_requests")}}
    totals = brief(rep["totals"])
    codes = exceptions(totals, coverage)
    before = set(previous["exceptions"]) if previous else set()
    return {"at": iso(now), "scope": "machine", "window_hours": round(rep["window_days"] * 24), "coverage": coverage,
            "totals": totals, "models": [dict(source=g["source"], model=g["model"], **brief(g)) for g in rep["groups"]],
            "exceptions": codes, "new_exceptions": sorted(set(codes) - before),
            "cleared_exceptions": sorted(before - set(codes))}


def read_retro(path):
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"schema": RETRO, "days": []}
    if state.get("schema") != RETRO:
        raise ValueError("unexpected retrospective state")
    return state


def latest_retro(home, house):
    try:
        state = read_retro(retro_path(home, house))
    except (OSError, ValueError):
        return {"available": False, "reason": "unreadable"}
    if state["days"]:
        return state["days"][-1]
    return {"available": False, "reason": (state.get("attempt") or {}).get("reason", "not_measured_yet")}


def refresh(home, house, now, measure=None):
    """At most daily, after the delivery sample is written. A failed or killed measure never blocks a sample."""
    path = retro_path(home, house)
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        state = read_retro(path)
        last, tried = (state["days"] or [None])[-1], state.get("attempt")
        if (last and now - seconds(last["at"]) < LIMIT) or (tried and now - seconds(tried["at"]) < RETRO_RETRY):
            return None
        state["attempt"] = {"at": iso(now)}
        write_json(path, state)  # a killed measure waits RETRO_RETRY instead of retrying every sample
        try:
            dirs = session_dirs(home)
            if not dirs:  # an empty list would make the measure fall back to every seat, excluded ones included
                raise ValueError("no session directories")
            if measure is None:
                from .session_guard import measure as full

                def measure(dirs, days, now):  # the retrospective reads totals only; skip the adoption rescan
                    return full(dirs, days=days, now=now, with_adoption=False)
            summary = retrospective(measure(dirs, days=LIMIT / 86400, now=now), now, last)
        except Exception as exc:  # the delivery sample is already safe; record why, retry later
            state["attempt"] = {"at": iso(now), "reason": type(exc).__name__}
            write_json(path, state)
            return None
        state.pop("attempt")
        state["days"] = [d for d in state["days"] if now - seconds(d["at"]) < RETRO_KEEP * LIMIT][1 - RETRO_KEEP:]
        state["days"].append(summary)
        write_json(path, state)
        return summary


def record(home, house, now=None, database=None, measure=None, ledger_path=None):
    """One local writer. Keep only numeric aggregates and pseudonymous keys across samples."""
    path = state_path(home, house)
    path.parent.mkdir(exist_ok=True, parents=True, mode=0o700)
    with path.with_suffix(".lock").open("a") as lock:
        # Coalesce timer and manual invocations. Never queue another run on
        # top of an observation that already takes longer than its interval.
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("another delivery sample is in progress") from exc
        started = time.monotonic()
        state = read_state(path, house)
        now = time.time() if now is None else now
        previous = state.get("latest", {})
        if previous and seconds(previous["at"]) > now:
            raise ValueError("clock moved backwards")
        doc, points = collect(home, house, now, state["points"], database=database, ledger_path=ledger_path)
        doc["observation_ms"] = round((time.monotonic() - started) * 1000)
        if doc["observation_ms"] > 60_000:
            raise ValueError("delivery observation exceeded 60 seconds")
        seen = {r["key"] for r in previous.get("inspect", [])}
        doc["new_inspections"] = sum(r["key"] not in seen for r in doc["inspect"])
        doc["retrospective"] = latest_retro(home, house)
        state.update(latest=doc, points=points)
        sample = {k: doc[k] for k in ("at", "inputs", "context", "beads", "observation_ms")}
        history = [x for x in state["history"] if now - 7 * LIMIT <= seconds(x["at"]) <= now - 60]
        state["history"] = (history + [sample])[-1008:]
        write_json(path, state)
    refresh(home, house, now, measure)
    return doc


def linked_text(inputs, beads):
    if not beads.get("available"):
        return "links unknown (no intent ledger)"
    if not beads.get("rows_linked"):
        return "links unknown (no ledger row cites an input)"
    return f"{inputs.get('linked_inputs') or 0} linked"


def retro_text(r, now):
    if not r or "totals" not in r:
        return f"Sessions unknown ({(r or {}).get('reason', 'not_measured_yet')})."
    t = r["totals"]
    ratio = t["recovery_over_fresh_tokens_p50"]
    enough = t["recovery_n"] >= MIN_N and t["fresh_n"] >= MIN_N
    claude = [m for m in r["models"] if m["source"] == "claude"]
    edits = sum(m["useful_actions"] for m in claude)
    per_edit = f"{sum(m['input_tokens'] for m in claude) / edits / 1e6:.2f}M" if edits else "unknown"
    return (f"Sessions {r['window_hours']}h ({r['scope']}, {int((now - seconds(r['at'])) / 3600)}h old) · "
            f"{t['compactions']} compactions · recovery/fresh tokens p50 "
            f"{'unknown' if ratio is None else f'{ratio}x'} (n {t['recovery_n']}/{t['fresh_n']}"
            f"{'' if enough else ', too few to judge'}) · {t['recovery_unknown']} recoveries unknown · "
            f"Claude input tokens per edit {per_edit} · new exceptions: {', '.join(r['new_exceptions']) or 'none'}.")


def recover(home, house, now=None, database=None, ledger_path=None, owner="owner-runtime",
            claim=False, confirm=None, release=None, deliver=None, grace=0):
    """Inspect or execute one-shot durable receiver recovery against a read-only T3 snapshot."""
    now = time.time() if now is None else now
    lpath = Path(ledger_path) if ledger_path else RR.default_ledger_path(home, house)
    if confirm is not None:
        res = RR.confirm_claim(lpath, confirm)
        return {"schema": RR.RECOVERY_SCHEMA, "house": house, "at": iso(now), **res,
                "rerun_worker": False, "message_sent": False}
    if release is not None:
        res = RR.release_claim(lpath, release)
        return {"schema": RR.RECOVERY_SCHEMA, "house": house, "at": iso(now), **res,
                "rerun_worker": False, "message_sent": False}
    allowed = roots(home, house)
    db_path = database or find_t3_db()
    if not db_path:
        raise ValueError("T3 unavailable")
    cutoff, until = iso(now - LIMIT), iso(now)
    with contextlib.closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        projects = [row[0] for row in db.execute("""SELECT project_id FROM projection_projects
            WHERE deleted_at IS NULL AND archived_at IS NULL AND workspace_root IN (SELECT value FROM json_each(?))""",
                                                 (json.dumps([str(p) for p in allowed]),))]
        if not projects:
            raise ValueError("no matching project roots")
        threads = [row[0] for row in db.execute(f"""SELECT thread_id FROM {PREFIX}threads
            WHERE project_id IN (SELECT value FROM json_each(?)) AND deleted_at IS NULL
            AND updated_at>=?""", (json.dumps(projects), cutoff))]
        if claim or deliver is not None:
            out = RR.recover_once(db, threads, now, cutoff, until, lpath, deliver=deliver, owner=owner, grace=grace)
        else:
            recs, unresolved = RR.discover_failed_receivers(
                db, threads, now, cutoff, until, grace=grace, ledger_path=lpath, owner=owner,
            )
            tstates, _ = RR.classify_threads(db, threads, now, unresolved_by_thread=unresolved, grace=grace)
            reviews = [RR._review_entry(r, owner, r["resolution"]) for r in recs if r["needs_review"]]
            out = {"schema": RR.RECOVERY_SCHEMA, "candidates": recs, "reviews": reviews,
                   "thread_states": tstates, "rerun_worker": False, "message_sent": False}
    out.update(house=house, at=iso(now))
    return out


def pulse(args):
    home, house = Path.home(), args.house
    try:
        db_override = getattr(args, "database", None)
        ledger_override = getattr(args, "ledger", None)
        claim = bool(getattr(args, "claim", False))
        confirm = getattr(args, "confirm", None)
        release = getattr(args, "release", None)
        if getattr(args, "recover", False):
            doc = recover(
                home, house,
                database=db_override,
                ledger_path=ledger_override,
                owner=getattr(args, "owner", None) or "owner-runtime",
                claim=claim,
                confirm=confirm,
                release=release,
            )
            print(json.dumps(doc, sort_keys=True, allow_nan=False))
            return 0
        if claim or confirm is not None or release is not None:
            raise ValueError("claim, confirm, and release require --recover")
        if args.summary:
            latest = read_state(state_path(home, house), house).get("latest")
            if not latest:
                print("Delivery unavailable. No local sample.")
                return 1
            age = int(time.time() - seconds(latest["at"]))
            if not 0 <= age <= MAX_GAP:
                print("Delivery stale. Check the local sampler.")
                return 1
            m = latest["inputs"]
            print(f"Delivery 24h · {m.get('human_inputs', 0)} human inputs, {linked_text(m, latest['beads'])}, "
                  f"{m.get('cross_thread_messages', 0)} peer messages, {len(latest['inspect'])} to inspect. "
                  "Activity alone cannot prove completion.")
            print(retro_text(latest.get("retrospective"), time.time()))
            return 0
        if args.record:
            doc = record(home, house, database=db_override, ledger_path=ledger_override)
        else:
            doc, _ = collect(home, house, time.time(), read_state(state_path(home, house), house)["points"],
                             args.locate, args.keys, database=db_override, ledger_path=ledger_override)
        print(json.dumps(doc, sort_keys=True, allow_nan=False))
        return 0
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, AttributeError, OverflowError, IndexError) as exc:
        print(json.dumps({"error": "delivery unavailable", "reason": type(exc).__name__}))
        return 2
