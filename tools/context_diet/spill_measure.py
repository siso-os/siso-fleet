"""siso-spill measure: what Rule C + siso-spill would have done to recorded command shapes. NUMBERS ONLY.

  siso-spill measure [--claude DIR_OR_FILE ...] [--codex DIR_OR_FILE ...] [--days N] [--cap N] [--json]

Defaults: Claude session JSONL under ~/.claude/projects and ~/.config/claude-*/projects; Codex rollouts under
~/.codex/sessions; files modified in the last 14 days.

For every recorded shell command (Claude `Bash` tool_use, Codex nested `CommandExecution`) it applies the REAL router
predicate (router.spill_target) and the REAL renderer (spill.render_fh, in memory, nothing stored) to the recorded
output, and sums:
  bytes_before / bytes_after       what the agent saw vs what it would have seen
  reread_tok_before / _after       ESTIMATE: ceil(bytes / bytes_per_token) x residency, where residency is the number
                                   of later model requests that re-read the output before the next compaction
                                   (Claude 4 B/token assumed; Codex 6 B/token calibrated in the 13 Dec wave)
  refetch proxy (Claude only)      Claude Code's own >30k spill writes `<persisted-output>` with a saved-file path;
                                   how many of those paths a later tool call names. The closest observable stand-in
                                   for how often an agent fetches the rest of a capped output. It is a PROXY.

Codex caveat: `aggregated_output` is what the nested command printed. In code mode the model sees only what the JS
script returns, so Codex numbers are an UPPER BOUND on context exposure.
Privacy: reads transcripts in place, read-only. Emits only counts, byte sums and the router's program-label enum. Never
prints, stores or returns command text, output text, paths or arguments.
"""
from __future__ import annotations

import glob
import io
import json
import math
import os
import re
import sys
import time

from context_diet import router, spill

BPT = {"claude": 4.0, "codex": 6.0}
PERSISTED = re.compile(r"Full output saved to: (\S+)")


def _files(args, days):
    cutoff = time.time() - days * 86400
    for a in args:
        if os.path.isdir(a):
            for root, _, fs in os.walk(a):
                for fn in fs:
                    p = os.path.join(root, fn)
                    if fn.endswith(".jsonl") and os.path.getmtime(p) >= cutoff:
                        yield p
        elif a.endswith(".jsonl") and os.path.isfile(a):
            yield a


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for x in content:
            if isinstance(x, dict) and isinstance(x.get("text"), str):
                out.append(x["text"])
            elif isinstance(x, str):
                out.append(x)
        return "".join(out)
    return ""


def after_bytes(data: bytes, ok: bool, label, cap: int) -> int:
    """Bytes the agent would see after Rule C: unchanged unless read-only, successful and over the cap."""
    if not label or not ok or len(data) <= cap:
        return len(data)
    return len(spill.render_fh(io.BytesIO(data), len(data), cap, "0" * 16, label))


CAP = [spill.DEFAULT_CAP]


def _rec(label, ok, text, cap):
    """One record, numbers only: the output bytes are measured and dropped here, never kept."""
    data = text.encode("utf-8", "replace") if isinstance(text, str) else b""
    return {"label": label, "ok": ok, "b": len(data), "a": after_bytes(data, ok, label, cap), "res": 0}


def claude_records(path):
    """Yield dicts per Bash result: label, ok, before, residency counter (a mutable list)."""
    cmds, names, recs, open_recs, seen = {}, {}, [], [], set()
    persisted, later_inputs = [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") == "system" and o.get("subtype") == "compact_boundary":
                open_recs = []
                continue
            m = o.get("message")
            if not isinstance(m, dict):
                continue
            if o.get("type") == "assistant":
                for c in m.get("content") or []:
                    if isinstance(c, dict) and c.get("type") == "tool_use":
                        names[c.get("id")] = c.get("name")
                        inp = c.get("input") if isinstance(c.get("input"), dict) else {}
                        if c.get("name") == "Bash":
                            cmds[c.get("id")] = inp
                        if persisted:
                            later_inputs.append(json.dumps(inp))
                mid = m.get("id")
                if mid and mid not in seen:
                    seen.add(mid)
                    for r in open_recs:
                        r["res"] += 1
            elif o.get("type") == "user" and isinstance(m.get("content"), list):
                for c in m["content"]:
                    if not (isinstance(c, dict) and c.get("type") == "tool_result"):
                        continue
                    text = _text(c.get("content"))
                    pm = PERSISTED.search(text) if "<persisted-output>" in text else None
                    if pm:
                        persisted.append((len(later_inputs), pm.group(1)))
                    inp = cmds.get(c.get("tool_use_id"))
                    if inp is None:
                        continue
                    label = None if inp.get("run_in_background") else router.spill_target(inp.get("command"))
                    r = _rec(label, not c.get("is_error"), text, CAP[0])
                    recs.append(r)
                    open_recs.append(r)
    refetched = sum(1 for i, p in persisted if any(p in s or os.path.basename(p) in s for s in later_inputs[i:]))
    return recs, len(persisted), refetched


def codex_records(path):
    recs, open_recs = [], []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            # Cheap pre-filter: only three record kinds matter, so most lines are never parsed.
            if '"CommandExecution"' not in line and '"token_count"' not in line and '"compacted"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") == "compacted":
                open_recs = []
                continue
            p = o.get("payload")
            if not isinstance(p, dict):
                continue
            if o.get("type") == "event_msg" and p.get("type") == "token_count":
                lu = (p.get("info") or {}).get("last_token_usage") or {}
                if lu.get("input_tokens"):
                    for r in open_recs:
                        r["res"] += 1
            elif o.get("type") == "event_msg" and p.get("type") == "item_completed":
                it = p.get("item") or {}
                if it.get("type") != "CommandExecution":
                    continue
                cmd = it.get("command")
                script = cmd[2] if isinstance(cmd, list) and len(cmd) == 3 and cmd[1] in ("-lc", "-c") else cmd
                r = _rec(router.spill_target(script) if isinstance(script, str) else None, it.get("exit_code") == 0,
                         it.get("aggregated_output") or "", CAP[0])
                recs.append(r)
                open_recs.append(r)
    return recs, 0, 0


def summarize(kind, recs, sessions, persisted, refetched, cap):
    bpt = BPT[kind]
    s = {"sessions": sessions, "commands": len(recs), "read_only_eligible": 0, "eligible_over_cap": 0,
         "spilled": 0, "kept_full_because_failed": 0, "bytes_before": 0, "bytes_after": 0,
         "reread_tok_before": 0, "reread_tok_after": 0, "by_label": {}}
    for r in recs:
        b, a = r["b"], r["a"]
        tb, ta = math.ceil(b / bpt) * r["res"], math.ceil(a / bpt) * r["res"]
        s["bytes_before"] += b
        s["bytes_after"] += a
        s["reread_tok_before"] += tb
        s["reread_tok_after"] += ta
        if r["label"]:
            s["read_only_eligible"] += 1
            if b > cap:
                s["eligible_over_cap"] += 1
                if r["ok"]:
                    s["spilled"] += 1
                else:
                    s["kept_full_because_failed"] += 1
            lab = s["by_label"].setdefault(r["label"], {"calls": 0, "spilled": 0, "bytes_before": 0, "bytes_after": 0})
            lab["calls"] += 1
            lab["spilled"] += int(a != b)
            lab["bytes_before"] += b
            lab["bytes_after"] += a
    n = max(1, s["commands"])
    s["eligible_pct"] = round(100 * s["read_only_eligible"] / n, 1)
    s["spilled_pct_of_commands"] = round(100 * s["spilled"] / n, 2)
    s["bytes_saved_pct"] = round(100 * (1 - s["bytes_after"] / max(1, s["bytes_before"])), 1)
    s["reread_saved_pct"] = round(100 * (1 - s["reread_tok_after"] / max(1, s["reread_tok_before"])), 1)
    s["bytes_per_token"] = bpt
    s["token_note"] = "ESTIMATE" + (" (assumed)" if kind == "claude" else " (calibrated 13 Dec)")
    if kind == "claude":
        s["native_spills"] = persisted
        s["native_spills_refetched"] = refetched
        s["refetch_proxy_rate"] = round(refetched / persisted, 3) if persisted else None
    else:
        s["refetch_proxy_rate"] = None
        s["upper_bound_note"] = "nested command output; the model sees only what the code-mode script returns"
    s["by_label"] = dict(sorted(s["by_label"].items(), key=lambda kv: -kv[1]["bytes_before"]))
    return s


def default_dirs():
    home = os.path.expanduser("~")
    claude = [os.path.join(home, ".claude", "projects")] + sorted(glob.glob(os.path.join(home, ".config", "claude-*",
                                                                                         "projects")))
    return [d for d in claude if os.path.isdir(d)], [d for d in [os.path.join(home, ".codex", "sessions")]
                                                     if os.path.isdir(d)]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    claude, codex, days, cap, as_json, cur = [], [], 14.0, spill.DEFAULT_CAP, False, None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--claude", "--codex"):
            cur = claude if a == "--claude" else codex
        elif a == "--days":
            days = float(argv[i + 1]); i += 1
        elif a == "--cap":
            cap = int(argv[i + 1]); i += 1
        elif a == "--json":
            as_json = True
        elif a.startswith("-"):
            print(f"siso-spill measure: unknown option {a}", file=sys.stderr)
            return 2
        elif cur is not None:
            cur.append(a)
        else:
            print("siso-spill measure: give paths after --claude or --codex", file=sys.stderr)
            return 2
        i += 1
    if not claude and not codex:
        claude, codex = default_dirs()
    CAP[0] = cap
    res = {"schema": "siso-spill-measure/1", "cap": cap, "days": days}
    for kind, paths, fn in (("claude", claude, claude_records), ("codex", codex, codex_records)):
        if not paths:
            continue
        recs, sessions, persisted, refetched = [], 0, 0, 0
        for p in _files(paths, days):
            try:
                r, pn, rf = fn(p)
            except OSError:
                continue
            if r or pn:
                sessions += 1
            recs += r
            persisted += pn
            refetched += rf
        res[kind] = summarize(kind, recs, sessions, persisted, refetched, cap)
    if as_json:
        print(json.dumps(res, separators=(",", ":")))
        return 0
    for kind in ("claude", "codex"):
        s = res.get(kind)
        if not s:
            continue
        print(f"{kind}: {s['commands']:,} commands in {s['sessions']} sessions; read-only {s['read_only_eligible']:,} "
              f"({s['eligible_pct']}%); spilled {s['spilled']:,}; failures kept full {s['kept_full_because_failed']}")
        print(f"  bytes {s['bytes_before']:,} -> {s['bytes_after']:,} (-{s['bytes_saved_pct']}%); re-read tokens "
              f"{s['reread_tok_before']:,} -> {s['reread_tok_after']:,} (-{s['reread_saved_pct']}%, {s['token_note']})")
        if kind == "claude":
            print(f"  re-fetch proxy: {s['native_spills_refetched']}/{s['native_spills']} native spills re-read "
                  f"= {s['refetch_proxy_rate']}")
    return 0
