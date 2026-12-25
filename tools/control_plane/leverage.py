"""Persistent Git-backed SISO Leverage Atlas: Benchmark Map, Compounding Idea Pool,
Graveyard, Stacking DAG and Scout Iteration Log.

Every agent (Neon, Opus, Sonnet, Codex) reads this before hunting or building so:
  1. Every internal SISO benchmark has baseline -> current -> physics_ceiling -> headroom_x.
  2. Past ideas (shipped, queued, proposed) compose multiplicatively via stacks_on DAGs.
  3. Dead ends live in the graveyard with killed_reason + resurrect_if so no token is
     ever burned rediscovering or re-proposing a falsified idea.

Privacy wall: aggregate metrics, repo/file paths, PR/SHA receipts, and short sanitized
titles only. Never stores prompts, messages, transcripts, credentials, or client data.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import os
import re
from pathlib import Path
from typing import Any

SCHEMA = "siso-leverage/1"

DOMAINS = (
    "ci-speed",
    "test-mutation",
    "token-burn",
    "code-discovery",
    "workflow-shortcuts",
    "compute-cost",
    "cohesion-reliability",
    "machine-health",
    "outcomes",  # the first non-meta domain: product results (outcomes.jsonl); ranks first in its band
)
OUTCOME_FIELDS = ("cash_in", "users_reached", "proposals_sent")

DIRECTIONS = ("lower_is_better", "higher_is_better")
IDEA_STATUSES = ("proposed", "queued", "benchmarking", "shipped", "graveyard")
EFFORTS = ("S", "M", "L")

# An idea may carry an explicit unknown estimate instead of an invented forecast:
#   "est_multiplier_x": null, "estimate_status": "unmeasured"
# Such ideas are listed in their own section and never enter a numeric ranking, ROI score,
# or stacked (A x B x C) product -- they are neither treated as 1.0 nor dropped.
ESTIMATE_UNMEASURED = "unmeasured"
ESTIMATE_STATUSES = (ESTIMATE_UNMEASURED,)

_EFFORT_NUM = {"S": 1.0, "M": 2.5, "L": 4.0}

_FORBIDDEN_KEYS = frozenset({
    "messages", "message", "transcript", "transcripts", "payload_json", "raw_payload",
    "raw_prompt", "prompt", "prompts", "credentials", "api_key", "secret", "token",
    "t3_payload", "t3_messages",
})

_STOP_WORDS = frozenset(
    "the and for with that this from into onto are was were has have had add fix use new make "
    "update using via per our your its not but all any can will just when than then over under "
    "only into each more less most must should could would does did been being run runs".split()
)


class LeverageError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def default_root() -> Path:
    env = os.environ.get("SISO_LEVERAGE_DIR")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parents[2] / "leverage"


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tokens(text: str) -> set[str]:
    return {
        t for t in re.findall(r"[a-z0-9]{3,}", str(text or "").lower())
        if t not in _STOP_WORDS
    }


def _check_privacy(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k).lower() in _FORBIDDEN_KEYS:
                raise LeverageError(f"{where}: forbidden privacy key '{k}'")
            _check_privacy(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _check_privacy(item, f"{where}[{idx}]")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    rows = []
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        s = raw.strip()
        if not s:
            continue
        try:
            obj = json.loads(s)
        except ValueError as exc:
            raise LeverageError(f"{path.name}:{lineno}: invalid JSON ({exc})") from exc
        if not isinstance(obj, dict):
            raise LeverageError(f"{path.name}:{lineno}: expected JSON object")
        _check_privacy(obj, f"{path.name}:{lineno}")
        rows.append(obj)
    return rows


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    text = "".join(json.dumps(r, sort_keys=False) + "\n" for r in rows)
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def load_atlas(root: Path | str | None = None) -> dict[str, Any]:
    r = Path(root) if root else default_root()
    return {
        "root": r,
        "benchmarks": _read_jsonl(r / "benchmarks.jsonl"),
        "ideas": _read_jsonl(r / "ideas.jsonl"),
        "scouts": _read_jsonl(r / "scouts.jsonl"),
    }


def last_full_month(today: dt.date | None = None) -> str:
    return ((today or dt.date.today()).replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")


def outcome_table(month: str | None = None, root: Path | str | None = None) -> dict[str, Any]:
    """Outcome record (outcomes.jsonl): one row per product per month; each cell is {value, evidence}; cash_in in USD.

    A cell is complete only with a numeric value and evidence not starting "unknown". The default month is the
    last full calendar month: cash and reach close when a month ends, so an open month is never demanded.
    """
    rows = _read_jsonl((Path(root) if root else default_root()) / "outcomes.jsonl")
    month = month or last_full_month()
    out = []
    for product in dict.fromkeys(x.get("product") for x in rows):
        row = next((x for x in rows if x.get("product") == product and x.get("month") == month), {})
        cells = {f: row.get(f) if isinstance(row.get(f), dict) else {} for f in OUTCOME_FIELDS}
        missing = [f for f, c in cells.items() if not _finite(c.get("value"))
                   or not str(c.get("evidence") or "").strip() or str(c["evidence"]).lower().startswith("unknown")]
        out.append({"product": product, "cells": cells, "missing": missing})
    complete = sum(1 for o in out if not o["missing"])
    return {"schema": SCHEMA + "/outcomes", "status": "ok" if out and complete == len(out) else "incomplete",
            "month": month, "products": len(out), "complete": complete, "rows": out}


def is_unmeasured(row: dict[str, Any]) -> bool:
    """True for an idea with an explicit unknown estimate and no measured result yet."""
    return (
        row.get("estimate_status") == ESTIMATE_UNMEASURED
        and row.get("est_multiplier_x") is None
        and row.get("measured_x") is None
    )


def estimate_problem(est: Any, estimate_status: Any) -> str | None:
    """Validate an (est_multiplier_x, estimate_status) pair. None means acceptable.

    Allowed: a finite numeric multiplier > 1.0 with no estimate_status, or
    est_multiplier_x null with estimate_status "unmeasured". Nothing else.
    """
    if estimate_status is not None and estimate_status not in ESTIMATE_STATUSES:
        return f"invalid estimate_status '{estimate_status}'; expected one of {', '.join(ESTIMATE_STATUSES)}"
    if est is None:
        if estimate_status == ESTIMATE_UNMEASURED:
            return None
        return ("est_multiplier_x is missing; give a numeric > 1.0 or set "
                f"est_multiplier_x null with estimate_status '{ESTIMATE_UNMEASURED}'")
    if estimate_status is not None:
        return f"estimate_status '{estimate_status}' requires est_multiplier_x null (got {est!r})"
    if isinstance(est, bool):
        return f"est_multiplier_x must be numeric (got {est!r})"
    try:
        val = float(est)
    except (TypeError, ValueError):
        return f"est_multiplier_x must be numeric (got {est!r})"
    if not math.isfinite(val):
        return f"est_multiplier_x must be finite (got {est!r})"
    if val <= 1.0:
        return (f"est_multiplier_x must be > 1.0 (got {est!r}); for an unknown use "
                f"est_multiplier_x null with estimate_status '{ESTIMATE_UNMEASURED}'")
    return None


def is_unmeasured_benchmark(bm: dict[str, Any]) -> bool:
    """True for a benchmark whose current value or physics ceiling is an explicit unknown (null + "unmeasured")."""
    return bm.get("estimate_status") == ESTIMATE_UNMEASURED and (
        bm.get("current") is None or bm.get("physics_ceiling") is None)


def _finite(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def benchmark_problem(bm: dict[str, Any]) -> str | None:
    """Validate baseline/current/physics_ceiling. None means acceptable.

    baseline must be a finite number. current and physics_ceiling must each be a finite number, or null when the
    row carries estimate_status "unmeasured" (the same explicit-unknown convention ideas use for multipliers).
    "unmeasured" on a fully numeric row is refused: the label must mean something is actually unknown.
    """
    st = bm.get("estimate_status")
    if st is not None and st not in ESTIMATE_STATUSES:
        return f"invalid estimate_status '{st}'; expected one of {', '.join(ESTIMATE_STATUSES)}"
    if not _finite(bm.get("baseline")):
        return f"non-numeric baseline ({bm.get('baseline')!r})"
    nulls = []
    for fld in ("current", "physics_ceiling"):
        v = bm.get(fld)
        if v is None:
            if st != ESTIMATE_UNMEASURED:
                return (f"non-numeric {fld} (None); give a number or set it null with estimate_status "
                        f"'{ESTIMATE_UNMEASURED}'")
            nulls.append(fld)
        elif not _finite(v):
            return f"non-numeric {fld} ({v!r})"
    if st == ESTIMATE_UNMEASURED and not nulls:
        return f"estimate_status '{ESTIMATE_UNMEASURED}' requires current or physics_ceiling null"
    return None


def _safe_ratio(num: float, den: float) -> float | None:
    if den <= 0:
        if num <= 0:
            return 1.0
        return None  # unbounded / zero-target
    return round(num / den, 2)


def benchmark_metrics(bm: dict[str, Any]) -> dict[str, Any]:
    direction = bm["direction"]
    if is_unmeasured_benchmark(bm):
        # Unknown current or ceiling: no headroom, no band ranking. achieved_x only when current is known.
        achieved = None
        if bm.get("current") is not None:
            base, cur = float(bm["baseline"]), float(bm["current"])
            achieved = _safe_ratio(base, cur) if direction == "lower_is_better" else _safe_ratio(cur, base)
        return {"achieved_x": achieved, "headroom_x": None, "at_ceiling": False, "band": "unmeasured"}
    base = float(bm["baseline"])
    cur = float(bm["current"])
    ceil = float(bm["physics_ceiling"])

    if direction == "lower_is_better":
        achieved = _safe_ratio(base, cur)
        headroom = _safe_ratio(cur, ceil)
        at_ceiling = cur <= ceil
    else:
        achieved = _safe_ratio(cur, base)
        headroom = _safe_ratio(ceil, cur)
        at_ceiling = cur >= ceil

    if at_ceiling:
        band = "harvested"
    elif achieved is not None and achieved >= 5.0 and (headroom is not None and headroom <= 3.0):
        band = "harvested"
    elif achieved is not None and achieved > 1.05:
        band = "partial"
    else:
        band = "untapped"

    return {
        "achieved_x": achieved,
        "headroom_x": 1.0 if at_ceiling else headroom,
        "at_ceiling": at_ceiling,
        "band": band,
    }


def _stack_chain(idea_id: str, by_id: dict[str, dict[str, Any]]) -> tuple[list[str], float, bool]:
    """Return (ordered ancestor->self chain, product multiplier, all_measured).

    Unmeasured links are left out of the product; see stack_chain_detail for which ones.
    """
    order, prod, all_measured, _ = stack_chain_detail(idea_id, by_id)
    return order, prod, all_measured


def stack_chain_detail(
    idea_id: str, by_id: dict[str, dict[str, Any]]
) -> tuple[list[str], float, bool, list[str]]:
    """Return (chain, product over numeric links, all_measured, unmeasured links excluded from product)."""
    visited: set[str] = set()
    order: list[str] = []

    def dfs(curr: str, path: set[str]) -> None:
        if curr in path:
            raise LeverageError(f"stacks_on cycle detected involving {curr}")
        if curr in visited:
            return
        row = by_id.get(curr)
        if not row:
            return
        path.add(curr)
        for parent in row.get("stacks_on") or []:
            dfs(parent, path)
        path.remove(curr)
        visited.add(curr)
        order.append(curr)

    dfs(idea_id, set())
    target_bm = (by_id.get(idea_id) or {}).get("target_benchmark")
    prod = 1.0
    all_measured = True
    unmeasured: list[str] = []
    for iid in order:
        row = by_id[iid]
        if row.get("status") == "graveyard":
            continue
        # Only multiply multipliers acting on the same target benchmark (dimensional honesty);
        # cross-benchmark ancestors stay in stack_chain as prerequisite enablers.
        if target_bm and row.get("target_benchmark") != target_bm:
            continue
        if is_unmeasured(row):
            # Unknown is not 1.0: keep it out of the product and report it explicitly.
            all_measured = False
            unmeasured.append(iid)
            continue
        m = row.get("measured_x")
        if m is not None and float(m) > 0:
            prod *= float(m)
        else:
            all_measured = False
            est = row.get("est_multiplier_x")
            if est is not None and float(est) > 0:
                prod *= float(est)
    return order, round(prod, 2), all_measured, unmeasured


def benchmark_map(domain: str | None = None, root: Path | str | None = None) -> dict[str, Any]:
    atlas = load_atlas(root)
    ideas = atlas["ideas"]
    by_id = {i["id"]: i for i in ideas}

    rows = []
    for bm in atlas["benchmarks"]:
        if domain and bm.get("domain") != domain:
            continue
        m = benchmark_metrics(bm)
        linked = [i for i in ideas if i.get("target_benchmark") == bm["id"]]
        shipped = [i["id"] for i in linked if i.get("status") == "shipped"]
        active = [i["id"] for i in linked if i.get("status") in ("proposed", "queued", "benchmarking")]
        killed = [i["id"] for i in linked if i.get("status") == "graveyard"]
        max_stack = 1.0
        for iid in active + shipped:
            if is_unmeasured(by_id[iid]):
                continue
            _, comb, _ = _stack_chain(iid, by_id)
            if comb > max_stack:
                max_stack = comb
        entry = dict(bm)
        entry.update(m)
        entry["shipped_ideas"] = shipped
        entry["active_ideas"] = active
        entry["graveyard_ideas"] = killed
        entry["max_stack_x"] = round(max_stack, 2)
        rows.append(entry)

    def sort_key(r: dict[str, Any]):
        band_rank = {"untapped": 0, "partial": 1, "harvested": 2, "unmeasured": 3}[r["band"]]
        hr = r["headroom_x"]
        hr_score = 1e9 if hr is None else float(hr)
        return (band_rank, r["domain"] != "outcomes", -hr_score, r["id"])

    rows.sort(key=sort_key)
    summary = {
        "total": len(rows),
        "untapped": sum(1 for r in rows if r["band"] == "untapped"),
        "partial": sum(1 for r in rows if r["band"] == "partial"),
        "harvested": sum(1 for r in rows if r["band"] == "harvested"),
        "unmeasured": sum(1 for r in rows if r["band"] == "unmeasured"),
    }
    return {"schema": SCHEMA + "/map", "status": "ok", "summary": summary, "benchmarks": rows}


def idea_pool(
    domain: str | None = None,
    status: str | None = None,
    limit: int = 50,
    root: Path | str | None = None,
) -> dict[str, Any]:
    atlas = load_atlas(root)
    ideas = atlas["ideas"]
    by_id = {i["id"]: i for i in ideas}
    out = []
    for idea in ideas:
        if domain and idea.get("domain") != domain:
            continue
        if status and idea.get("status") != status:
            continue
        chain, comb, all_measured, unmeasured_links = stack_chain_detail(idea["id"], by_id)
        row = dict(idea)
        row["stack_chain"] = chain
        if is_unmeasured(idea):
            # No number exists, so none is invented: no combined_x, no ROI, no rank.
            row["combined_x"] = None
            row["combined_tag"] = "UNMEASURED"
            row["roi_score"] = None
        else:
            row["combined_x"] = comb
            row["combined_tag"] = "MEASURED" if all_measured else "ESTIMATED"
            effort_val = _EFFORT_NUM.get(str(idea.get("effort") or "M"), 2.5)
            row["roi_score"] = round(math.log2(max(comb, 1.0) + 1.0) * 30.0 / effort_val, 2)
            if unmeasured_links:
                row["unmeasured_in_chain"] = unmeasured_links
        out.append(row)

    status_order = {"benchmarking": 0, "queued": 1, "proposed": 2, "shipped": 3, "graveyard": 4}
    out.sort(key=lambda r: (
        status_order.get(r.get("status", "proposed"), 9),
        r["combined_x"] is None,
        -(r["combined_x"] or 0.0),
        r["id"],
    ))
    counts = {s: sum(1 for i in ideas if i.get("status") == s) for s in IDEA_STATUSES}
    res: dict[str, Any] = {
        "schema": SCHEMA + "/pool",
        "status": "ok",
        "counts": counts,
        "returned": min(len(out), limit),
        "ideas": out[:limit],
    }
    unmeasured_ids = [r["id"] for r in out if r["combined_tag"] == "UNMEASURED"]
    if unmeasured_ids:
        res["unmeasured"] = {"count": len(unmeasured_ids), "ids": unmeasured_ids,
                             "note": "est_multiplier_x unknown; excluded from ranking, ROI and stacked products"}
    return res


def check_graveyard(
    query: str = "",
    domain: str | None = None,
    threshold: float = 0.28,
    root: Path | str | None = None,
) -> dict[str, Any]:
    atlas = load_atlas(root)
    dead = [i for i in atlas["ideas"] if i.get("status") == "graveyard"]
    if domain:
        dead = [i for i in dead if i.get("domain") == domain]
    if not query.strip():
        return {"schema": SCHEMA + "/graveyard", "status": "ok", "blocked": False, "count": len(dead), "matches": dead}

    qtoks = _tokens(query)
    matches = []
    for row in dead:
        rtoks = _tokens(" ".join([
            str(row.get("title") or ""),
            str(row.get("mechanism") or ""),
            str(row.get("killed_reason") or ""),
        ]))
        if not qtoks or not rtoks:
            continue
        inter = qtoks & rtoks
        jaccard = len(inter) / len(qtoks | rtoks)
        overlap = len(inter) / min(len(qtoks), len(rtoks))
        score = round(max(jaccard, overlap * 0.7), 3)
        if len(inter) >= 2 and score >= threshold:
            m = dict(row)
            m["match_score"] = score
            m["shared_terms"] = sorted(inter)
            matches.append(m)
    matches.sort(key=lambda r: (-r["match_score"], r["id"]))
    return {
        "schema": SCHEMA + "/graveyard",
        "status": "ok",
        "query": query,
        "blocked": bool(matches),
        "count": len(matches),
        "matches": matches,
    }


def next_actions(limit: int = 8, root: Path | str | None = None) -> dict[str, Any]:
    bmap = benchmark_map(root=root)["benchmarks"]
    pool = idea_pool(limit=200, root=root)["ideas"]
    atlas = load_atlas(root)
    scouts = atlas["scouts"]

    untapped = [
        {
            "id": b["id"],
            "title": b["title"],
            "domain": b["domain"],
            "current": f"{b['current']} {b['unit']}",
            "physics_ceiling": f"{b['physics_ceiling']} {b['unit']}",
            "headroom_x": b["headroom_x"],
            "active_ideas": len(b["active_ideas"]),
        }
        for b in bmap
        if b["band"] in ("untapped", "partial")
    ][:limit]
    unmeasured_bms = [
        {"id": b["id"], "title": b["title"], "domain": b["domain"],
         "current": None if b.get("current") is None else f"{b['current']} {b['unit']}",
         "physics_ceiling": None if b.get("physics_ceiling") is None else f"{b['physics_ceiling']} {b['unit']}",
         "estimate_status": ESTIMATE_UNMEASURED}
        for b in bmap if b["band"] == "unmeasured"
    ][:limit]

    actionable = [
        {
            "id": i["id"],
            "title": i["title"],
            "domain": i["domain"],
            "status": i["status"],
            "target_benchmark": i["target_benchmark"],
            "effort": i.get("effort"),
            "est_multiplier_x": i.get("est_multiplier_x"),
            "stack_chain": i["stack_chain"],
            "combined_x": i["combined_x"],
            "roi_score": i["roi_score"],
        }
        for i in pool
        if i.get("status") in ("queued", "proposed", "benchmarking") and i["combined_tag"] != "UNMEASURED"
    ]
    actionable.sort(key=lambda r: (-r["roi_score"], -r["combined_x"], r["id"]))

    unmeasured = [
        {
            "id": i["id"],
            "title": i["title"],
            "domain": i["domain"],
            "status": i["status"],
            "target_benchmark": i["target_benchmark"],
            "effort": i.get("effort"),
            "estimate_status": i.get("estimate_status"),
            "stack_chain": i["stack_chain"],
            "falsifier": i.get("falsifier") or None,
            "consumer_check_cmd": i.get("consumer_check_cmd") or None,
        }
        for i in pool
        if i.get("status") in ("queued", "proposed", "benchmarking") and i["combined_tag"] == "UNMEASURED"
    ]

    last_by_domain: dict[str, dict[str, Any]] = {}
    for s in scouts:
        dom = s.get("domain")
        if dom and (dom not in last_by_domain or str(s.get("at", "")) > str(last_by_domain[dom].get("at", ""))):
            last_by_domain[dom] = s
    scout_queue = []
    for dom in DOMAINS:
        active_cnt = sum(1 for i in pool if i.get("domain") == dom and i.get("status") in ("proposed", "queued", "benchmarking"))
        dom_bms = [b for b in bmap if b.get("domain") == dom and b["band"] != "harvested"]
        last = last_by_domain.get(dom)
        scout_queue.append({
            "domain": dom,
            "unharvested_benchmarks": len(dom_bms),
            "active_ideas": active_cnt,
            "last_scouted_at": last.get("at") if last else None,
            "last_scout_model": last.get("model") if last else None,
            "needs_scout": (last is None) or (active_cnt == 0 and len(dom_bms) > 0),
        })
    scout_queue.sort(key=lambda r: (not r["needs_scout"], -r["unharvested_benchmarks"], r["active_ideas"], r["domain"]))

    res: dict[str, Any] = {
        "schema": SCHEMA + "/next",
        "status": "ok",
        "untapped_benchmarks": untapped,
        "top_stackable_ideas": actionable[:limit],
        "scout_iteration_queue": scout_queue,
    }
    if unmeasured:
        res["unmeasured_ideas"] = unmeasured[:limit]
        res["unmeasured_total"] = len(unmeasured)
    if unmeasured_bms:
        res["unmeasured_benchmarks"] = unmeasured_bms
    return res


def _next_idea_id(ideas: list[dict[str, Any]]) -> str:
    nums = []
    for i in ideas:
        m = re.fullmatch(r"IDEA-(\d+)", str(i.get("id") or ""))
        if m:
            nums.append(int(m.group(1)))
    return f"IDEA-{(max(nums) + 1) if nums else 1:03d}"


def propose_idea(
    *,
    title: str,
    domain: str,
    target_benchmark: str,
    mechanism: str,
    est_multiplier_x: float | None,
    effort: str = "M",
    scout: str = "manual",
    stacks_on: list[str] | None = None,
    repo: str = "siso-omarchy",
    paths: list[str] | None = None,
    evidence: str = "",
    boundary_risk: str = "",
    status: str = "proposed",
    idea_id: str | None = None,
    resurrect_reason: str | None = None,
    estimate_status: str | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    if domain not in DOMAINS:
        raise LeverageError(f"invalid domain '{domain}'; expected one of {', '.join(DOMAINS)}")
    if effort not in EFFORTS:
        raise LeverageError(f"invalid effort '{effort}'; expected one of {', '.join(EFFORTS)}")
    if status not in ("proposed", "queued", "benchmarking"):
        raise LeverageError(f"propose_idea cannot create status '{status}'; use promote_idea or kill_idea")
    est_problem = estimate_problem(est_multiplier_x, estimate_status)
    if est_problem:
        raise LeverageError(est_problem)

    atlas = load_atlas(root)
    r = atlas["root"]
    bm_ids = {b["id"] for b in atlas["benchmarks"]}
    if target_benchmark not in bm_ids:
        raise LeverageError(f"unknown target_benchmark '{target_benchmark}'")

    ideas = atlas["ideas"]
    by_id = {i["id"]: i for i in ideas}
    iid = idea_id or _next_idea_id(ideas)
    if iid in by_id:
        raise LeverageError(f"idea id '{iid}' already exists", 409)

    # Check graveyard collision unless explicitly resurrected
    gv = check_graveyard(f"{title} {mechanism}", root=r)
    if gv["blocked"] and not resurrect_reason:
        hit = gv["matches"][0]
        raise LeverageError(
            f"blocked by graveyard {hit['id']} ({hit['title']}): {hit['killed_reason']}. "
            f"Resurrect condition: {hit.get('resurrect_if') or 'none'}. Pass resurrect_reason to override.",
            409,
        )

    # Check duplicate active title
    new_toks = _tokens(title)
    for existing in ideas:
        if existing.get("status") == "graveyard":
            continue
        etoks = _tokens(existing.get("title") or "")
        if new_toks and etoks and len(new_toks & etoks) / len(new_toks | etoks) >= 0.72:
            raise LeverageError(f"duplicate of existing idea {existing['id']}: {existing['title']}", 409)

    stacks = [str(s) for s in (stacks_on or []) if str(s).strip()]
    for s in stacks:
        if s not in by_id:
            raise LeverageError(f"stacks_on references unknown idea '{s}'")
        if by_id[s].get("status") == "graveyard":
            raise LeverageError(f"cannot stack on graveyard idea '{s}'")

    entry: dict[str, Any] = {
        "id": iid,
        "title": title.strip(),
        "domain": domain,
        "target_benchmark": target_benchmark,
        "status": status,
        "scout": scout.strip(),
        "created_at": _now_iso(),
        "repo": repo,
        "paths": paths or ["*"],
        "mechanism": mechanism.strip(),
        "est_multiplier_x": None if est_multiplier_x is None else round(float(est_multiplier_x), 2),
    }
    if est_multiplier_x is None:
        entry["estimate_status"] = ESTIMATE_UNMEASURED
    entry |= {
        "effort": effort,
        "stacks_on": stacks,
        "evidence": evidence.strip(),
        "boundary_risk": boundary_risk.strip(),
    }
    if resurrect_reason:
        entry["resurrect_reason"] = resurrect_reason.strip()

    _check_privacy(entry, iid)
    ideas.append(entry)
    _write_jsonl(r / "ideas.jsonl", ideas)
    return {"status": "ok", "idea": entry}


def promote_idea(
    *,
    idea_id: str,
    measured_before: float,
    measured_after: float,
    receipt: str,
    note: str = "",
    update_benchmark: bool = True,
    root: Path | str | None = None,
) -> dict[str, Any]:
    if not str(receipt or "").strip():
        raise LeverageError("promote_idea requires a non-empty proof receipt (PR URL, SHA, or bench file)")
    atlas = load_atlas(root)
    r = atlas["root"]
    ideas = atlas["ideas"]
    bms = atlas["benchmarks"]
    idea = next((i for i in ideas if i["id"] == idea_id), None)
    if not idea:
        raise LeverageError(f"unknown idea '{idea_id}'", 404)
    if idea.get("status") == "graveyard":
        raise LeverageError(f"cannot promote graveyard idea '{idea_id}'", 409)

    bm = next((b for b in bms if b["id"] == idea["target_benchmark"]), None)
    if not bm:
        raise LeverageError(f"target benchmark '{idea['target_benchmark']}' missing")

    before = float(measured_before)
    after = float(measured_after)
    if bm["direction"] == "lower_is_better":
        if after >= before:
            raise LeverageError(f"ratchet refused: {after} is not lower than {before} for lower_is_better benchmark")
        measured_x = _safe_ratio(before, after) or round(before - after, 2)
    else:
        if after <= before:
            raise LeverageError(f"ratchet refused: {after} is not higher than {before} for higher_is_better benchmark")
        measured_x = _safe_ratio(after, before) or round(after - before, 2)

    idea["status"] = "shipped"
    idea["measured_before"] = before
    idea["measured_after"] = after
    idea["measured_x"] = measured_x
    idea["receipt"] = receipt.strip()
    idea["shipped_at"] = _now_iso()
    if note:
        idea["note"] = note.strip()

    if update_benchmark:
        cur = None if bm.get("current") is None else float(bm["current"])
        improved = cur is None or ((after < cur) if bm["direction"] == "lower_is_better" else (after > cur))
        if improved:
            bm["current"] = after
            bm["current_receipt"] = receipt.strip()
            bm["updated_at"] = _now_iso()

    _write_jsonl(r / "ideas.jsonl", ideas)
    _write_jsonl(r / "benchmarks.jsonl", bms)
    return {"status": "ok", "idea": idea, "benchmark": bm}


def kill_idea(
    *,
    idea_id: str | None = None,
    title: str = "",
    domain: str = "",
    target_benchmark: str = "",
    mechanism: str = "",
    killed_reason: str,
    resurrect_if: str,
    scout: str = "manual",
    root: Path | str | None = None,
) -> dict[str, Any]:
    if not str(killed_reason or "").strip() or not str(resurrect_if or "").strip():
        raise LeverageError("kill_idea requires both killed_reason and resurrect_if")
    atlas = load_atlas(root)
    r = atlas["root"]
    ideas = atlas["ideas"]

    if idea_id:
        existing = next((i for i in ideas if i["id"] == idea_id), None)
        if not existing:
            raise LeverageError(f"unknown idea '{idea_id}'", 404)
        existing["status"] = "graveyard"
        existing["killed_reason"] = killed_reason.strip()
        existing["resurrect_if"] = resurrect_if.strip()
        existing["killed_at"] = _now_iso()
        _write_jsonl(r / "ideas.jsonl", ideas)
        return {"status": "ok", "graveyard_entry": existing}

    if domain not in DOMAINS:
        raise LeverageError(f"invalid domain '{domain}'")
    if not title.strip():
        raise LeverageError("title is required when adding a new graveyard entry")
    entry = {
        "id": _next_idea_id(ideas),
        "title": title.strip(),
        "domain": domain,
        "target_benchmark": target_benchmark or "",
        "status": "graveyard",
        "scout": scout.strip(),
        "created_at": _now_iso(),
        "killed_at": _now_iso(),
        "mechanism": mechanism.strip() or title.strip(),
        "killed_reason": killed_reason.strip(),
        "resurrect_if": resurrect_if.strip(),
    }
    _check_privacy(entry, entry["id"])
    ideas.append(entry)
    _write_jsonl(r / "ideas.jsonl", ideas)
    return {"status": "ok", "graveyard_entry": entry}


def record_scout(
    *,
    model: str,
    domain: str,
    ideas_added: list[str],
    graveyard_added: list[str] | None = None,
    benchmarks_added: list[str] | None = None,
    summary: str = "",
    root: Path | str | None = None,
) -> dict[str, Any]:
    if domain not in DOMAINS:
        raise LeverageError(f"invalid domain '{domain}'")
    atlas = load_atlas(root)
    r = atlas["root"]
    scouts = atlas["scouts"]
    entry = {
        "id": f"SCOUT-{len(scouts) + 1:03d}",
        "at": _now_iso(),
        "model": model.strip(),
        "domain": domain,
        "ideas_added": list(ideas_added),
        "graveyard_added": list(graveyard_added or []),
        "benchmarks_added": list(benchmarks_added or []),
        "summary": summary.strip(),
    }
    _check_privacy(entry, entry["id"])
    scouts.append(entry)
    _write_jsonl(r / "scouts.jsonl", scouts)
    return {"status": "ok", "scout": entry}


def _md_cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def _md_code(text: Any) -> str:
    if not text:
        return "—"
    return "`" + _md_cell(text).replace("`", "'") + "`"


def render_atlas(root: Path | str | None = None) -> str:
    bmap = benchmark_map(root=root)
    pool = idea_pool(limit=500, root=root)
    scouts = load_atlas(root)["scouts"]

    def fmt_x(val: float | None) -> str:
        return "∞" if val is None else f"{val:g}×"

    def fmt_v(val: Any, unit: str) -> str:
        return "unmeasured" if val is None else f"{val} {unit}"

    lines = [
        "# SISO Ecosystem Leverage Atlas",
        "",
        "> Auto-generated by `siso-leverage render`. Do not hand-edit — update `leverage/benchmarks.jsonl`, `leverage/ideas.jsonl`, or `leverage/scouts.jsonl` via `siso-leverage`.",
        "",
        f"**Benchmarks:** {bmap['summary']['total']} total · "
        f"{bmap['summary']['untapped']} untapped · {bmap['summary']['partial']} partial · {bmap['summary']['harvested']} harvested"
        + (f" · {bmap['summary']['unmeasured']} unmeasured" if bmap['summary']['unmeasured'] else "") + "  ",
        f"**Ideas:** {pool['counts']['shipped']} shipped · {pool['counts']['benchmarking']} benchmarking · "
        f"{pool['counts']['queued']} queued · {pool['counts']['proposed']} proposed · {pool['counts']['graveyard']} graveyard  ",
        f"**Scout Passes:** {len(scouts)}",
        "",
        "## 1. Benchmark Map (Sorted by Untapped Headroom)",
        "",
        "| ID | Domain | Benchmark | Baseline | Current | Ceiling | Achieved | Headroom | Band | Shipped | Active |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for b in bmap["benchmarks"]:
        um = b["band"] == "unmeasured"
        lines.append(
            f"| `{b['id']}` | `{b['domain']}` | {_md_cell(b['title'])} | {b['baseline']} {b['unit']} | "
            f"{fmt_v(b['current'], b['unit'])} | {fmt_v(b['physics_ceiling'], b['unit'])} | "
            f"{'—' if um and b['achieved_x'] is None else fmt_x(b['achieved_x'])} | "
            f"**{'unmeasured' if um else fmt_x(b['headroom_x'])}** | `{b['band']}` | "
            f"{', '.join(b['shipped_ideas']) or '—'} | {', '.join(b['active_ideas']) or '—'} |"
        )

    lines += [
        "",
        "## 2. Active Idea Pool & Compounding Stack Chains",
        "",
        "| ID | Status | Domain | Target | Idea | Solo | Stacked (`A×B×C`) | Effort | Stack Chain |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for i in pool["ideas"]:
        if i["status"] not in ("benchmarking", "queued", "proposed") or i["combined_tag"] == "UNMEASURED":
            continue
        chain = " → ".join(i["stack_chain"])
        lines.append(
            f"| `{i['id']}` | `{i['status']}` | `{i['domain']}` | `{i['target_benchmark']}` | "
            f"{i['title']} | {i.get('est_multiplier_x', '?')}× | **{i['combined_x']}×** ({i['combined_tag']}) | "
            f"`{i.get('effort', '?')}` | `{chain}` |"
        )

    unmeasured = [i for i in pool["ideas"]
                  if i["status"] in ("benchmarking", "queued", "proposed") and i["combined_tag"] == "UNMEASURED"]
    if unmeasured:
        lines += [
            "",
            "## 2a. Unmeasured Ideas (No Forecast — Excluded From Ranking & Stacking)",
            "",
            "| ID | Status | Domain | Target | Idea | Estimate | Effort | Falsifier | Consumer Check |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for i in unmeasured:
            lines.append(
                f"| `{i['id']}` | `{i['status']}` | `{i['domain']}` | `{i['target_benchmark']}` | "
                f"{_md_cell(i['title'])} | unmeasured | `{i.get('effort', '?')}` | "
                f"{_md_cell(i.get('falsifier') or '—')} | {_md_code(i.get('consumer_check_cmd'))} |"
            )

    lines += [
        "",
        "## 3. Shipped Innovations (Verified Receipts)",
        "",
        "| ID | Domain | Target | Idea | Measured | Receipt |",
        "|---|---|---|---|---|---|",
    ]
    for i in pool["ideas"]:
        if i["status"] != "shipped":
            continue
        lines.append(
            f"| `{i['id']}` | `{i['domain']}` | `{i['target_benchmark']}` | {i['title']} | "
            f"{i.get('measured_before')} → {i.get('measured_after')} (**{i.get('measured_x')}×**) | {i.get('receipt')} |"
        )

    lines += [
        "",
        "## 4. Graveyard (Do Not Re-Propose Without Resurrect Condition)",
        "",
        "| ID | Domain | Dead Idea | Why It Died | Resurrect Only If |",
        "|---|---|---|---|---|",
    ]
    for i in pool["ideas"]:
        if i["status"] != "graveyard":
            continue
        lines.append(
            f"| `{i['id']}` | `{i['domain']}` | {i['title']} | {i.get('killed_reason')} | {i.get('resurrect_if')} |"
        )

    lines += [
        "",
        "## 5. Multi-Vendor Scout Iteration Log",
        "",
        "| ID | At | Model | Domain | Ideas Added | Graveyard Added | Summary |",
        "|---|---|---|---|---|---|---|",
    ]
    for s in scouts:
        lines.append(
            f"| `{s['id']}` | `{s['at']}` | `{s['model']}` | `{s['domain']}` | "
            f"{', '.join(s.get('ideas_added') or []) or '—'} | {', '.join(s.get('graveyard_added') or []) or '—'} | {s.get('summary', '')} |"
        )

    return "\n".join(lines) + "\n"


def validate_atlas(root: Path | str | None = None, check_rendered: bool = True) -> dict[str, Any]:
    atlas = load_atlas(root)
    r = atlas["root"]
    errors: list[str] = []

    bm_ids: set[str] = set()
    for b in atlas["benchmarks"]:
        bid = b.get("id")
        if not bid or bid in bm_ids:
            errors.append(f"duplicate or missing benchmark id: {bid}")
        bm_ids.add(str(bid))
        if b.get("domain") not in DOMAINS:
            errors.append(f"{bid}: invalid domain {b.get('domain')}")
        if b.get("direction") not in DIRECTIONS:
            errors.append(f"{bid}: invalid direction {b.get('direction')}")
        for fld in ("title", "unit", "baseline", "current", "physics_ceiling", "evidence"):
            if fld not in b:
                errors.append(f"{bid}: missing field '{fld}'")
        if all(f in b for f in ("baseline", "current", "physics_ceiling")):
            prob = benchmark_problem(b)
            if prob:
                errors.append(f"{bid}: {prob}")

    ideas = atlas["ideas"]
    by_id: dict[str, dict[str, Any]] = {}
    for i in ideas:
        iid = i.get("id")
        if not iid or iid in by_id:
            errors.append(f"duplicate or missing idea id: {iid}")
        by_id[str(iid)] = i
        if i.get("domain") not in DOMAINS:
            errors.append(f"{iid}: invalid domain {i.get('domain')}")
        st = i.get("status")
        if st not in IDEA_STATUSES:
            errors.append(f"{iid}: invalid status {st}")
        tb = i.get("target_benchmark")
        if st != "graveyard" and tb not in bm_ids:
            errors.append(f"{iid}: unknown target_benchmark '{tb}'")
        if st != "graveyard":
            est_problem = estimate_problem(i.get("est_multiplier_x"), i.get("estimate_status"))
            if est_problem:
                errors.append(f"{iid}: {est_problem}")
        if st == "shipped":
            for fld in ("receipt", "measured_before", "measured_after", "measured_x"):
                if i.get(fld) in (None, ""):
                    errors.append(f"{iid}: shipped idea missing '{fld}'")
        if st == "graveyard":
            for fld in ("killed_reason", "resurrect_if"):
                if not str(i.get(fld) or "").strip():
                    errors.append(f"{iid}: graveyard entry missing '{fld}'")

    for i in ideas:
        for parent in i.get("stacks_on") or []:
            if parent not in by_id:
                errors.append(f"{i['id']}: stacks_on unknown '{parent}'")
            elif by_id[parent].get("status") == "graveyard":
                errors.append(f"{i['id']}: cannot stack on graveyard '{parent}'")
        try:
            _stack_chain(i["id"], by_id)
        except LeverageError as exc:
            errors.append(str(exc))
        except (TypeError, ValueError) as exc:
            errors.append(f"{i['id']}: non-numeric multiplier in stack chain ({exc})")

    if check_rendered:
        atlas_md = r / "ATLAS.md"
        expected = render_atlas(r)
        if not atlas_md.is_file() or atlas_md.read_text(encoding="utf-8") != expected:
            errors.append("leverage/ATLAS.md is out of date; run `siso-leverage render`")

    return {
        "schema": SCHEMA + "/check",
        "status": "ok" if not errors else "error",
        "benchmarks": len(atlas["benchmarks"]),
        "ideas": len(ideas),
        "scouts": len(atlas["scouts"]),
        "errors": errors,
    }
