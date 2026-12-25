"""Deterministic scout-finish ingest + Owner Handoff Packets for the SISO Leverage Atlas.

Last mile between a scout's structured JSON finish and an owner picking up work:

  scout JSON  --ingest_scout()-->  deduplicated benchmark / idea / graveyard rows
                                   (+ one scouts.jsonl pass record)
  idea row    --build_handoff()--> compact Owner Handoff Packet, fail-closed `ready`
  packet      --check_handoff()--> consumer re-derives the packet and confirms it

Guarantees:
  * Privacy firewall: any forbidden key (raw_prompt, messages, transcript, credentials,
    api_key, payload_json, ...), secret-shaped string (sk-, ghp_, github_pat_, AKIA,
    PRIVATE KEY blocks, ...), e-mail address, or oversized blob rejects the WHOLE payload
    with rejection_reason "privacy_violation". Nothing is written and no value is echoed.
  * Idempotent retry: every row carries row_hash = sha256(normalized scout, domain,
    title, target_benchmark). Re-ingesting the same payload adds 0 rows and reports
    already_ingested for each item.
  * Explicit per-item outcomes: accepted | already_ingested | rejected_duplicate |
    rejected_graveyard | rejected_invalid_benchmark | rejected_unscored_proof |
    rejected_privacy, each with reason + matched_id.
  * Handoffs fail closed: lease conflict, capacity wait/defer/unknown, unknown or
    graveyard idea, graveyard collision, missing falsifier / consumer check, or
    unscored / stale proof all force ready=false with explicit blocked_reasons.

Stores aggregate metrics, repo paths, short titles and receipts only.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from pathlib import Path
from typing import Any

from . import leverage as LV

SCHEMA = "siso-leverage-ingest/1"
HANDOFF_SCHEMA = "siso-leverage-handoff/1"
PAYLOAD_SCHEMA = "siso-leverage-scout/1"

OUTCOMES = (
    "accepted",
    "already_ingested",
    "rejected_duplicate",
    "rejected_graveyard",
    "rejected_invalid_benchmark",
    "rejected_unscored_proof",
    "rejected_privacy",
)

PROOF_TAGS = ("[MEASURED]", "[SIMULATED]", "[FALSIFIED]", "[DERIVED]")
# An unmeasured idea (est_multiplier_x null, estimate_status "unmeasured") claims no number, so an
# observed incident with a pointer (PR, EDGE-CASES entry, error) is valid evidence for it.
UNMEASURED_PROOF_TAGS = PROOF_TAGS + ("[OBSERVED]",)
MAX_PROOF_AGE_DAYS = 30
MAX_STRING_LEN = 1200
DUP_THRESHOLD = 0.72

FORBIDDEN_KEYS = frozenset(LV._FORBIDDEN_KEYS | {
    "conversation", "conversations", "chat", "raw", "raw_output", "raw_response",
    "stdout_full", "password", "passwd", "private_key", "access_token", "refresh_token",
    "authorization", "cookie", "cookies", "session_token", "client_data", "customer",
    "customers", "payroll",
})

_SECRET_PATTERNS = (
    ("openai_anthropic_key", re.compile(r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_\-]{8,}")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9])(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{8,}")),
    ("github_pat", re.compile(r"github_pat_[A-Za-z0-9_]{8,}")),
    ("aws_access_key", re.compile(r"(?<![A-Z0-9])AKIA[0-9A-Z]{16}")),
    ("google_api_key", re.compile(r"AIza[0-9A-Za-z_\-]{30,}")),
    ("slack_token", re.compile(r"xox[abprs]-[A-Za-z0-9\-]{8,}")),
    ("private_key_block", re.compile(r"BEGIN [A-Z ]*PRIVATE KEY")),
    ("bearer_token", re.compile(r"(?i)bearer\s+[A-Za-z0-9_\-\.=]{16,}")),
    # A real address needs dot-separated host labels ending in an alphabetic TLD, so a code reference such as
    # "symbols: name@line..." (no host label, no TLD) passes while user@example.com and a.b@mail.example.com still fail.
    ("email_address", re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+"
                                 r"[A-Za-z]{2,24}(?![A-Za-z0-9\-])")),
)

_BM_ID_RE = re.compile(r"^BM-[A-Z0-9][A-Z0-9\-]{1,46}$")
_ATLAS_IDEA_RE = re.compile(r"^IDEA-\d{3,}$")
# a scout's own id for an idea inside its payload (IDEA-DG-1); later stacks_on may cite it, in this payload or a later one
_LOCAL_IDEA_RE = re.compile(r"^IDEA-[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*$")
MAX_PREREQS = 8
_SCOUT_ID_RE = re.compile(r"^SCOUT-\d{3,}$")
_CAPACITY_CLEAR = frozenset({"allow", "allowed", "ok", "idle", "go", "clear"})


class IngestError(Exception):
    pass


# ---------------------------------------------------------------- helpers


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def row_hash(scout: str, domain: str, title: str, target_benchmark: str) -> str:
    raw = "\x1f".join(_norm(x) for x in (scout, domain, title, target_benchmark))
    return "ik-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _parse_date(value: Any) -> dt.datetime | None:
    s = str(value or "").strip()
    if not s:
        return None
    try:
        if len(s) == 10:
            d = dt.datetime.strptime(s, "%Y-%m-%d")
        else:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def _now(now: dt.datetime | None) -> dt.datetime:
    return now or dt.datetime.now(dt.timezone.utc)


def privacy_scan(obj: Any, where: str = "payload") -> list[dict[str, str]]:
    """Return privacy findings as {where, kind}. Never includes the offending value."""
    findings: list[dict[str, str]] = []

    def walk(o: Any, path: str) -> None:
        if isinstance(o, dict):
            for k, v in o.items():
                if str(k).lower() in FORBIDDEN_KEYS:
                    findings.append({"where": f"{path}.{k}", "kind": f"forbidden_key:{str(k).lower()}"})
                    continue
                walk(v, f"{path}.{k}")
        elif isinstance(o, list):
            for i, item in enumerate(o):
                walk(item, f"{path}[{i}]")
        elif isinstance(o, str):
            if len(o) > MAX_STRING_LEN:
                findings.append({"where": path, "kind": "oversized_string"})
                return
            for name, rx in _SECRET_PATTERNS:
                if rx.search(o):
                    findings.append({"where": path, "kind": f"secret_pattern:{name}"})
                    break

    walk(obj, where)
    return findings


def _has_proof_tag(text: Any, tags: tuple[str, ...] = PROOF_TAGS) -> bool:
    s = str(text or "")
    return any(tag in s for tag in tags)


def _proof_problem(item: dict[str, Any], now: dt.datetime, require_date: bool,
                   max_age_days: int = MAX_PROOF_AGE_DAYS) -> str | None:
    tags = UNMEASURED_PROOF_TAGS if LV.is_unmeasured(item) else PROOF_TAGS
    if not _has_proof_tag(item.get("evidence"), tags):
        return f"unscored_proof: evidence lacks a proof tag ({', '.join(tags)})"
    raw = item.get("proof_at")
    if raw in (None, ""):
        return "unscored_proof: missing proof_at date" if require_date else None
    when = _parse_date(raw)
    if when is None:
        return f"unscored_proof: unparseable proof_at '{raw}'"
    if when > now + dt.timedelta(days=1):
        return f"stale_proof: proof_at {raw} is in the future"
    age = (now - when).days
    if age > max_age_days:
        return f"stale_proof: proof_at {raw} is {age}d old (> {max_age_days}d)"
    return None


def _num(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _title_dup(title: str, rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    toks = LV._tokens(title)
    if not toks:
        return None
    for row in rows:
        etoks = LV._tokens(row.get("title") or "")
        if etoks and len(toks & etoks) / len(toks | etoks) >= DUP_THRESHOLD:
            return row
    return None


def _outcome(kind: str, title: str, outcome: str, reason: str = "", matched_id: str | None = None,
             key: str | None = None, assigned_id: str | None = None) -> dict[str, Any]:
    assert outcome in OUTCOMES
    return {
        "kind": kind,
        "title": title,
        "outcome": outcome,
        "reason": reason,
        "matched_id": matched_id,
        "assigned_id": assigned_id,
        "row_hash": key,
    }


def _next_idea_num(ideas: list[dict[str, Any]]) -> int:
    return int(LV._next_idea_id(ideas).split("-")[1])


# ---------------------------------------------------------------- ingest


def ingest_scout(
    payload: dict[str, Any],
    root: Path | str | None = None,
    dry_run: bool = False,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Fold one scout's structured JSON finish into the Atlas. Safe to retry."""
    now_dt = _now(now)
    r = Path(root) if root else LV.default_root()
    items_in: list[tuple[str, dict[str, Any]]] = []
    if isinstance(payload, dict):
        for kind, field in (("benchmark", "benchmarks"), ("idea", "ideas"), ("graveyard", "graveyard")):
            for it in payload.get(field) or []:
                items_in.append((kind, it if isinstance(it, dict) else {}))

    def _title_of(kind: str, it: dict[str, Any]) -> str:
        return str(it.get("id") if kind == "benchmark" else it.get("title") or "")[:120]

    base = {"schema": SCHEMA, "dry_run": dry_run, "root": str(r)}

    # 1. Whole-payload privacy firewall (before anything else is read or written).
    findings = privacy_scan(payload)
    if findings:
        return {
            **base,
            "status": "rejected",
            "rejection_reason": "privacy_violation",
            "privacy_findings": findings[:20],
            "added": 0,
            "already_ingested": 0,
            "rejected": len(items_in),
            "scout_id": None,
            "items": [
                _outcome(k, _title_of(k, it), "rejected_privacy", "payload failed privacy firewall")
                for k, it in items_in
            ],
        }

    if not isinstance(payload, dict):
        raise IngestError("payload must be a JSON object")
    scout = str(payload.get("scout") or "").strip()
    domain = str(payload.get("domain") or "").strip()
    if not scout:
        raise IngestError("payload.scout (model / scout name) is required")
    if domain not in LV.DOMAINS:
        raise IngestError(f"payload.domain '{domain}' invalid; expected one of {', '.join(LV.DOMAINS)}")
    if not items_in:
        raise IngestError("payload has no benchmarks, ideas, or graveyard items")
    at = str(payload.get("at") or LV._now_iso())

    atlas = LV.load_atlas(r)
    bms = atlas["benchmarks"]
    ideas = atlas["ideas"]
    scouts = atlas["scouts"]
    bm_by_id = {b["id"]: b for b in bms}
    idea_by_id = {i["id"]: i for i in ideas}
    keys_bm = {b.get("row_hash"): b for b in bms if b.get("row_hash")}
    keys_idea = {i.get("row_hash"): i for i in ideas if i.get("row_hash")}
    next_num = _next_idea_num(ideas)
    # scout-local idea ids (IDEA-DG-1) -> atlas ids, from earlier ingests and from this payload as it is accepted
    local_map = {(i.get("scout_local_id")): i["id"] for i in ideas if i.get("scout_local_id")}

    results: list[dict[str, Any]] = []
    new_bms: list[dict[str, Any]] = []
    new_ideas: list[dict[str, Any]] = []
    batch_keys: set[str] = set()

    # 2. Benchmarks first so ideas in the same payload may target them.
    for kind, it in items_in:
        if kind != "benchmark":
            continue
        bid = str(it.get("id") or "").strip()
        dom = str(it.get("domain") or domain)
        key = row_hash(scout, dom, it.get("title") or bid, bid)
        if key in keys_bm:
            results.append(_outcome(kind, bid, "already_ingested", "identical row_hash already in atlas",
                                    keys_bm[key]["id"], key, keys_bm[key]["id"]))
            continue
        if key in batch_keys:
            results.append(_outcome(kind, bid, "rejected_duplicate", "repeated within this payload", bid, key))
            continue
        if not _BM_ID_RE.match(bid):
            results.append(_outcome(kind, bid, "rejected_invalid_benchmark", "id must match BM-[A-Z0-9-]+", None, key))
            continue
        if bid in bm_by_id:
            results.append(_outcome(kind, bid, "rejected_duplicate",
                                    "benchmark id already exists from a different source", bid, key))
            continue
        bad = []
        if dom not in LV.DOMAINS:
            bad.append(f"domain '{dom}'")
        if it.get("direction") not in LV.DIRECTIONS:
            bad.append(f"direction '{it.get('direction')}'")
        for fld in ("title", "unit"):
            if not str(it.get(fld) or "").strip():
                bad.append(f"missing {fld}")
        nums = {f: _num(it.get(f)) for f in ("baseline", "current", "physics_ceiling")}
        est_status = it.get("estimate_status")
        # null current / ceiling is allowed only as an explicit unknown; a non-null non-number ("~5", "") never passes
        probe = {f: (None if it.get(f) is None else (nums[f] if nums[f] is not None else it.get(f)))
                 for f in nums}
        bprob = LV.benchmark_problem({**probe, "estimate_status": est_status})
        if bprob:
            bad.append(bprob)
        target = None
        if it.get("target") is not None:
            target = _num(it.get("target"))
            if target is None:
                bad.append("non-numeric target")
        if bad:
            results.append(_outcome(kind, bid, "rejected_invalid_benchmark", "; ".join(bad), None, key))
            continue
        prob = _proof_problem(it, now_dt, require_date=False)
        if prob is None and "[MEASURED]" not in str(it.get("evidence")) and "[DERIVED]" not in str(it.get("evidence")):
            prob = "unscored_proof: benchmark evidence must be [MEASURED] or [DERIVED]"
        if prob:
            results.append(_outcome(kind, bid, "rejected_unscored_proof", prob, None, key))
            continue
        row = {
            "id": bid,
            "title": str(it["title"]).strip(),
            "domain": dom,
            "unit": str(it["unit"]).strip(),
            "direction": it["direction"],
            "baseline": nums["baseline"],
            "current": nums["current"],
            "physics_ceiling": nums["physics_ceiling"],
            "evidence": str(it["evidence"]).strip(),
            "owner": str(it.get("owner") or scout).strip(),
            "scout": scout,
            "row_hash": key,
        }
        if est_status == LV.ESTIMATE_UNMEASURED:
            row["estimate_status"] = LV.ESTIMATE_UNMEASURED
        if target is not None:
            row["target"] = target
        if it.get("proof_at"):
            row["proof_at"] = str(it["proof_at"])
        new_bms.append(row)
        bm_by_id[bid] = row
        batch_keys.add(key)
        results.append(_outcome(kind, bid, "accepted", "", None, key, bid))

    # 3. Ideas, then 4. graveyard (so a sibling falsification never blocks the idea it motivated).
    for phase in ("idea", "graveyard"):
        for kind, it in items_in:
            if kind != phase:
                continue
            title = str(it.get("title") or "").strip()
            dom = str(it.get("domain") or domain)
            tbm = str(it.get("target_benchmark") or "").strip()
            key = row_hash(scout, dom, title, tbm)
            if key in keys_idea:
                hit = keys_idea[key]
                results.append(_outcome(kind, title, "already_ingested", "identical row_hash already in atlas",
                                        hit["id"], key, hit["id"]))
                continue
            if key in batch_keys:
                results.append(_outcome(kind, title, "rejected_duplicate", "repeated within this payload", None, key))
                continue
            if not title or dom not in LV.DOMAINS:
                results.append(_outcome(kind, title, "rejected_invalid_benchmark",
                                        f"missing title or invalid domain '{dom}'", None, key))
                continue

            if phase == "idea":
                if tbm not in bm_by_id:
                    results.append(_outcome(kind, title, "rejected_invalid_benchmark",
                                            f"unknown target_benchmark '{tbm}'", None, key))
                    continue
                raw_mult = it.get("est_multiplier_x")
                est_status = it.get("estimate_status")
                unmeasured = raw_mult is None and est_status == LV.ESTIMATE_UNMEASURED
                mult = None if unmeasured else _num(raw_mult)
                effort = str(it.get("effort") or "M")
                if not unmeasured and (mult is None or mult <= 1.0 or est_status is not None):
                    results.append(_outcome(kind, title, "rejected_unscored_proof",
                                            "unscored_proof: est_multiplier_x must be > 1.0, or null with "
                                            f"estimate_status '{LV.ESTIMATE_UNMEASURED}'",
                                            None, key))
                    continue
                if effort not in LV.EFFORTS:
                    results.append(_outcome(kind, title, "rejected_unscored_proof",
                                            "unscored_proof: effort must be S|M|L", None, key))
                    continue
                prob = _proof_problem(it, now_dt, require_date=True)
                if prob:
                    results.append(_outcome(kind, title, "rejected_unscored_proof", prob, None, key))
                    continue
                stacks = [str(s) for s in (it.get("stacks_on") or []) if str(s).strip()]
                stacks = [local_map.get(s, s) if not _ATLAS_IDEA_RE.match(s) else s for s in stacks]
                bad_stack = next((s for s in stacks if s not in idea_by_id
                                  or idea_by_id[s].get("status") == "graveyard"), None)
                if bad_stack:
                    results.append(_outcome(kind, title, "rejected_invalid_benchmark",
                                            f"stacks_on '{bad_stack}' is unknown or graveyard", bad_stack, key))
                    continue
                if not it.get("resurrect_reason"):
                    gv = _graveyard_hits(f"{title} {it.get('mechanism') or ''}", ideas + new_ideas)
                    if gv:
                        h = gv[0]
                        results.append(_outcome(
                            kind, title, "rejected_graveyard",
                            f"collides with graveyard {h['id']} ({h['title']}): {h.get('killed_reason')}; "
                            f"resurrect only if: {h.get('resurrect_if')}", h["id"], key))
                        continue
                dup = _title_dup(title, [i for i in ideas + new_ideas if i.get("status") != "graveyard"])
                if dup:
                    results.append(_outcome(kind, title, "rejected_duplicate",
                                            f"duplicate of active idea {dup['id']}: {dup['title']}", dup["id"], key))
                    continue
                iid = f"IDEA-{next_num:03d}"
                next_num += 1
                row = {
                    "id": iid,
                    "title": title,
                    "domain": dom,
                    "target_benchmark": tbm,
                    "status": "proposed",
                    "scout": scout,
                    "created_at": at,
                    "repo": str(it.get("repo") or "siso-omarchy"),
                    "paths": [str(p) for p in (it.get("paths") or ["*"])],
                    "mechanism": str(it.get("mechanism") or title).strip(),
                    "est_multiplier_x": None if unmeasured else round(mult, 2),
                }
                if unmeasured:
                    row["estimate_status"] = LV.ESTIMATE_UNMEASURED
                row |= {
                    "effort": effort,
                    "stacks_on": stacks,
                    "evidence": str(it.get("evidence") or "").strip(),
                    "boundary_risk": str(it.get("boundary_risk") or "").strip(),
                    "falsifier": str(it.get("falsifier") or "").strip(),
                    "consumer_check_cmd": str(it.get("consumer_check_cmd") or "").strip(),
                    "proof_at": str(it.get("proof_at")),
                    "row_hash": key,
                }
                if it.get("resurrect_reason"):
                    row["resurrect_reason"] = str(it["resurrect_reason"]).strip()
                prereqs = [str(x).strip()[:80] for x in (it.get("prereqs") or []) if str(x).strip()][:MAX_PREREQS]
                if prereqs:
                    row["prereqs"] = prereqs  # non-idea prerequisites (PRs, tools): context, never multiplied
                local = str(it.get("id") or "").strip()
                if _LOCAL_IDEA_RE.match(local) and not _ATLAS_IDEA_RE.match(local) and local not in local_map:
                    row["scout_local_id"] = local
            else:
                if tbm and tbm not in bm_by_id:
                    results.append(_outcome(kind, title, "rejected_invalid_benchmark",
                                            f"unknown target_benchmark '{tbm}'", None, key))
                    continue
                if not str(it.get("killed_reason") or "").strip() or not str(it.get("resurrect_if") or "").strip():
                    results.append(_outcome(kind, title, "rejected_unscored_proof",
                                            "unscored_proof: graveyard entry needs killed_reason and resurrect_if",
                                            None, key))
                    continue
                prob = _proof_problem(it, now_dt, require_date=False, max_age_days=3650)
                if prob:
                    results.append(_outcome(kind, title, "rejected_unscored_proof", prob, None, key))
                    continue
                dup = _title_dup(title, ideas + new_ideas)
                if dup:
                    results.append(_outcome(kind, title, "rejected_duplicate",
                                            f"duplicate of {dup.get('status')} idea {dup['id']}: {dup['title']}",
                                            dup["id"], key))
                    continue
                iid = f"IDEA-{next_num:03d}"
                next_num += 1
                row = {
                    "id": iid,
                    "title": title,
                    "domain": dom,
                    "target_benchmark": tbm,
                    "status": "graveyard",
                    "scout": scout,
                    "created_at": at,
                    "killed_at": at,
                    "mechanism": str(it.get("mechanism") or title).strip(),
                    "killed_reason": str(it["killed_reason"]).strip(),
                    "resurrect_if": str(it["resurrect_if"]).strip(),
                    "evidence": str(it.get("evidence") or "").strip(),
                    "row_hash": key,
                }
            new_ideas.append(row)
            idea_by_id[row["id"]] = row
            if row.get("scout_local_id"):
                local_map[row["scout_local_id"]] = row["id"]
            batch_keys.add(key)
            results.append(_outcome(kind, title, "accepted", "", None, key, row["id"]))

    # 5. Scout pass record (one per scout pass; merged on retry, never duplicated).
    accepted_ids = {"benchmark": [], "idea": [], "graveyard": []}
    for res in results:
        if res["outcome"] == "accepted":
            accepted_ids[res["kind"]].append(res["assigned_id"])
    scout_row = None
    scout_created = False
    if payload.get("log_scout", True):
        skey = row_hash(scout, domain, str(payload.get("scout_id") or ""), str(payload.get("summary") or ""))
        scout_row = next((s for s in scouts if s.get("row_hash") == skey), None)
        if scout_row is None:
            sid = str(payload.get("scout_id") or "")
            taken = {s.get("id") for s in scouts}
            if not _SCOUT_ID_RE.match(sid) or sid in taken:
                n = len(scouts) + 1
                while f"SCOUT-{n:03d}" in taken:
                    n += 1
                sid = f"SCOUT-{n:03d}"
            scout_row = {
                "id": sid,
                "at": at,
                "model": scout,
                "domain": domain,
                "ideas_added": accepted_ids["idea"],
                "graveyard_added": accepted_ids["graveyard"],
                "benchmarks_added": accepted_ids["benchmark"],
                "summary": str(payload.get("summary") or "").strip(),
                "row_hash": skey,
            }
            scout_created = True
            scouts = scouts + [scout_row]
        else:
            scout_row = dict(scout_row)
            for fld, k in (("ideas_added", "idea"), ("graveyard_added", "graveyard"), ("benchmarks_added", "benchmark")):
                scout_row[fld] = list(scout_row.get(fld) or []) + [x for x in accepted_ids[k] if x not in (scout_row.get(fld) or [])]
            scouts = [scout_row if s.get("row_hash") == skey else s for s in scouts]

    added = sum(1 for x in results if x["outcome"] == "accepted")
    already = sum(1 for x in results if x["outcome"] == "already_ingested")
    rejected = len(results) - added - already

    # Final privacy re-check on everything we are about to persist.
    for row in new_bms + new_ideas + ([scout_row] if scout_row else []):
        if privacy_scan(row, str(row.get("id"))):
            raise IngestError(f"internal privacy check failed on {row.get('id')}")

    if not dry_run and (added or scout_created or (scout_row and any(accepted_ids.values()))):
        if new_bms:
            LV._write_jsonl(r / "benchmarks.jsonl", bms + new_bms)
        if new_ideas:
            LV._write_jsonl(r / "ideas.jsonl", ideas + new_ideas)
        if scout_row is not None:
            LV._write_jsonl(r / "scouts.jsonl", scouts)

    return {
        **base,
        "status": "ok" if rejected == 0 else "partial",
        "rejection_reason": None,
        "scout_id": scout_row["id"] if scout_row else None,
        "scout_recorded": scout_created,
        "added": added,
        "already_ingested": already,
        "rejected": rejected,
        "items": results,
    }


def _graveyard_hits(query: str, rows: list[dict[str, Any]], threshold: float = 0.28) -> list[dict[str, Any]]:
    """Same scoring as leverage.check_graveyard, applied to an in-memory row set."""
    qtoks = LV._tokens(query)
    hits = []
    for row in rows:
        if row.get("status") != "graveyard":
            continue
        rtoks = LV._tokens(" ".join(str(row.get(f) or "") for f in ("title", "mechanism", "killed_reason")))
        if not qtoks or not rtoks:
            continue
        inter = qtoks & rtoks
        score = max(len(inter) / len(qtoks | rtoks), 0.7 * len(inter) / min(len(qtoks), len(rtoks)))
        if len(inter) >= 2 and score >= threshold:
            hits.append({**row, "match_score": round(score, 3)})
    hits.sort(key=lambda h: (-h["match_score"], h["id"]))
    return hits


# ---------------------------------------------------------------- wave normalizer (mechanical, never invents numbers)
# Scout waves return a looser shape (new_benchmarks / new_ideas / graveyard_additions, direction "up"/"down",
# killed instead of killed_reason, missing current / physics_ceiling). normalize_wave() maps that shape onto
# siso-leverage-scout/1 by renaming fields and relabelling enums only. Every number in the output is a value copied
# from the same row of the input; a value the wave did not give stays null with estimate_status "unmeasured" and
# the ingest decides. Rows the ingest still cannot express are rejected there, with reasons.

_DIRECTION_ALIASES = {
    "down": "lower_is_better", "lower": "lower_is_better", "decrease": "lower_is_better", "min": "lower_is_better",
    "up": "higher_is_better", "higher": "higher_is_better", "increase": "higher_is_better", "max": "higher_is_better",
}
# labels that only restate what a numeric est_multiplier_x already is (a forecast)
_NUMERIC_ESTIMATE_LABELS = frozenset({"estimated", "estimate", "derived"})
_BM_COPY = ("id", "domain", "title", "unit", "evidence", "owner", "proof_at", "baseline", "target")
_IDEA_COPY = ("id", "title", "domain", "target_benchmark", "effort", "mechanism", "paths", "evidence", "falsifier",
              "consumer_check_cmd", "repo", "proof_at", "resurrect_reason", "est_multiplier_x", "estimate_status")
_GY_COPY = ("title", "domain", "target_benchmark", "resurrect_if", "proof_at", "evidence", "killed_reason")


def _infer_direction(row: dict[str, Any]) -> str | None:
    """Direction from the row's own numbers: target below baseline means lower is better (and vice versa);
    with no baseline, a physics ceiling beyond the target in one direction decides. Never guesses on a tie."""
    base, tgt, ceil = _num(row.get("baseline")), _num(row.get("target")), _num(row.get("physics_ceiling"))
    if base is not None and tgt is not None and base != tgt:
        return "lower_is_better" if tgt < base else "higher_is_better"
    if tgt is not None and ceil is not None and tgt != ceil:
        return "lower_is_better" if ceil < tgt else "higher_is_better"
    return None


def normalize_wave(raw: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """(siso-leverage-scout/1 payload, report of the mechanical rules applied per row)."""
    if not isinstance(raw, dict):
        raise IngestError("wave return must be a JSON object")
    bms_in = raw.get("benchmarks") if raw.get("benchmarks") is not None else raw.get("new_benchmarks")
    ideas_in = raw.get("ideas") if raw.get("ideas") is not None else raw.get("new_ideas")
    gy_in = raw.get("graveyard") if raw.get("graveyard") is not None else raw.get("graveyard_additions")
    bms_in, ideas_in, gy_in = ([r for r in (x or []) if isinstance(r, dict)] for x in (bms_in, ideas_in, gy_in))
    rules: dict[str, list[str]] = {}

    def note(key: str, rule: str) -> None:
        rules.setdefault(key, []).append(rule)

    sl = str(raw.get("slice") or "").strip()
    scout = str(raw.get("scout") or "").strip()
    if not scout:
        scout = f"{raw.get('model') or 'unknown-model'}:{sl or 'wave'}"
        note("envelope", "scout_from_model_and_slice")
    domain = str(raw.get("domain") or "").strip()
    if not domain:
        counts: dict[str, int] = {}
        for r in bms_in + ideas_in + gy_in:
            d = str(r.get("domain") or "")
            if d in LV.DOMAINS:
                counts[d] = counts.get(d, 0) + 1
        if counts:
            domain = max(LV.DOMAINS, key=lambda d: (counts.get(d, 0), -LV.DOMAINS.index(d)))
            note("envelope", "domain_from_most_common_row_domain")
    at = str(raw.get("at") or raw.get("retrieved") or "").strip()
    summary = raw.get("summary")
    if isinstance(summary, list):
        summary = "; ".join(str(x) for x in summary)
    summary = str(summary or "").strip()
    if len(summary) > 400:
        summary = summary[:399] + "…"
        note("envelope", "summary_clipped_400")

    bms_out = []
    for r in bms_in:
        key = f"benchmark:{r.get('id')}"
        o = {k: r[k] for k in _BM_COPY if k in r}
        if not str(o.get("title") or "").strip() and str(r.get("unit") or "").strip():
            o["title"] = r["unit"]
            note(key, "title_from_unit")
        d = r.get("direction")
        if d in LV.DIRECTIONS:
            o["direction"] = d
        elif isinstance(d, str) and d.strip().lower() in _DIRECTION_ALIASES:
            o["direction"] = _DIRECTION_ALIASES[d.strip().lower()]
            note(key, f"direction_label_{d.strip().lower()}")
        elif d is None:
            inferred = _infer_direction(r)
            if inferred:
                o["direction"] = inferred
                note(key, "direction_from_target")
        else:
            o["direction"] = d  # unknown label: passed through so the ingest rejects it by name
        unknown = False
        for fld in ("current", "physics_ceiling"):
            if r.get(fld) is None:
                o[fld] = None
                unknown = True
                note(key, f"{fld}_unmeasured")
            else:
                o[fld] = r[fld]
        if unknown:
            o["estimate_status"] = LV.ESTIMATE_UNMEASURED
        elif r.get("estimate_status") is not None:
            o["estimate_status"] = r["estimate_status"]
        bms_out.append(o)

    ideas_out = []
    for r in ideas_in:
        key = f"idea:{r.get('id') or str(r.get('title') or '')[:40]}"
        o = {k: r[k] for k in _IDEA_COPY if k in r}
        if "boundary_risk" in r or "boundary" in r:
            o["boundary_risk"] = r.get("boundary_risk") if r.get("boundary_risk") is not None else r.get("boundary")
        st = o.get("estimate_status")
        if isinstance(st, str) and st.lower() in _NUMERIC_ESTIMATE_LABELS and _num(o.get("est_multiplier_x")) is not None:
            del o["estimate_status"]
            note(key, f"estimate_label_{st.lower()}_dropped")
        if not o.get("proof_at") and at:
            o["proof_at"] = at
            note(key, "proof_at_from_wave_date")
        stacks, prereqs = [], []
        for s in r.get("stacks_on") or []:
            s = str(s).strip()
            if _ATLAS_IDEA_RE.match(s) or _LOCAL_IDEA_RE.match(s):
                stacks.append(s)
            elif s:
                prereqs.append(s)
        o["stacks_on"] = stacks
        if prereqs:
            o["prereqs"] = prereqs
            note(key, "non_idea_stacks_on_to_prereqs")
        ideas_out.append(o)

    gy_out = []
    for r in gy_in:
        key = f"graveyard:{str(r.get('title') or '')[:40]}"
        o = {k: r[k] for k in _GY_COPY if k in r}
        if not str(o.get("killed_reason") or "").strip() and str(r.get("killed") or "").strip():
            o["killed_reason"] = r["killed"]
            note(key, "killed_reason_from_killed")
        if not str(o.get("evidence") or "").strip():
            src = "killed" if str(r.get("killed") or "").strip() else "killed_reason"
            if str(r.get(src) or "").strip():
                o["evidence"] = r[src]
                note(key, f"evidence_from_{src}")
        gy_out.append(o)

    payload = {"schema": PAYLOAD_SCHEMA, "scout": scout, "domain": domain, "at": at, "summary": summary,
               "benchmarks": bms_out, "ideas": ideas_out, "graveyard": gy_out}
    report = {"schema": SCHEMA + "/normalize", "slice": sl or None, "rows": len(bms_out) + len(ideas_out) + len(gy_out),
              "rules": rules}
    return payload, report


def numbers_in(obj: Any) -> list[float]:
    """Every number inside obj (bools excluded); used to prove the normalizer copies and never synthesizes."""
    out: list[float] = []
    if isinstance(obj, bool):
        return out
    if isinstance(obj, (int, float)):
        return [float(obj)]
    if isinstance(obj, dict):
        for v in obj.values():
            out += numbers_in(v)
    elif isinstance(obj, list):
        for v in obj:
            out += numbers_in(v)
    return out


# ---------------------------------------------------------------- owner handoff


def _capacity_state(capacity_status: Any) -> tuple[bool | None, str]:
    """Return (defer, label). None/unknown is treated as defer (fail closed)."""
    if capacity_status is None:
        return True, "unchecked"
    if isinstance(capacity_status, dict):
        label = str(capacity_status.get("decision") or capacity_status.get("state")
                    or capacity_status.get("verdict") or "").strip().lower()
        if capacity_status.get("allow") is False and label in _CAPACITY_CLEAR:
            label = "deny"
    else:
        label = str(capacity_status).strip().lower()
    if label in _CAPACITY_CLEAR:
        return False, label
    return True, label or "unknown"


def build_handoff(
    idea_id: str,
    owner: str,
    root: Path | str | None = None,
    lease_store: Any = None,
    capacity_status: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Compact deterministic Owner Handoff Packet. ready=False unless every pre-flight passes."""
    now_dt = _now(now)
    atlas = LV.load_atlas(root)
    ideas = atlas["ideas"]
    by_id = {i["id"]: i for i in ideas}
    bms = {b["id"]: b for b in atlas["benchmarks"]}
    idea = by_id.get(idea_id)
    blocked: list[str] = []
    owner = str(owner or "").strip()
    if not owner:
        blocked.append("missing_owner")

    hid = "HO-" + hashlib.sha256(
        "\x1f".join([idea_id, _norm(owner), (idea or {}).get("row_hash") or _norm((idea or {}).get("title"))]).encode()
    ).hexdigest()[:12]

    packet: dict[str, Any] = {
        "schema": HANDOFF_SCHEMA,
        "handoff_id": hid,
        "idea_id": idea_id,
        "owner": owner,
        "repo": None,
        "paths": [],
        "target_benchmark": None,
        "baseline_to_target": None,
        "stack_chain": [],
        "falsifier": None,
        "consumer_check_cmd": None,
        "pre_flight": {"lease_conflict": None, "capacity_defer": None, "graveyard_clear": False},
        "ready": False,
        "blocked_reasons": blocked,
    }

    if idea is None:
        blocked.append(f"unknown_idea:{idea_id}")
        return packet
    status = idea.get("status")
    packet.update({
        "repo": idea.get("repo") or "siso-omarchy",
        "paths": list(idea.get("paths") or ["*"]),
        "target_benchmark": idea.get("target_benchmark") or None,
        "falsifier": idea.get("falsifier") or None,
        "consumer_check_cmd": idea.get("consumer_check_cmd") or None,
    })
    if status == "graveyard":
        blocked.append(f"graveyard_idea:{idea_id}")
    elif status == "shipped":
        blocked.append(f"already_shipped:{idea_id}")
    elif status not in ("proposed", "queued", "benchmarking"):
        blocked.append(f"invalid_status:{status}")

    # Graveyard collision (other entries; an explicit resurrect_reason clears it).
    if status != "graveyard":
        # Falsifications filed in the same scout pass are the evidence that motivated this
        # idea (the scout proposed both knowingly), so they are context, not collisions.
        same_pass = (idea.get("scout"), idea.get("created_at"))
        hits = [h for h in _graveyard_hits(f"{idea.get('title')} {idea.get('mechanism') or ''}", ideas)
                if h["id"] != idea_id
                and not (idea.get("row_hash") and h.get("row_hash")
                         and (h.get("scout"), h.get("created_at")) == same_pass)]
        if hits and not idea.get("resurrect_reason"):
            blocked.append(f"graveyard_collision:{hits[0]['id']}")
        else:
            packet["pre_flight"]["graveyard_clear"] = True

    # Benchmark + proof.
    bm = bms.get(idea.get("target_benchmark") or "")
    if status != "graveyard":
        if bm is None:
            blocked.append(f"unknown_benchmark:{idea.get('target_benchmark')}")
        else:
            m = LV.benchmark_metrics(bm)
            if m["band"] == "unmeasured":
                hr = "unmeasured"
            else:
                hr = "inf" if m["headroom_x"] is None else f"{m['headroom_x']:g}x"

            def g(v: Any) -> str:
                return "unmeasured" if v is None else f"{v:g}"
            packet["baseline_to_target"] = (
                f"{g(bm['baseline'])} -> {g(bm['current'])} -> ceil {g(bm['physics_ceiling'])} {bm['unit']} "
                f"({bm['direction']}, headroom {hr})"
            )
        try:
            chain, combined, measured, unmeasured_links = LV.stack_chain_detail(idea_id, by_id)
            packet["stack_chain"] = chain
            if LV.is_unmeasured(idea):
                packet["combined_x"] = None
                packet["combined_tag"] = "UNMEASURED"
            else:
                packet["combined_x"] = combined
                packet["combined_tag"] = "MEASURED" if measured else "ESTIMATED"
                if unmeasured_links:
                    packet["unmeasured_in_chain"] = unmeasured_links
        except LV.LeverageError as exc:
            blocked.append(f"stack_cycle:{exc}")
        prob = _proof_problem(idea, now_dt, require_date=True)
        if prob:
            blocked.append(prob)
        if not packet["falsifier"]:
            blocked.append("missing_falsifier")
        if not packet["consumer_check_cmd"]:
            blocked.append("missing_consumer_check_cmd")

    # Lease pre-flight (duplicate-dispatch guard).
    if lease_store is None:
        packet["pre_flight"]["lease_conflict"] = None
        blocked.append("lease_unchecked")
    else:
        try:
            res = lease_store.check(packet["repo"], packet["paths"], goal=idea.get("title"), owner=owner)
        except Exception as exc:  # noqa: BLE001 - any lease-plane failure must fail closed
            packet["pre_flight"]["lease_conflict"] = None
            blocked.append(f"lease_check_failed:{type(exc).__name__}")
        else:
            conflicts = res.get("conflicts") or []
            packet["pre_flight"]["lease_conflict"] = bool(conflicts)
            for c in conflicts[:3]:
                blocked.append(f"lease_conflict:{c.get('lease_id')}:{c.get('owner')}")
            if res.get("status") not in ("ok", "conflict"):
                blocked.append(f"lease_check_status:{res.get('status')}")

    # Capacity pre-flight.
    defer, label = _capacity_state(capacity_status)
    packet["pre_flight"]["capacity_defer"] = defer
    if defer:
        blocked.append(f"capacity_{label}")

    packet["ready"] = not blocked
    findings = privacy_scan(packet, "handoff")
    if findings:
        packet["ready"] = False
        blocked.append("privacy_violation")
    return packet


def check_handoff(
    packet: dict[str, Any],
    root: Path | str | None = None,
    lease_store: Any = None,
    capacity_status: Any = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    """Consumer-side check: re-derive the packet from the Atlas and confirm it still holds."""
    problems: list[str] = []
    if not isinstance(packet, dict) or packet.get("schema") != HANDOFF_SCHEMA:
        return {"schema": HANDOFF_SCHEMA + "/check", "status": "error", "ok": False,
                "problems": ["not a siso-leverage-handoff/1 packet"]}
    if privacy_scan(packet, "packet"):
        problems.append("privacy_violation")
    fresh = build_handoff(str(packet.get("idea_id") or ""), str(packet.get("owner") or ""), root=root,
                          lease_store=lease_store, capacity_status=capacity_status, now=now)
    for fld in ("handoff_id", "repo", "paths", "target_benchmark", "stack_chain", "falsifier", "consumer_check_cmd"):
        if packet.get(fld) != fresh.get(fld):
            problems.append(f"drift:{fld}")
    if packet.get("ready") and not fresh["ready"]:
        problems.append("false_readiness: packet claims ready but pre-flight now blocks: "
                        + ", ".join(fresh["blocked_reasons"]))
    if not fresh["ready"]:
        problems.extend(f"blocked:{b}" for b in fresh["blocked_reasons"])
    ok = not problems
    return {"schema": HANDOFF_SCHEMA + "/check", "status": "ok" if ok else "error", "ok": ok,
            "handoff_id": fresh["handoff_id"], "problems": problems}
