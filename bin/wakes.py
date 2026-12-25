#!/usr/bin/env python3
"""Classify what starts each turn in an agent thread and measure what each kind costs.

Usage: python3 -I wakes.py [--lead SESSION-ID ...] [--now ISO] DIR [DIR ...]
Prints a markdown report (counts and class names only, no message text).

  --lead ID   count only the transcripts of these sessions (a file DIR/<ID>*.jsonl; an id may be a prefix). A lead's
              project folder also holds every delegate child's transcript, so without --lead a "lead" number counts
              its children too (review-v1-opus finding 3: 35% of the lead's tokens were 29 child threads). Repeatable.
  --now ISO   end the 72 h window here instead of the clock (tests).

Two kinds are never the owner though they reach the thread as user text: a T3 update notice ("T3 switch done", "stopped",
"rolled back", "FAILED", "gave up", "not started", "T3 SISO build ready", "T3 SISO update stopped") and a zero-wake ping
("[Machine check", and the prefixes in the overlay's `zero_wake`), with or without the
"[T3 Code: this message came through T3 Code's tools ...]" line T3 puts before them.
Moved from _data/scratch/2026-12-05-agent-os/wakes.py into siso-os bin/ for Agent OS v1 sprint 1 (INV-05).
"""
import datetime as dt
import glob
import json
import os
import re
import statistics
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

HOURS = 72
OWNER = fleet_overlay.load("fleet_overlay").get("owner", "owner").lower()
KINDS = ["machine", "zero-wake", "t3-update", "delegate-result", "agent-message", "helper-notification",
         "hook-retry", "scheduled", "compaction", OWNER]
T3_UPDATE = ("T3 switch done", "T3 SISO build ready", "T3 SISO update stopped", "T3 switch stopped",
             "T3 switch rolled back", "T3 switch FAILED", "T3 switch gave up", "T3 switch not started")
# Zero-wake pings: the machine check, and the client desk's "a client is waiting" ping (review-v2-neon finding 6).
ZERO_WAKE = ("[Machine check", *fleet_overlay.load("wakes").get("zero_wake", ()))
TOOL_NOTE = re.compile(r"^\[T3 Code: this message came through T3 Code's tools[^\]]*\]\s*")


def args(argv):
    leads, dirs, when, bad = [], [], None, []
    it = iter(argv)
    for a in it:
        flag, eq, val = a.partition("=")
        if flag in ("--lead", "--now"):
            val = val if eq else next(it, "")
            if not val:
                bad.append(flag)
            elif flag == "--lead":
                leads.append(val)
            else:
                when = val
        elif os.path.isdir(a):
            dirs.append(a)
        else:
            bad.append(a)
    return leads, dirs, when, bad


leads, dirs, when, bad = args(sys.argv[1:])
if not dirs or bad:
    print("usage: wakes.py [--lead SESSION-ID ...] [--now ISO] DIR [DIR ...]"
          + (f"  (not a folder or option: {' '.join(bad)})" if bad else ""), file=sys.stderr)
    sys.exit(2)

now = (dt.datetime.fromisoformat(when.replace("Z", "+00:00")) if when else dt.datetime.now(dt.timezone.utc))
win_start = now - dt.timedelta(hours=HOURS)


def parse_ts(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(it.get("text", "") for it in content
                         if isinstance(it, dict) and it.get("type") == "text")
    return ""


def has_tool_result(content):
    return isinstance(content, list) and any(
        isinstance(it, dict) and it.get("type") == "tool_result" for it in content)


def classify(t):
    s = t.lstrip()
    if "[Machine: keep-check" in t:
        return "machine"
    bare = TOOL_NOTE.sub("", s, count=1)   # T3 puts its "came through T3 Code's tools" line before a tool's message
    if bare.startswith(ZERO_WAKE):
        return "zero-wake"
    if bare.startswith(T3_UPDATE):
        return "t3-update"
    if s.startswith("Delegated task node:"):
        return "delegate-result"
    if "sent this message, not the user" in t:
        return "agent-message"
    if "<task-notification>" in t:
        return "helper-notification"
    if "Stop hook feedback" in t or "hook blocking error" in t:
        return "hook-retry"
    if re.search(r"scheduled (task|run)", t, re.I):
        return "scheduled"
    if s.startswith("This session is being continued"):
        return "compaction"
    return OWNER


turns = []          # one dict per turn start, in time order
calls = {}          # message.id -> (turn index or -1, model, usage); last line wins
seen_uuid = set()
files = lines_in = 0
matched = defaultdict(list)   # --lead id -> session files it matched


def wanted(path):
    if not leads:
        return True
    name = os.path.basename(path)
    hit = [lid for lid in leads if name.startswith(lid)]
    for lid in hit:
        matched[lid].append(name[:-len(".jsonl")])
    return bool(hit)


for d in dirs:
    for path in sorted(glob.glob(os.path.join(d, "*.jsonl"))):
        if not wanted(path):
            continue
        files += 1
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    o = json.loads(line)
                except ValueError:
                    continue
                if o.get("isSidechain"):
                    continue
                ts = parse_ts(o.get("timestamp"))
                if ts is None or ts < win_start or ts > now:
                    continue
                lines_in += 1
                typ = o.get("type")
                msg = o.get("message") or {}
                if typ == "user":
                    c = msg.get("content")
                    if has_tool_result(c):
                        continue
                    uid = o.get("uuid")
                    if uid:
                        if uid in seen_uuid:
                            continue
                        seen_uuid.add(uid)
                    t = text_of(c)
                    rec = {"kind": classify(t), "down": "Now down" in t,
                           "up": "Back up" in t, "name": None}
                    if rec["kind"] == "machine":
                        m = re.search(r"keep-check\s*:\s*([^\]\n]{1,60})", t)
                        rec["name"] = m.group(1).strip() if m else "(unnamed)"
                    turns.append(rec)
                elif typ == "assistant":
                    mid = msg.get("id")
                    usage = msg.get("usage")
                    if not mid or not usage:
                        continue
                    calls[mid] = (len(turns) - 1, msg.get("model") or "?", usage)

turn_cr = [0] * len(turns)
agg = {k: defaultdict(int) for k in KINDS}
model_agg = defaultdict(lambda: [0, 0])
unattributed = 0
for idx, model, u in calls.values():
    inp = u.get("input_tokens") or 0
    cw = u.get("cache_creation_input_tokens") or 0
    cr = u.get("cache_read_input_tokens") or 0
    out = u.get("output_tokens") or 0
    model_agg[model][0] += 1
    model_agg[model][1] += out
    if idx < 0:
        unattributed += 1
        continue
    kind = turns[idx]["kind"]
    a = agg[kind]
    a["calls"] += 1
    a["out"] += out
    a["inp"] += inp
    a["cw"] += cw
    a["cr"] += cr
    turn_cr[idx] += cr

tot = defaultdict(int)
rows = []
for k in KINDS:
    crs = [turn_cr[i] for i, t in enumerate(turns) if t["kind"] == k]
    a = agg[k]
    rows.append((k, len(crs), a["calls"], a["out"], a["inp"], a["cw"], a["cr"],
                 int(statistics.median(crs)) if crs else 0, max(crs) if crs else 0))
    for key in ("calls", "out", "inp", "cw", "cr"):
        tot[key] += a[key]
tot_turns = len(turns)
tot_out = tot["out"] or 1
tot_cr = tot["cr"] or 1

print("# Agent Zero wake forensics (72 h)\n")
print(f"- Window: {win_start.strftime('%Y-%m-%dT%H:%MZ')} to {now.strftime('%Y-%m-%dT%H:%MZ')}")
print(f"- Rerun: `python3 -I {os.path.abspath(sys.argv[0])} " + ''.join(f"--lead {lid} " for lid in leads)
      + (f"--now {when} " if when else "") + f"{' '.join(dirs)}`")
if leads:
    print("- Lead sessions only: " + "; ".join(f"{lid} -> {', '.join(sorted(set(matched[lid]))) or 'NO FILE'}"
                                               for lid in leads))
print(f"- Scanned {files} transcript files, {lines_in} in-window lines, {tot_turns} turn starts, "
      f"{len(calls)} unique assistant calls ({unattributed} before the first start, unattributed)")
print("- Skipped: sidechain lines, tool_result user lines, repeated message ids (last kept).\n")
print("## Per kind\n")
print("```")
hdr = (f"{'kind':<20}{'turns':>6}{'calls':>7}{'output':>10}{'fresh in':>11}"
       f"{'cache-wr':>13}{'cache-rd':>15}{'med cr/t':>12}{'max cr/t':>13}{'%out':>7}{'%cr':>7}")
print(hdr)
print("-" * len(hdr))
for k, n, c, o, i, cw, cr, med, mx in rows:
    print(f"{k:<20}{n:>6}{c:>7}{o:>10,}{i:>11,}{cw:>13,}{cr:>15,}{med:>12,}{mx:>13,}"
          f"{100 * o / tot_out:>6.1f}%{100 * cr / tot_cr:>6.1f}%")
print("-" * len(hdr))
print(f"{'TOTAL':<20}{tot_turns:>6}{tot['calls']:>7}{tot['out']:>10,}{tot['inp']:>11,}"
      f"{tot['cw']:>13,}{tot['cr']:>15,}")
print("```\n")

print("## Machine wakes: keep-check names (top 10)\n")
names = defaultdict(lambda: [0, 0, 0])   # starts, "Now down", "Back up"
for i, t in enumerate(turns):
    if t["kind"] == "machine":
        names[t["name"]][0] += 1
        names[t["name"]][1] += t["down"]
        names[t["name"]][2] += t["up"]
print("```")
print(f"{'kept thing':<60}{'starts':>8}{'Now down':>10}{'Back up':>9}")
for name, (s, dn, up) in sorted(names.items(), key=lambda kv: -kv[1][0])[:10]:
    print(f"{name:<60}{s:>8}{dn:>10}{up:>9}")
print("```\n")

print("## Per model\n")
print("```")
print(f"{'model':<36}{'calls':>8}{'output':>12}")
for m, (c, o) in sorted(model_agg.items(), key=lambda kv: -kv[1][1]):
    print(f"{m:<36}{c:>8}{o:>12,}")
print("```")
