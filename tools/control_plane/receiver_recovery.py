"""Durable receiver recovery and waiting-thread classification for T3 delivery projections.

Metadata only: reads SQLite projection rows without ever selecting message text, prompts, tool output,
titles, or worker result transcripts. Never writes to T3, never reruns workers, and never sends messages.

Ledger format is identical to `siso-route return --seen LEDGER`:
  <64-hex>
  claim <token> <64-hex>
  confirm <token> <64-hex>
  release <token> <64-hex>
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

PREFIX = "orchestration_v2_projection_"
RECOVERY_SCHEMA = "siso-receiver-recovery/1"
HEX64 = re.compile(r"^[0-9a-f]{64}$")
TOKEN = re.compile(r"^[A-Za-z0-9_.:-]+$")

from .overlay import load_overlay_json

# Seats whose runs we never read. A part of the seat's name, in lower case.
EXCLUDED_SEATS = tuple(load_overlay_json("factory/overlay/tools-receiver_recovery.json", {}).get("excluded_seats", ()))

RUNNABLE_CHILD_STATUSES = ("running", "queued", "starting", "preparing", "waiting", "pending")
FAILED_RECEIVER_STATUSES = ("failed", "interrupted")
ACKED_DELIVERY_STATES = ("acknowledged", "disposed")


class LedgerError(ValueError):
    """Malformed, incomplete, or mismatched durable ledger operation."""


def _seconds(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()


def _key(*names):
    return hashlib.sha256(json.dumps(names, separators=(",", ":")).encode()).hexdigest()[:20]


def recovery_hash(thread_id, run_id, message_id, task_ids):
    """Deterministic 64-hex identity for one failed receiving run and its worker task set."""
    # Delivery retries may change the run and message. The worker results have not changed.
    payload = ["receiver-recovery", thread_id, sorted(set(task_ids)) or [run_id, message_id]]
    return hashlib.sha256(json.dumps(payload, separators=(",", ":")).encode()).hexdigest()


def default_ledger_path(home, house):
    return Path(home) / ".local/state" / (house + "-control") / "receiver-recovery.ledger"


# ---------------------------------------------------------------- durable ledger

def _parse_ledger(lines):
    seen, pending = set(), {}
    for line in lines:
        if not line.endswith("\n"):
            raise LedgerError("incomplete ledger entry")
        parts = line.split()
        if len(parts) == 1 and HEX64.fullmatch(parts[0]):
            seen.add(parts[0])
        elif len(parts) == 3 and parts[0] == "claim" and TOKEN.fullmatch(parts[1]) and HEX64.fullmatch(parts[2]):
            pending[parts[2]] = parts[1]
        elif (len(parts) == 3 and parts[0] in ("confirm", "release")
              and TOKEN.fullmatch(parts[1]) and HEX64.fullmatch(parts[2])
              and pending.get(parts[2]) == parts[1]):
            del pending[parts[2]]
            if parts[0] == "confirm":
                seen.add(parts[2])
        else:
            raise LedgerError("invalid ledger entry")
    return seen, pending


def _ensure_private_file(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    return os.fdopen(fd, "a+", encoding="utf-8")


def read_ledger(path):
    """Read confirmed and pending entries under a shared lock. Missing file means empty."""
    path = Path(path)
    if not path.exists():
        return set(), {}
    with path.open("r", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_SH)
        f.seek(0)
        return _parse_ledger(f)


def claim_recovery(path, digest):
    """Atomically claim one 64-hex recovery digest under LOCK_EX + fsync.

    Returns dict with keys: status ('claimed'|'pending_claim'|'already_recovered'),
    recovery_hash, claim_id (str or None), won (bool).
    """
    if not isinstance(digest, str) or not HEX64.fullmatch(digest):
        raise LedgerError("recovery_hash must be 64-char lowercase hex")
    with _ensure_private_file(path) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        seen, pending = _parse_ledger(f)
        if digest in seen:
            return {"status": "already_recovered", "recovery_hash": digest, "claim_id": None, "won": False}
        if digest in pending:
            return {"status": "pending_claim", "recovery_hash": digest, "claim_id": pending[digest], "won": False}
        claim_id = uuid.uuid4().hex
        f.write(f"claim {claim_id} {digest}\n")
        f.flush()
        os.fsync(f.fileno())
        return {"status": "claimed", "recovery_hash": digest, "claim_id": claim_id, "won": True}


def finish_claim(path, op, claim_id, digest=None):
    """Durably confirm or release a matching pending claim under LOCK_EX + fsync.

    If digest is omitted, locates the unique pending claim with claim_id.
    """
    if op not in ("confirm", "release"):
        raise LedgerError("op must be confirm or release")
    if not isinstance(claim_id, str) or not TOKEN.fullmatch(claim_id):
        raise LedgerError("invalid claim_id")
    path = Path(path)
    if not path.exists():
        raise LedgerError("no matching pending claim for this decision")
    with _ensure_private_file(path) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        _, pending = _parse_ledger(f)
        if digest is None:
            matches = [h for h, cid in pending.items() if cid == claim_id]
            if len(matches) != 1:
                raise LedgerError("no matching pending claim for this decision")
            digest = matches[0]
        elif pending.get(digest) != claim_id:
            raise LedgerError("no matching pending claim for this decision")
        f.write(f"{op} {claim_id} {digest}\n")
        f.flush()
        os.fsync(f.fileno())
        return {"status": "confirmed" if op == "confirm" else "released",
                "recovery_hash": digest, "claim_id": claim_id}


def confirm_claim(path, claim_id, digest=None):
    return finish_claim(path, "confirm", claim_id, digest=digest)


def release_claim(path, claim_id, digest=None):
    return finish_claim(path, "release", claim_id, digest=digest)


# ---------------------------------------------------------------- schema helpers

def _table_exists(db, suffix):
    row = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (PREFIX + suffix,),
    ).fetchone()
    return row is not None


def _table_columns(db, suffix):
    if not _table_exists(db, suffix):
        return set()
    return {row[1] for row in db.execute(f"PRAGMA table_info({PREFIX}{suffix})")}


def _not_excluded(column):
    """The same rule as SQL, for the end of a WHERE. LIKE's own wildcards cannot get in: a seat name has none."""
    if not all(re.fullmatch(r"[a-z0-9-]+", tag) for tag in EXCLUDED_SEATS):
        raise ValueError("an excluded seat's name is lower-case letters, digits and dashes")
    return "".join(f" AND lower({column}) NOT LIKE '%{tag}%'" for tag in EXCLUDED_SEATS)


def _is_excluded(provider_instance_id):
    low = str(provider_instance_id or "").lower()
    return any(tag in low for tag in EXCLUDED_SEATS)


def _query(db, sql, *params):
    return db.execute(sql.replace("v2_", PREFIX), params)


# ---------------------------------------------------------------- FD-04 failed receiver reconciliation

def _parse_task_ids(raw):
    if not raw:
        return []
    try:
        vals = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return []
    if not isinstance(vals, list):
        return []
    return sorted({v for v in vals if isinstance(v, str) and v.strip()})


def _later_delivery_successor(db, thread_id, run_id, since, until, task_ids):
    """A later completed run must account for every worker in the failed delivery."""
    if not task_ids:
        return False
    want = set(task_ids)
    rows = _query(
        db,
        f"""SELECT m.run_id, json_extract(m.payload_json,'$.delegatedCompletion.taskIds')
           FROM v2_messages m JOIN v2_runs r ON r.run_id=m.run_id AND r.thread_id=m.thread_id
           WHERE m.thread_id=? AND m.role='user' AND m.created_at>=? AND m.created_at<=?
             AND m.run_id IS NOT ?
             AND json_extract(m.payload_json,'$.delegatedCompletion.taskIds') IS NOT NULL
             AND r.status='completed'{_not_excluded("coalesce(r.provider_instance_id,'')")}""",
        thread_id, since, until, run_id,
    ).fetchall()
    for _, raw in rows:
        want.difference_update(_parse_task_ids(raw))
    return not want


def _timing_later_run(db, thread_id, run_id, since, until):
    return _query(
        db,
        """SELECT 1 FROM v2_runs WHERE thread_id=? AND requested_at>=? AND requested_at<=?
           AND run_id IS NOT ?
           AND status IN ('completed','running','starting','waiting','queued','preparing')
           LIMIT 1""",
        thread_id, since, until, run_id,
    ).fetchone() is not None


def _inspect_workers(db, thread_id, task_ids, subagent_cols):
    """Inspect worker completion and saved-result presence without ever selecting prompt/result text."""
    if not task_ids or not subagent_cols:
        return {"known": False, "total": len(task_ids), "completed": 0, "saved_results": 0,
                "acked": 0, "all_acked": False}
    has_delivery_col = "completion_delivery_state" in subagent_cols
    has_payload = "payload_json" in subagent_cols
    has_provider = "provider_instance_id" in subagent_cols
    delivery_expr = (
        "coalesce(s.completion_delivery_state, json_extract(s.payload_json,'$.completionDelivery.state'))"
        if has_delivery_col and has_payload else
        ("s.completion_delivery_state" if has_delivery_col else
         ("json_extract(s.payload_json,'$.completionDelivery.state')" if has_payload else "NULL"))
    )
    obs_expr = "json_extract(s.payload_json,'$.completionDelivery.observedByRunId')" if has_payload else "NULL"
    result_expr = (
        "CASE WHEN length(trim(coalesce(json_extract(s.payload_json,'$.result'),''))) > 0 THEN 1 ELSE 0 END"
        if has_payload else "0"
    )
    prov_expr = "s.provider_instance_id" if has_provider else "NULL"
    rows = _query(
        db,
        f"""SELECT s.subagent_id, s.status, {delivery_expr}, {obs_expr}, {result_expr}, {prov_expr}
            FROM v2_subagents s
            WHERE s.thread_id=? AND s.subagent_id IN (SELECT value FROM json_each(?))""",
        thread_id, json.dumps(list(task_ids)),
    ).fetchall()
    if not rows:
        return {"known": False, "total": len(task_ids), "completed": 0, "saved_results": 0,
                "acked": 0, "all_acked": False}
    completed = saved = acked = 0
    saved_keys = []
    for sid, status, dstate, obs_run, has_res, prov in rows:
        if _is_excluded(prov):
            continue
        obs_completed = False
        if obs_run:
            obs_row = _query(
                db, "SELECT status FROM v2_runs WHERE thread_id=? AND run_id=? LIMIT 1",
                thread_id, obs_run,
            ).fetchone()
            obs_completed = bool(obs_row and str(obs_row[0] or "").lower() == "completed")
        is_acked = str(dstate or "").lower() in ACKED_DELIVERY_STATES or obs_completed
        if is_acked:
            acked += 1
        is_completed = str(status or "").lower() == "completed"
        if is_completed:
            completed += 1
            if not is_acked and has_res:
                saved += 1
                saved_keys.append(_key("worker", thread_id, sid))
    return {
        "known": True,
        "total": len(task_ids),
        "completed": completed,
        "saved_results": saved,
        "acked": acked,
        "all_acked": acked == len(task_ids),
        "saved_keys": sorted(saved_keys),
    }


def discover_failed_receivers(db, threads, now, cutoff, until, grace=0, ledger_path=None, owner="owner-runtime"):
    """Find failed/interrupted/missing receiving runs, reconcile worker saved results, successors, and ledger.

    Returns a list of pseudonymous records (no raw thread/message/task IDs, no transcript text).
    Also returns a side-map {thread_id: [unresolved_records]} for FD-29 waiting classification.
    """
    if not threads:
        return [], {}
    scope = json.dumps(list(threads))
    seen, pending = read_ledger(ledger_path) if ledger_path else (set(), {})
    subagent_cols = _table_columns(db, "subagents")

    # Source 1: delegatedCompletion messages whose receiving run failed, was interrupted, or is missing.
    msg_rows = _query(
        db,
        f"""SELECT m.thread_id, m.run_id, m.message_id, m.created_at,
                  json_extract(m.payload_json,'$.delegatedCompletion.taskIds'),
                  r.status, r.completed_at
           FROM v2_messages m JOIN v2_threads t ON t.thread_id=m.thread_id
           LEFT JOIN v2_runs r ON r.run_id=m.run_id AND r.thread_id=m.thread_id
           WHERE m.thread_id IN (SELECT value FROM json_each(?)) AND m.role='user'
             AND m.created_at>=? AND m.created_at<=?
             AND json_extract(m.payload_json,'$.delegatedCompletion.taskIds') IS NOT NULL
             {_not_excluded("CASE WHEN r.run_id IS NULL THEN t.provider_instance_id ELSE r.provider_instance_id END")}
           ORDER BY m.created_at""",
        scope, cutoff, until,
    ).fetchall()

    # Group by (thread_id, run_id) when run_id is present so one failed receiving run yields one candidate.
    grouped = {}
    for th, run_id, msg_id, at, raw_tasks, status, end in msg_rows:
        if status not in (*FAILED_RECEIVER_STATUSES, None):
            continue
        ref_time = end or at
        if grace > 0 and _seconds(ref_time) > now - grace:
            continue
        tids = _parse_task_ids(raw_tasks)
        gkey = (th, run_id) if run_id else (th, None, msg_id)
        if gkey not in grouped:
            grouped[gkey] = {"thread_id": th, "run_id": run_id, "message_id": msg_id,
                             "at": at, "end": end, "status": status, "task_ids": set(tids)}
        else:
            grouped[gkey]["task_ids"].update(tids)

    # Source 2: completed subagents whose observedByRunId points to a failed/interrupted run with no message row.
    if subagent_cols and "payload_json" in subagent_cols:
        has_delivery_col = "completion_delivery_state" in subagent_cols
        dstate_expr = (
            "coalesce(s.completion_delivery_state, json_extract(s.payload_json,'$.completionDelivery.state'))"
            if has_delivery_col else "json_extract(s.payload_json,'$.completionDelivery.state')"
        )
        sub_rows = _query(
            db,
            f"""SELECT s.thread_id,
                       json_extract(s.payload_json,'$.completionDelivery.observedByRunId'),
                       s.subagent_id, coalesce(s.completed_at, s.updated_at), r.status, r.completed_at, {dstate_expr}
                FROM v2_subagents s
                JOIN v2_runs r ON r.run_id=json_extract(s.payload_json,'$.completionDelivery.observedByRunId')
                              AND r.thread_id=s.thread_id
                WHERE s.thread_id IN (SELECT value FROM json_each(?))
                  AND lower(s.status)='completed'
                  AND r.status IN ('failed','interrupted')
                  AND coalesce(r.completed_at, r.requested_at)>=?
                  AND coalesce(r.completed_at, r.requested_at)<=?{_not_excluded("coalesce(r.provider_instance_id,'')")}""",
            scope, cutoff, until,
        ).fetchall()
        for th, obs_run, sid, at, status, end, dstate in sub_rows:
            if str(dstate or "").lower() in ACKED_DELIVERY_STATES:
                continue
            ref_time = end or at
            if grace > 0 and _seconds(ref_time) > now - grace:
                continue
            gkey = (th, obs_run)
            if gkey not in grouped:
                grouped[gkey] = {"thread_id": th, "run_id": obs_run, "message_id": None,
                                 "at": at, "end": end, "status": status, "task_ids": {sid}}
            else:
                grouped[gkey]["task_ids"].add(sid)

    # A repeated result split across different groups needs reconciliation, never two dispatches.
    groups = defaultdict(set)
    for item in grouped.values():
        for tid in item["task_ids"]:
            groups[item["thread_id"], tid].add(frozenset(item["task_ids"]))
    records = []
    unresolved_by_thread = defaultdict(list)
    seen_hashes = set()
    for item in grouped.values():
        th, run_id, msg_id = item["thread_id"], item["run_id"], item["message_id"]
        tids = sorted(item["task_ids"])
        digest = recovery_hash(th, run_id, msg_id, tids)
        if digest in seen_hashes:
            continue
        seen_hashes.add(digest)
        code = _key("input", th, msg_id) if msg_id else _key("receiver", th, run_id or "", *tids)
        since = item["end"] or item["at"]
        workers = _inspect_workers(db, th, tids, subagent_cols)
        proven_succ = workers["all_acked"] or _later_delivery_successor(db, th, run_id, since, until, tids)
        later_run = _timing_later_run(db, th, run_id, since, until)

        if digest in seen:
            lstate, cid = "acked", None
        elif digest in pending:
            lstate, cid = "pending", pending[digest]
        else:
            lstate, cid = "unclaimed", None

        # Timing alone cannot prove a human-initiated later run rescued a completed worker's saved result.
        later_run_unproven = bool(later_run and not proven_succ)
        if lstate == "acked" or proven_succ:
            resolution = "resolved"
            needs_recovery, needs_review = False, False
        elif lstate == "pending":
            resolution = "pending_claim"
            needs_recovery, needs_review = False, True
        elif any(len(groups[th, tid]) > 1 for tid in tids):
            resolution = "overlapping_groups"
            needs_recovery, needs_review = False, True
        elif workers["saved_results"] and workers["saved_results"] + workers["acked"] == len(tids):
            resolution = "recoverable_saved_result"
            needs_recovery, needs_review = True, True
        else:
            resolution = "unresolved_review"
            needs_recovery, needs_review = False, True

        rec = {
            "key": code,
            "recovery_hash": digest,
            "thread_key": _key("thread", th),
            "at": item["at"],
            "age_min": max(0, int((now - _seconds(item["at"])) / 60)),
            "receiver_status": item["status"] or "unknown",
            "task_count": len(tids),
            "worker_keys": workers.get("saved_keys", []),
            "completed_workers": workers["completed"],
            "saved_results": workers["saved_results"],
            "successor_proven": proven_succ,
            "later_run_unproven": later_run_unproven,
            "ledger_state": lstate,
            "claim_id": cid,
            "resolution": resolution,
            "needs_recovery": needs_recovery,
            "needs_review": needs_review,
            "owner": owner if needs_review else None,
            "rerun_worker": False,
            "message_sent": False,
        }
        records.append(rec)
        if needs_review:
            unresolved_by_thread[th].append(rec)
    return records, dict(unresolved_by_thread)


def recover_once(db, threads, now, cutoff, until, ledger_path, deliver=None, owner="owner-runtime", grace=0):
    """Reconcile failed receivers and recover each saved worker result at most once via durable ledger.

    - Never reruns the worker (`rerun_worker=False`).
    - Never sends real messages (`message_sent=False`); caller supplies an optional local `deliver` hook.
    - If `deliver` raises, the claim remains durably pending (never silently replayed or auto-released).
    - If `deliver` succeeds, the claim is durably confirmed (`confirm <id> <hash>` + fsync).
    - Unresolved cases produce at most one review assigned to `owner`.
    """
    candidates, _ = discover_failed_receivers(
        db, threads, now, cutoff, until, grace=grace, ledger_path=ledger_path, owner=owner,
    )
    actions, reviews = [], []
    reviewed_hashes = set()

    for rec in candidates:
        digest = rec["recovery_hash"]
        if rec["resolution"] == "resolved":
            actions.append({**rec, "outcome": "already_resolved"})
            continue

        if rec["resolution"] == "recoverable_saved_result":
            claim = claim_recovery(ledger_path, digest)
            if not claim["won"]:
                updated = {**rec, "ledger_state": "acked" if claim["status"] == "already_recovered" else "pending",
                           "claim_id": claim["claim_id"], "outcome": claim["status"]}
                actions.append(updated)
                if claim["status"] == "pending_claim" and digest not in reviewed_hashes:
                    reviewed_hashes.add(digest)
                    reviews.append(_review_entry(updated, owner, "pending_claim"))
                continue

            cid = claim["claim_id"]
            if deliver is None:
                claimed_rec = {**rec, "ledger_state": "pending", "claim_id": cid, "outcome": "claimed"}
                actions.append(claimed_rec)
                if digest not in reviewed_hashes:
                    reviewed_hashes.add(digest)
                    reviews.append(_review_entry(claimed_rec, owner, "claimed_awaiting_confirm"))
                continue

            payload = {
                "key": rec["key"],
                "recovery_hash": digest,
                "thread_key": rec["thread_key"],
                "claim_id": cid,
                "owner": owner,
                "worker_keys": rec["worker_keys"],
                "completed_workers": rec["completed_workers"],
                "saved_results": rec["saved_results"],
                "rerun_worker": False,
                "message_sent": False,
            }
            try:
                ok = deliver(payload)
                if ok is not True:
                    raise RuntimeError("delivery_declined")
            except Exception as exc:
                failed_rec = {**rec, "ledger_state": "pending", "claim_id": cid,
                              "outcome": "failed_pending_reconcile", "error": type(exc).__name__}
                actions.append(failed_rec)
                if digest not in reviewed_hashes:
                    reviewed_hashes.add(digest)
                    reviews.append(_review_entry(failed_rec, owner, "failed_pending_reconcile"))
                continue

            confirm_claim(ledger_path, cid, digest=digest)
            actions.append({**rec, "ledger_state": "acked", "claim_id": cid, "resolution": "resolved",
                            "needs_recovery": False, "needs_review": False, "owner": None,
                            "outcome": "recovered", "acked": True})
            continue

        # Pending claim or unresolved receiver without recoverable saved result -> exactly one review.
        actions.append({**rec, "outcome": rec["resolution"]})
        if rec["needs_review"] and digest not in reviewed_hashes:
            reviewed_hashes.add(digest)
            reviews.append(_review_entry(rec, owner, rec["resolution"]))

    return {
        "schema": RECOVERY_SCHEMA,
        "recovered": sum(1 for a in actions if a.get("outcome") == "recovered"),
        "claimed": sum(1 for a in actions if a.get("outcome") == "claimed"),
        "pending": sum(1 for a in actions if a.get("outcome") in ("pending_claim", "failed_pending_reconcile")),
        "already_resolved": sum(1 for a in actions if a.get("outcome") in ("already_resolved", "already_recovered")),
        "actions": actions,
        "reviews": reviews,
        "rerun_worker": False,
        "message_sent": False,
    }


def _review_entry(rec, owner, reason):
    return {
        "key": rec["key"],
        "recovery_hash": rec["recovery_hash"],
        "thread_key": rec["thread_key"],
        "owner": owner,
        "reason": reason,
        "completed_workers": rec["completed_workers"],
        "saved_results": rec["saved_results"],
        "later_run_unproven": rec["later_run_unproven"],
        "claim_id": rec.get("claim_id"),
        "age_min": rec["age_min"],
        "rerun_worker": False,
    }


# ---------------------------------------------------------------- FD-29 waiting-thread classification

def classify_threads(db, threads, now, unresolved_by_thread=None, grace=900):
    """Distinguish waiting_on_children, deferred, needs_human_decision, failed, running, and idle_completed.

    Invariants (FD-29):
    - A waiting parent with runnable children and zero pending human requests produces NO human escalation.
    - An unresolved failed receiver produces exactly ONE review (carried in unresolved_by_thread).
    - Reads metadata only; never selects text/prompts/answers/transcripts.
    """
    unresolved_by_thread = unresolved_by_thread or {}
    thread_cols = _table_columns(db, "threads")
    subagent_cols = _table_columns(db, "subagents")
    req_cols = _table_columns(db, "runtime_requests")

    counts = Counter({
        "waiting_on_children": 0,
        "deferred": 0,
        "needs_human_decision": 0,
        "failed": 0,
        "running": 0,
        "idle_completed": 0,
        "human_escalations": 0,
        "unresolved_receiver_reviews": 0,
    })
    details = []

    for th in threads:
        # Latest eligible run on this thread.
        run_row = _query(
            db,
            f"""SELECT run_id, status, requested_at, completed_at
               FROM v2_runs
               WHERE thread_id=?{_not_excluded("coalesce(provider_instance_id,'')")}
               ORDER BY requested_at DESC, rowid DESC LIMIT 1""",
            th,
        ).fetchone()
        latest_status = str(run_row[1]).lower() if (run_row and run_row[1] is not None) else None
        latest_at = (run_row[3] or run_row[2]) if run_row else None

        # Pending human runtime requests (user_input / command approvals).
        pending_requests = 0
        if req_cols:
            res_filter = "resolved_at IS NULL AND " if "resolved_at" in req_cols else ""
            row = _query(
                db,
                f"""SELECT count(*) FROM v2_runtime_requests
                    WHERE thread_id=? AND {res_filter}
                      lower(coalesce(status,'')) NOT IN ('resolved','cancelled','completed','expired')""",
                th,
            ).fetchone()
            pending_requests = int(row[0] or 0) if row else 0

        # Runnable children: active/queued subagents or child threads with runnable runs.
        runnable_children = 0
        if subagent_cols:
            has_child = "child_thread_id" in subagent_cols
            has_prov = "provider_instance_id" in subagent_cols
            child_expr = "child_thread_id" if has_child else "NULL"
            prov_expr = "provider_instance_id" if has_prov else "NULL"
            sub_rows = _query(
                db,
                f"SELECT status, {child_expr}, {prov_expr} FROM v2_subagents WHERE thread_id=?",
                th,
            ).fetchall()
            for sstatus, child_tid, prov in sub_rows:
                if _is_excluded(prov):
                    continue
                low = str(sstatus or "").lower()
                if low in RUNNABLE_CHILD_STATUSES:
                    runnable_children += 1
                elif child_tid and low not in ("completed", "cancelled", "failed", "interrupted"):
                    crun = _query(
                        db,
                        "SELECT status FROM v2_runs WHERE thread_id=? ORDER BY requested_at DESC, rowid DESC LIMIT 1",
                        child_tid,
                    ).fetchone()
                    if crun and str(crun[0] or "").lower() in RUNNABLE_CHILD_STATUSES:
                        runnable_children += 1

        # Deferred / snoozed metadata on thread payload.
        is_snoozed = False
        is_settled = False
        if "payload_json" in thread_cols:
            trow = _query(
                db,
                """SELECT json_extract(payload_json,'$.snoozedUntil'),
                          json_extract(payload_json,'$.settledAt') IS NOT NULL
                   FROM v2_threads WHERE thread_id=? LIMIT 1""",
                th,
            ).fetchone()
            if trow:
                if isinstance(trow[0], str) and trow[0].strip():
                    try:
                        is_snoozed = _seconds(trow[0]) > now
                    except ValueError:
                        is_snoozed = False
                is_settled = bool(trow[1])

        unresolved = unresolved_by_thread.get(th, [])
        review_count = len(unresolved)
        human_escalation = False
        reason = None

        if pending_requests > 0:
            state = "needs_human_decision"
            reason = "pending_runtime_request"
            human_escalation = True
        elif review_count > 0:
            state = "failed"
            reason = "unresolved_failed_receiver"
        elif runnable_children > 0:
            state = "waiting_on_children"
            reason = "runnable_children"
        elif latest_status in FAILED_RECEIVER_STATUSES and (
            not latest_at or grace <= 0 or _seconds(latest_at) <= now - grace
        ):
            state = "failed"
            reason = "run_" + latest_status
        elif is_snoozed or latest_status in ("queued", "preparing"):
            state = "deferred"
            reason = "snoozed" if is_snoozed else "queued_run"
        elif latest_status in ("running", "starting"):
            state = "running"
            reason = "active_run"
        elif latest_status == "waiting":
            # Waiting with zero pending input requests, zero runnable children, zero failures -> deferred/idle, not human spam.
            state = "deferred"
            reason = "waiting_no_request"
        else:
            state = "idle_completed"
            reason = "settled" if is_settled else (latest_status or "idle")

        counts[state] += 1
        if human_escalation:
            counts["human_escalations"] += 1
        counts["unresolved_receiver_reviews"] += review_count
        details.append({
            "thread_key": _key("thread", th),
            "state": state,
            "reason": reason,
            "runnable_children": runnable_children,
            "pending_requests": pending_requests,
            "human_escalation": human_escalation,
            "unresolved_receiver_reviews": review_count,
        })

    return dict(counts), details
