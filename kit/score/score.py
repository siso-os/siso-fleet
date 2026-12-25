#!/usr/bin/env python3
"""Daily SISO scorecard: Opus reads new SISO prompts, saves each batch, renders one plain HTML page."""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import hashlib
import html
import json
import math
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from control_plane.overlay import load_overlay_json  # noqa: E402

HOME = Path.home()
STATE_DIR = HOME / ".local/state/siso-learn"
PROMPT_PATH = Path(__file__).resolve().with_name("prompt.md")
# Whose messages these are: {"owner": NAME, "prompt_sha256": HASH of the filled-in prompt the calibration below was run on}.
PRIVATE = load_overlay_json("factory/overlay/kit-score.json", {})
DEFAULT_LABELS = STATE_DIR / "labels.jsonl"
DEFAULT_PROMPTS = HOME / "SISO_Workspace/_data/intent/intent.jsonl"
DEFAULT_HISTORY = HOME / "SISO_Workspace/_data/agent-history"
DEFAULT_MEAS = HOME / "SISO_Workspace/_data/scratch/factory-board/measurements.json"
DEFAULT_RELEASES = HOME / "Projects/siso-os/factory/releases.json"

MODEL, BATCH_SIZE, WINDOW, MIN_PROMPTS = "claude-opus-5-6", 40, 250, 100
PROMPT_CALIBRATION = {
    "sha256": "bc5211706d190c67b44ef50036e8c2ff163ae116bd1a80a8f8ed57266ad73a8a",
    "self_agree_pct": 95.3,
    "three_class_agree_pct": 93.4,
    "shipped_path_agree_pct": 93.6,
}
GROUP_LABELS = {
    "stalled_slow_waiting": "Slow or stalled work",
    "bad_ui_taste_or_non_native": "Broken or off-brand UI",
    "asked_instead_of_acting": "Asked instead of just doing it",
    "wrong_machine_seat_browser": "Wrong machine, seat, or browser",
    "underambitious_or_stopped_early": "Stopped early or did half the job",
    "infra_disk_ci_ram_regression": "Laptop load, crashes, disk, or slow CI",
    "claimed_done_or_wrong_facts": "Claimed done when broken, or wrong facts",
    "wasted_tokens_compute_or_money": "Wasted compute, tokens, or money",
    "dumb_guards_hooks_caps": "Hooks, guards, or caps got in the way",
    "output_long_unclear_jargon": "Reply too long or hard to read",
    "forgot_scope_or_overreached": "Ignored instructions or touched the wrong thing",
    "missed_existing_work_or_context": "Missed existing work or lost context",
    "wrong_model_or_bad_delegation": "Wrong model or misconfigured helper",
}
GROUPS = tuple(GROUP_LABELS)
B_GROUPS = frozenset({"stalled_slow_waiting", "infra_disk_ci_ram_regression", "dumb_guards_hooks_caps"})
TREND_TEXT = {
    "better": "better than before",
    "worse": "worse than before",
    "flat": "about the same as before",
    "baseline": "first reading",
    "not enough prompts": "not enough messages yet",
    "not counted today": "not counted today",
}
SECRET_RE = re.compile(
    r"(sk-[\w-]{16,}|gh[pousr]_[\w]{16,}|AIza[\w-]{20,}|Bearer\s+[\w.-]{16,}|[\w.%+-]+@[\w.-]+\.[A-Za-z]{2,})",
    re.IGNORECASE,
)
GH_ISSUE_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+)\b")
CASE_ID_RE = re.compile(r"\bcs-[A-Za-z0-9_-]+\b", re.IGNORECASE)
CHAT_NAME = PRIVATE.get("owner") or "Owner"  # as the headings of the saved chats have it
OWNER_RE = re.compile(
    rf"(?m)^## (\d\d:\d\d)Z · {re.escape(CHAT_NAME)}[^\n]*\n\s*<!-- prompt -->\n(.*?)\n<!-- /prompt -->", re.DOTALL
)
COMMAND_RE = re.compile(r"/[a-z][\w:-]*")
TAIL_RE = re.compile(r"(?m)^### (\d\d:\d\dZ) · Agent · .*\n(.*?)(?=\n## |\Z)", re.DOTALL)

CSS = """:root{--bg:#f6f7f9;--card:#fff;--soft:#f1f3f6;--fg:#111827;--muted:#525866;--bd:#e2e6ed;--good:#15803d;--good-bg:#ecfdf3;--bad:#b91c1c;--bad-bg:#fef2f2;--neutral-bg:#eef1f6}
@media(prefers-color-scheme:dark){:root{--bg:#0d1016;--card:#151922;--soft:#1c222e;--fg:#f3f5f8;--muted:#9aa3b2;--bd:#273041;--good:#4ade80;--good-bg:#10291b;--bad:#f87171;--bad-bg:#2d1417;--neutral-bg:#202736}}
*{box-sizing:border-box}body{margin:0;padding:24px 16px;font:15px/1.5 system-ui,-apple-system,sans-serif;background:var(--bg);color:var(--fg)}
main{max-width:920px;margin:0 auto;display:grid;gap:16px}.row{display:grid;gap:16px;grid-template-columns:repeat(2,minmax(0,1fr))}
@media(max-width:640px){body{padding:14px 12px}.row{grid-template-columns:1fr}}
.card{background:var(--card);border:1px solid var(--bd);border-radius:14px;padding:18px 20px}
.eyebrow{color:var(--muted);font-size:13px;font-weight:500}.hero{display:flex;flex-wrap:wrap;align-items:baseline;gap:10px 14px;margin:6px 0 4px}
.big{font-size:38px;line-height:1.1;font-weight:750;letter-spacing:-0.02em}.range{font-size:18px;color:var(--muted);font-weight:500}
.pill{display:inline-block;padding:4px 11px;border-radius:999px;font-size:13px;font-weight:600;background:var(--neutral-bg);color:var(--fg)}
.pill.better{background:var(--good-bg);color:var(--good)}.pill.worse{background:var(--bad-bg);color:var(--bad)}
.split{display:grid;gap:10px;grid-template-columns:repeat(2,minmax(0,1fr));margin-top:14px}
@media(max-width:520px){.split{grid-template-columns:1fr}}
.box{background:var(--soft);border-radius:10px;padding:12px 14px}.box-num{font-size:22px;font-weight:700;margin:2px 0}
.muted{color:var(--muted);font-size:13px}h2{margin:0 0 10px;font-size:16px;font-weight:700}
ol{margin:0;padding:0;list-style:none;display:grid;gap:10px}li{background:var(--soft);border-radius:10px;padding:12px 14px}
.li-head{display:flex;justify-content:space-between;gap:10px;align-items:baseline;font-weight:650}.count{color:var(--muted);font-size:13px;white-space:nowrap;flex-shrink:0}
.li-sub{margin-top:3px;color:var(--muted);font-size:14px}code{font-size:12px;padding:1px 6px;border-radius:6px;background:var(--card);border:1px solid var(--bd)}"""


def clean_summary(text: str, limit: int = 100) -> str:
    cleaned = SECRET_RE.sub("[REDACTED]", CASE_ID_RE.sub("", (text or "").strip()))
    return re.sub(r"\s+", " ", cleaned)[:limit].strip().strip("\"'")


def extract_github_issue(text: str) -> str:
    m = GH_ISSUE_RE.search(CASE_ID_RE.sub("", text or ""))
    return m.group(1) if m else ""


def prompt_sha256() -> str:
    return hashlib.sha256(PROMPT_PATH.read_bytes()).hexdigest()


def prompt_text() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").replace("{owner}", PRIVATE.get("owner") or "the owner")


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text("utf-8", "replace").splitlines() if path.is_file() else ():
        try:
            if line.strip():
                rows.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return rows


def load_prior_tails(history_dir: Path, tids: set[str]) -> dict[str, list[tuple[str, str]]]:
    tails: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
    for fp in sorted((history_dir / "index").glob("*.jsonl")) if tids else ():
        for row in read_jsonl(fp):
            tid, dpath = str(row.get("thread") or ""), history_dir / str(row.get("path") or "")
            if tid not in tids or not dpath.is_dir():
                continue
            for md in sorted(dpath.glob("????-??-??.md")):
                for m in TAIL_RE.finditer(md.read_text("utf-8", "replace")):
                    lines = [s for ln in m.group(2).splitlines() if (s := ln.strip()) and s[0] not in ">`#"]
                    if lines:
                        tails[tid].append((f"{md.stem}T{m.group(1)}", "\n".join(lines[-4:])[-400:]))
    return {tid: sorted(turns) for tid, turns in tails.items()}


def mini_prompts(history_dir: Path) -> list[dict]:
    """The owner's messages in the Mac mini's chats. `source` holds the laptop's only; agent-history keeps both, but not the
    chats of a client whose data stays home."""
    out = []
    for row in read_jsonl(history_dir / "index" / "mini.jsonl"):
        folder = history_dir / str(row.get("path") or "-")
        for md in sorted(folder.glob("????-??-??.md")):
            for n, m in enumerate(OWNER_RE.finditer(md.read_text("utf-8", "replace"))):
                at = f"{md.stem}T{m.group(1)}:00.{n:03}Z-mini-{str(row.get('thread'))[-8:]}"  # stored to the minute: make it its own
                out.append({"at": at, "thread": row.get("thread"), "text": m.group(2)})
    return out


def read_new_prompts(source: Path, labels: list[dict], history_dir: Path) -> list[dict]:
    """What the owner typed since the last label, on each machine by its own clock: one can be hours behind the other.
    The same words sent to several agents on one day are one message, and a command such as /compact is none."""
    out = []
    for mini, rows in ((False, read_jsonl(source)), (True, mini_prompts(history_dir))):
        since = max((str(r.get("ts") or "") for r in labels if ("-mini-" in str(r.get("ts"))) == mini), default="")
        for ev in rows:
            at, text = str(ev.get("at") or ""), str(ev.get("text") or "").strip()
            if at and text and at > since and not COMMAND_RE.fullmatch(text):
                out.append({"at": at, "day": at[:10], "thread": str(ev.get("thread") or ""), "text": text})
    last = {(r["day"], r["text"]): r for r in sorted(out, key=lambda r: r["at"])}  # the last copy: no earlier one is owed after it
    return sorted(last.values(), key=lambda r: r["at"])


def _call_opus(items: list[dict], runner=subprocess.run) -> list[dict]:
    prompt_body = (
        prompt_text()
        + "\n\nValid groups (when bucket is A or B):\n"
        + json.dumps(list(GROUPS))
        + "\n\nItems to classify:\n"
        + json.dumps(items, ensure_ascii=False)
    )
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    cmd = ["claude", "-p", "--model", MODEL, "--tools", "", "--no-session-persistence"]
    res = runner(cmd, input=prompt_body, capture_output=True, text=True, timeout=240, env=env)
    m = re.search(r"\[.*\]", res.stdout.strip(), re.DOTALL) if res.returncode == 0 else None
    if not m:
        raise RuntimeError(f"claude failed (rc={res.returncode})")
    by_id = {int(x["id"]): x for x in json.loads(m.group(0)) if isinstance(x, dict) and "id" in x}
    if len(by_id) != len(items):
        raise RuntimeError(f"id mismatch: {len(by_id)}/{len(items)}")
    out = []
    for it in items:
        raw = by_id[it["id"]]
        bkt = str(raw.get("bucket") or "none").strip()
        if bkt not in ("A", "B"):
            out.append({"bucket": "none", "group": None, "summary": ""})
            continue
        grp = str(raw.get("group") or "").strip()
        if grp not in GROUP_LABELS:
            raise ValueError(f"unknown group: {grp!r}")
        out.append(
            {
                "bucket": "B" if grp in B_GROUPS else "A",
                "group": grp,
                "summary": clean_summary(str(raw.get("summary") or "")),
            }
        )
    return out


def label_new_prompts(
    source: Path, labels_path: Path, history_dir: Path = DEFAULT_HISTORY, runner=subprocess.run
) -> tuple[int, bool]:
    """Label new SISO prompts via Opus, saving after each batch. Returns (added, any_failed)."""
    new_rows = read_new_prompts(source, read_jsonl(labels_path), history_dir)
    if not new_rows:
        return 0, False
    tails = load_prior_tails(history_dir, {r["thread"] for r in new_rows if r["thread"]})
    added = 0
    for i in range(0, len(new_rows), BATCH_SIZE):
        chunk = new_rows[i : i + BATCH_SIZE]
        items = []
        for idx, r in enumerate(chunk, 1):
            it = {"id": idx, "text": clean_summary(r["text"], 650)}
            p_min = r["at"][:16] + "Z"
            tl = next((t for ts_r, t in reversed(tails.get(r["thread"], ())) if ts_r <= p_min), "")
            if tl:
                it["prior_reply_tail"] = clean_summary(tl, 400)
            items.append(it)
        try:
            preds = _call_opus(items, runner=runner)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            return added, True
        labels_path.parent.mkdir(parents=True, exist_ok=True)
        with labels_path.open("a", encoding="utf-8") as fh:
            for r, p in zip(chunk, preds):
                row = {"ts": r["at"], "day": r["day"], **p, "github_issue": extract_github_issue(r["text"])}
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        added += len(chunk)
    return added, False


def _window_stats(rows: list[dict]) -> dict:
    n = len(rows)
    a_cnt = sum(r.get("bucket") == "A" for r in rows)
    b_cnt = sum(r.get("bucket") == "B" for r in rows)
    corr = [r for r in rows if r.get("bucket") in ("A", "B")]
    p = len(corr) / n if n else 0.0
    counts = collections.Counter(r.get("group") or "other" for r in corr)
    top3 = []
    for grp, cnt in counts.most_common(3):
        gr = [r for r in reversed(corr) if r.get("group") == grp]
        ex = clean_summary(next((r["summary"] for r in gr if r.get("summary")), GROUP_LABELS.get(grp, grp)))
        iss = extract_github_issue(next((r["github_issue"] for r in gr if r.get("github_issue")), ""))
        top3.append(
            {
                "group": grp,
                "label": GROUP_LABELS.get(grp, grp),
                "count": cnt,
                "summary": ex,
                "github_issue": iss,
            }
        )
    return {
        "prompts": n,
        "corrections": len(corr),
        "rate": round(100 * p, 1) if n else None,
        "band": round(196 * math.sqrt(p * (1 - p) / n), 1) if n else 0.0,
        "a_count": a_cnt,
        "a_rate": round(100 * a_cnt / n, 1) if n else None,
        "b_count": b_cnt,
        "b_rate": round(100 * b_cnt / n, 1) if n else None,
        "by_group": dict(counts),
        "top3": top3,
    }


def record_load(load_path: Path = STATE_DIR / "load-history.jsonl") -> dict:
    ts = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec = {"ts": ts, "load1": round(os.getloadavg()[0], 2), "cores": os.cpu_count() or 1}
    load_path.parent.mkdir(parents=True, exist_ok=True)
    with load_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    return rec


def read_merge_to_live(meas_path: Path = DEFAULT_MEAS, rel_path: Path = DEFAULT_RELEASES) -> dict:
    houses: dict = {}
    for path, nested in ((meas_path, True), (rel_path, False)):
        if not houses and path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                data = raw["files"]["factory/releases.json"]["data"] if nested else raw
                houses = data.get("houses") or {}
            except (OSError, ValueError, KeyError, TypeError):
                pass
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(days=14)).strftime("%Y-%m-%d")
    info = houses.get("SISO") or {}
    live = [v for v in (info.get("live") or {}).values() if isinstance(v, dict) and "hours" in v]
    mins = [float(v["hours"]) * 60 for v in live if str(v.get("merged", ""))[:10] >= cutoff]
    mins = mins or [float(v["hours"]) * 60 for v in live]
    return {
        "siso_median_min": round(statistics.median(mins), 1) if mins else None,
        "siso_merged": len(info.get("not_live_yet") or []),
    }


def summarize(
    rows: list[dict], failed: bool = False, load_path: Path = STATE_DIR / "load-history.jsonl"
) -> dict:
    ordered = sorted(rows, key=lambda r: str(r.get("ts") or ""))
    cur = _window_stats(ordered[-WINDOW:])
    prev = _window_stats(ordered[-2 * WINDOW : -WINDOW]) if len(ordered) > WINDOW else _window_stats([])
    delta = diff_band = None
    if failed:
        verdict = "not counted today"
    elif cur["prompts"] < MIN_PROMPTS:
        verdict = "not enough prompts"
    elif prev["prompts"] >= MIN_PROMPTS and cur["rate"] is not None and prev["rate"] is not None:
        p1, p0 = cur["rate"] / 100, prev["rate"] / 100
        se = math.sqrt(p1 * (1 - p1) / cur["prompts"] + p0 * (1 - p0) / prev["prompts"])
        diff_band, delta = round(196 * se, 1), round(cur["rate"] - prev["rate"], 1)
        verdict = "better" if delta < -diff_band else ("worse" if delta > diff_band else "flat")
    else:
        verdict = "baseline"
    vals = [float(r["load1"]) for r in read_jsonl(load_path)[-168:] if "load1" in r]
    load = {
        "now": round(os.getloadavg()[0], 2),
        "cores": os.cpu_count() or 1,
        "samples": len(vals),
        "median": round(statistics.median(vals), 2) if vals else None,
        "peak": round(max(vals), 2) if vals else None,
    }
    return {
        "updated_at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "verdict": verdict,
        "delta_pp": delta,
        "diff_band": diff_band,
        "last_250": cur,
        "prev_250": prev,
        "load": load,
        "merge_to_live": read_merge_to_live(),
    }


def _fmt_mins(mins: float | None) -> str:
    if mins is None:
        return "No data yet"
    return f"{mins / 60:.1f} hrs" if mins >= 90 else f"{round(mins)} min"


def _split_round(total: float, a_val: float, b_val: float) -> tuple[int, int, int]:
    tot = round(total)
    a_r, b_r = int(a_val), int(b_val)
    while a_r + b_r < tot:
        if (a_val - a_r) >= (b_val - b_r):
            a_r += 1
        else:
            b_r += 1
    return tot, a_r, b_r


def render_html(doc: dict) -> str:
    cur, prev, v, ld, mtl = (
        doc["last_250"],
        doc["prev_250"],
        doc["verdict"],
        doc["load"],
        doc["merge_to_live"],
    )
    badge = TREND_TEXT.get(v, v)
    date_str = doc["updated_at"][:10]
    if v in ("not counted today", "not enough prompts") or cur["rate"] is None:
        hero = f'<div class="big">{html.escape(badge)}</div>'
        pill = ""
        sub = (
            f"{cur['prompts']} messages recorded so far (need {MIN_PROMPTS})"
            if v == "not enough prompts"
            else "Yesterday's run could not finish."
        )
        a_r = b_r = "—"
    else:
        tot, a_i, b_i = _split_round(cur["rate"], cur["a_rate"], cur["b_rate"])
        hero = f'<div class="big">{tot} in 100</div><span class="range">± {round(cur["band"])}</span>'
        pill = f'<span class="pill {v}">{html.escape(badge)}</span>'
        a_r, b_r = f"{a_i} in 100", f"{b_i} in 100"
        if doc.get("diff_band") is not None and prev.get("rate") is not None:
            sub = f"Was {round(prev['rate'])} in 100 before · needs more than ±{round(doc['diff_band'])} to count as a real change"
        else:
            sub = f"Based on your last {cur['prompts']} messages"
    items = []
    for p in cur["top3"]:
        tag = f" <code>{html.escape(p['github_issue'])}</code>" if p.get("github_issue") else ""
        items.append(
            f'<li><div class="li-head"><span>{html.escape(p["label"])}</span><span class="count">{p["count"]} times</span></div>'
            f'<div class="li-sub">{html.escape(p["summary"])}{tag}</div></li>'
        )
    probs = "".join(items) or '<li><div class="li-sub">None recorded yet.</div></li>'
    ld_sub = f"on {ld['cores']} cores"
    if ld["samples"]:
        ld_sub += f" · typical {ld['median']}, peak {ld['peak']} over the last week"
    waiting = (
        f"{mtl['siso_merged']} merged, waiting to ship"
        if mtl["siso_merged"]
        else "nothing waiting to ship"
    )
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>SISO Daily Score</title><style>{CSS}</style></head><body><main>
<section class="card">
  <div class="eyebrow">How often you had to correct an agent · last {cur["prompts"]} messages · {date_str}</div>
  <div class="hero">{hero}{pill}</div>
  <div class="muted">{html.escape(sub)}</div>
  <div class="split">
    <div class="box"><div class="eyebrow">Agent got it wrong</div><div class="box-num">{a_r}</div><div class="muted">{cur["a_count"]} messages</div></div>
    <div class="box"><div class="eyebrow">Our setup got in the way</div><div class="box-num">{b_r}</div><div class="muted">{cur["b_count"]} messages</div></div>
  </div>
</section>
<section class="card"><h2>Top 3 complaints</h2><ol>{probs}</ol></section>
<div class="row">
  <section class="card"><div class="eyebrow">Laptop load</div><div class="big">{ld["now"]}</div><div class="muted">{html.escape(ld_sub)}</div></section>
  <section class="card"><div class="eyebrow">Time from merge to live</div><div class="big">{_fmt_mins(mtl["siso_median_min"])}</div><div class="muted">typical over the last two weeks · {html.escape(waiting)}</div></section>
</div>
</main></body></html>
"""


def morning_line(_day: str | None = None, run: bool = True, labels_path: Path = DEFAULT_LABELS) -> str:
    _, failed = label_new_prompts(DEFAULT_PROMPTS, labels_path) if run else (0, False)
    doc = summarize(read_jsonl(labels_path), failed=failed)
    cur, v = doc["last_250"], doc["verdict"]
    if failed:
        return "- **Corrections:** not counted today (the check failed to run)."
    if v == "not enough prompts" or cur["rate"] is None:
        return f"- **Corrections:** not enough messages yet ({cur['prompts']} so far; need {MIN_PROMPTS})."
    tot, a_i, b_i = _split_round(cur["rate"], cur["a_rate"], cur["b_rate"])
    top_raw = cur["top3"][0]["label"] if cur["top3"] else "none"
    top = top_raw[0].lower() + top_raw[1:] if top_raw and not top_raw.startswith(("UI", "CI")) else top_raw
    return (
        f"- **Corrections:** you had to correct an agent in {tot} of every 100 messages "
        f"({TREND_TEXT[v]}). {a_i} were the agent's mistake, "
        f"{b_i} were our own setup getting in the way. Biggest cause: {top}."
    )


def main(argv: list[str] | None = None, runner=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description="Daily SISO scorecard (Opus reads every new SISO prompt).")
    ap.add_argument("--record-load", action="store_true")
    ap.add_argument("--no-classify", action="store_true")
    ap.add_argument("--labels", type=Path, default=DEFAULT_LABELS)
    ap.add_argument("--prompts", type=Path, default=DEFAULT_PROMPTS)
    ap.add_argument("--history-dir", type=Path, default=DEFAULT_HISTORY)
    ap.add_argument("--json", dest="json_out", type=Path, default=STATE_DIR / "score.json")
    ap.add_argument("--html", dest="html_out", type=Path, default=STATE_DIR / "index.html")
    ap.add_argument("--load-file", type=Path, default=STATE_DIR / "load-history.jsonl")
    args = ap.parse_args(argv)
    if args.record_load:
        rec = record_load(args.load_file)
        print(f"load recorded: {rec['ts']} load1={rec['load1']} cores={rec['cores']}")
        return 0
    added, failed = (
        (0, False)
        if args.no_classify
        else label_new_prompts(args.prompts, args.labels, args.history_dir, runner)
    )
    if failed:
        print("not counted today")
        return 1
    doc = summarize(read_jsonl(args.labels), load_path=args.load_file)
    for out_path, body in (
        (args.json_out, json.dumps(doc, indent=2) + "\n"),
        (args.html_out, render_html(doc)),
    ):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(body, encoding="utf-8")
    c = doc["last_250"]
    print(f"added={added} verdict={doc['verdict']} rate={c['rate']} n={c['prompts']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
