#!/usr/bin/env python3
"""pr-cost: dollars per clean PR, per house, over the last N days. Read-only; no model call anywhere.

Usage: pr-cost.py [--days 7] [--json] [--check]
Agent OS v2 step 2 (designs/agent-os/SPEC.md section 2, the first target; review-v2-neon.md section 1 is the arithmetic).

Per house (HOUSES: a private one from the overlay; SISO = sisodias/siso and sisodias/siso-omarchy, apart and together):
  Claude dollars   the ledger's scan() of this laptop's seats over the window, at list price (ledger.py, read only),
                   split into active and retired threads. The retired list is factory/fleet.json `retired` (each
                   entry's thread and its `previous` ids, minus any thread still named in `leads` or `owners`): the
                   ledger keeps no retired list. A call is a house's by its cwd (HOUSE_ROOTS: ~/SISO_Workspace and ~/Projects
                   are SISO), else by its seat (ledger.house_of), else SISO. A house not in HOUSES is left out.
  Codex dollars    the ledger's codex_calls() over ~/.codex, with the gpt-6.2 models priced at CODEX_PROXY_RATES (PROXY).
  merged PRs       `gh pr list --state merged` live (MEASURED), and their median changed lines (additions + deletions).
  re-fixes         factory/fixed-twice.json (bin/fixed-twice.py's rule: a fix-titled PR touching a code file an earlier
                   fix touched in the 14 days before it), counted for fixes merged inside the window.
  clean PRs        merged minus re-fixes; dollars per clean PR on active Claude spend, and with active Codex added.
Every figure is tagged MEASURED or PROXY. An input that cannot be read (file missing or older than 36 h, gh failing,
ledger missing) shows UNKNOWN with its age or error, never a zero (INV-11). Not read: the Mini's transcripts, Gemini.
A call's house is its T3 project's first (read-only from T3's state), then its T3 worktree, cwd, seat; `unpriced share` is the part of the
work on providers with no dollars here.
--check exits 0 only when every house has a measured merged-PR count for each repo and a Claude spend figure; its
last line is PASS or FAIL.
"""
import argparse, sqlite3, importlib.util, json, os, statistics, subprocess, sys, time
from datetime import datetime as D, timezone
from pathlib import Path

B = os.path.dirname(os.path.abspath(__file__))
R = os.path.dirname(B)
HOME = os.path.expanduser("~")
# siso-fleet-update keeps one of these on main: live on the Mini and the worker, the checkout on the laptop.
LEDGERS = [os.path.join(HOME, p, "agents/harness/tokens/ledger.py") for p in (
    "SISO_Workspace/_data/worktrees/siso/live", "Projects/siso")]
LEDGER = next((p for p in LEDGERS if os.path.exists(p)), LEDGERS[0])
FLEET = os.path.join(R, "factory", "fleet.json")
FIXED = os.path.join(R, "factory", "fixed-twice.json")
STALE_H = 36
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

CONFIG = fleet_overlay.load("pr-cost")
OTHERS = {house: tuple(repos) for house, repos in CONFIG.get("houses", {}).items()}
HOUSES = {**OTHERS, "SISO": ("sisodias/siso", "sisodias/siso-omarchy")}
# The printed rows: label, house, repos. One repo's row of a two-repo house gets no dollars per PR (spend is per house).
ROWS = (*((house, house, repos) for house, repos in OTHERS.items()),
        ("SISO: siso", "SISO", ("sisodias/siso",)),
        ("SISO: siso-omarchy", "SISO", ("sisodias/siso-omarchy",)),
        ("SISO: both", "SISO", ("sisodias/siso", "sisodias/siso-omarchy")))
PER_PR_ROWS = {*OTHERS, "SISO: siso", "SISO: both"}
# Codex proxy rates, USD per 1M tokens: (input, cached input, cache write, output). The ledger has no gpt-6.2 price and
# puts those calls at $0 (review-v2-neon finding 2: unpriced in the ledger). Source: each is priced at its
# predecessor's OpenAI list price as the ledger's own OPENAI_RATES holds it (read 15 Nov 2026 from
# developers.openai.com/api/docs/models): gpt-6.2-astra at gpt-6-astra's, gpt-6.2-sol at gpt-6.1-sol's. PROXY.
CODEX_PROXY_RATES = {"gpt-6.2-astra": (10.0, 1.0, 12.5, 50.0), "gpt-6.2-sol": (2.0, 0.1, 2.5, 10.0)}
CODEX_PROXY_SOURCE = "gpt-6.2-astra = gpt-6-astra list, gpt-6.2-sol = gpt-6.1-sol list (ledger OPENAI_RATES, 15 Nov 2026)"
HOUSE_ROOTS = (*CONFIG.get("folders", {}).items(), ("SISO_Workspace", "SISO"), ("Projects", "SISO"))
T3_DATA = Path(HOME, ".t3/userdata")
# state.sqlite, or statev<N>.sqlite after a schema change: the newest one
T3_DB = os.environ.get("PR_COST_T3_DB") or str(max(
    [*T3_DATA.glob("state.sqlite"), *T3_DATA.glob("statev[0-9].sqlite")], default=T3_DATA / "state.sqlite"))
M, P = "MEASURED", "PROXY"


def utc(t):
    return time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(t))


def iso(s):
    return D.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def cell(v, tag):
    return {"v": v, "tag": tag}


def unknown(why):
    return {"unknown": why}


def known(*cells):
    return all(c is not None and "v" in c for c in cells)


# ---------- inputs (each returns (value, None) or (None, why)) ----------

def load_ledger(path=LEDGER):
    if not os.path.exists(path):
        return None, f"ledger missing at {path}"
    try:
        spec = importlib.util.spec_from_file_location("ledger", path)
        led = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(led)
        return led, None
    except Exception as e:
        return None, f"ledger failed to load ({type(e).__name__}: {str(e)[:120]})"


def read_spend(led, t0, t1):
    """(claude calls, codex calls, native id -> (T3 thread id, title)) from the ledger, priced; or (None, why)."""
    try:
        read, _missing = led.seat_roots()
        claude = led.scan(t0, t1, read)
        for c in claude:
            led.cost(c)
        # Price the gpt-6.2 models at the proxy rates for this run only (the ledger file is not touched).
        led.OPENAI_RATES = {**CODEX_PROXY_RATES, **led.OPENAI_RATES}
        codex = led.codex_calls(t0, t1)
        projects, why = read_projects(t0)
        return (claude, codex, led.t3_threads(), led.house_of, projects, why), None
    except Exception as e:
        return None, f"ledger scan failed ({type(e).__name__}: {str(e)[:120]})"


def project_house(root, title="", home=None):
    """The house a T3 project belongs to, from its workspace root (HOUSE_ROOTS), else its title; "" for none (scratch)."""
    home = home or HOME
    for folder, house in HOUSE_ROOTS:
        r = os.path.join(home, folder)
        if root and (root == r or root.startswith(r + "/")):
            return house
    t = title or ""
    return next((h["house"] for h in CONFIG.get("titles", [])
                 if t.startswith(tuple(h.get("starts", []))) or any(w in t for w in h.get("contains", []))), "")


def read_projects(t0, path=None):
    """T3's own record of which project each thread belongs to, strictly read-only (mode=ro), as (info, None) or (None, why).
    info: sessions {native session id: (project root, title)}, worktrees {worktree path: (root, title)}, and active
    [(root, title, driver)] for every provider thread updated since t0 (so non-Claude threads can be counted)."""
    path = path or T3_DB
    if not os.path.exists(path):
        return None, f"T3 state missing at {path}"
    try:
        c = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t0))
            sessions, active, worktrees = {}, [], {}
            for pj, driver, upd, root, title in c.execute(
                    "select pt.payload_json, pt.driver, pt.updated_at, p.workspace_root, p.title "
                    "from orchestration_v2_projection_provider_threads pt "
                    "join orchestration_v2_projection_threads t on t.thread_id = pt.thread_id "
                    "left join projection_projects p on p.project_id = t.project_id"):
                try:
                    nid = json.loads(pj)["nativeThreadRef"]["nativeId"]
                except (ValueError, KeyError, TypeError):
                    nid = None
                if nid and nid not in sessions:
                    sessions[nid] = (root, title)
                if (upd or "") >= since:
                    active.append((root, title, driver))
            for wt, root, title in c.execute(
                    "select json_extract(t.payload_json, '$.worktreePath'), p.workspace_root, p.title "
                    "from orchestration_v2_projection_threads t left join projection_projects p on p.project_id = t.project_id"):
                if wt:
                    worktrees.setdefault(wt, (root, title))
        finally:
            c.close()
        return {"sessions": sessions, "worktrees": worktrees, "active": active}, None
    except sqlite3.Error as e:
        return None, f"T3 state unreadable ({type(e).__name__}: {str(e)[:100]})"


def read_json(path, now, stale_h=STALE_H, dated=True):
    """(data, age in hours) or (None, why). A symlink or dated file older than stale_h is unknown."""
    if os.path.islink(path):
        return None, f"{os.path.basename(path)} is a symlink (refused)"
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return None, f"{os.path.basename(path)} missing"
    except (OSError, ValueError) as e:
        return None, f"{os.path.basename(path)} unreadable ({type(e).__name__})"
    if not dated:
        return (d, None), None
    try:
        age = (now - iso(d["measured_at"])) / 3600
    except (KeyError, TypeError, ValueError):
        age = (now - os.path.getmtime(path)) / 3600
    if age > stale_h:
        return None, f"{os.path.basename(path)} is {age:.0f} h old (limit {stale_h} h)"
    return (d, age), None


def gh_merged(repo, t0, run=subprocess.run):
    """Merged PRs in the window as [{number, additions, deletions, mergedAt}], or raises with gh's error."""
    since = time.strftime("%Y-%m-%d", time.gmtime(t0))
    err = ""
    for _ in range(3):
        try:
            r = run(["gh", "pr", "list", "-R", repo, "--state", "merged", "--search", f"merged:>={since}", "--limit", "1000",
                     "--json", "number,additions,deletions,mergedAt"], capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.SubprocessError) as e:
            err = f"{type(e).__name__}: {e}"
            continue
        if r.returncode == 0:
            raw = json.loads(r.stdout or "[]")
            if len(raw) >= 1000:
                raise RuntimeError("hit gh's 1000-PR limit; the count would be short")
            return [x for x in raw if iso(x["mergedAt"]) >= t0]
        err = (r.stderr or r.stdout).strip().splitlines()[-1:] or [f"exit {r.returncode}"]
        err = err[0][:160]
    raise RuntimeError(f"gh failed: {err}")


# ---------- arithmetic ----------

def retired_threads(fleet):
    """T3 thread ids of retired leads and owners (and their earlier threads), minus any thread still a lead or owner."""
    live = {x.get("thread") for k in ("leads", "owners") for x in fleet.get(k) or []}
    out = set()
    for r in fleet.get("retired") or []:
        out |= {r.get("thread"), *(r.get("previous") or [])}
    return out - live - {None}


def house_of(c, seat_house=lambda login, f: "", home=None, projects=None):
    """A call's house: the T3 project its session belongs to first (so a call from another house's seat is still the
    thread's house's), then the T3 worktree it ran in, then its cwd, then its seat, else SISO."""
    home = home or HOME
    projects = projects or {}
    root_title = (projects.get("sessions") or {}).get(c.get("session"))
    h = project_house(*root_title, home=home) if root_title else ""
    cwd = c.get("cwd") or ""
    if not h and cwd.startswith(os.path.join(home, ".t3/worktrees") + "/"):
        wts = projects.get("worktrees") or {}
        hit = wts.get(cwd) or next((wts[w] for w in wts if cwd.startswith(w + "/")), None)
        h = project_house(*hit, home=home) if hit else ""
    if h:
        return h
    for folder, house in HOUSE_ROOTS:
        root = os.path.join(home, folder)
        if cwd == root or cwd.startswith(root + "/"):
            return house
    return seat_house(c.get("login"), c.get("file", "")) or "SISO"


def spend(calls, threads, retired, seat_house, home=None, projects=None):
    """house -> {total, retired, active, calls, no_thread} in list-price dollars."""
    out = {}
    for c in calls:
        h = out.setdefault(house_of(c, seat_house, home, projects),
                           {"total": 0.0, "retired": 0.0, "active": 0.0, "calls": 0, "no_thread": 0.0, "unpriced": 0})
        tid = (threads.get(c.get("session")) or (None,))[0]
        usd = c.get("total") or 0.0
        h["total"] += usd
        h["calls"] += 1
        h["retired" if tid in retired else "active"] += usd
        h["no_thread"] += usd if tid is None else 0.0
        h["unpriced"] += 0 if c.get("priced", True) else 1
    return out


def unpriced_share(projects, cs, xs, home=None):
    """house -> what the dollar totals leave out: T3 provider threads active in the window on a provider the ledger does not
    price (Gemini/antigravity, Codex), as a share of all active threads, and calls the ledger priced at $0 (no rate)."""
    out = {}
    for root, title, driver in (projects or {}).get("active") or []:
        h = out.setdefault(project_house(root, title, home) or "no house", {"threads": 0, "unpriced_threads": 0})
        h["threads"] += 1
        h["unpriced_threads"] += 0 if driver == "claudeAgent" else 1
    out = {k: v for k, v in out.items() if k in HOUSES}   # other houses' and unhoused work are left out, as in the dollars
    for house, h in out.items():
        h["share"] = round(100 * h["unpriced_threads"] / h["threads"], 1) if h["threads"] else None
        h["unpriced_calls"] = sum(x.get("unpriced", 0) for x in ((cs or {}).get(house), (xs or {}).get(house)) if x)
    return out


def refixes(fixed, repo, t0):
    """Re-fixes merged in the window for one repo, or None when fixed-twice.json does not measure that repo."""
    for h in (fixed.get("houses") or {}).values():
        if h.get("repo") == repo:
            return sum(1 for f in h.get("fixes") or [] if f.get("refixes") and iso(f["merged"]) >= t0)
    return None


def build(t0, t1, days, ledger, fleet, fixed, prs, home=HOME):
    """The whole result from read inputs. ledger: (claude, codex, threads, seat_house) or the why it is unknown;
    fleet: dict or why; fixed: (dict, age_h) or why; prs: repo -> list or why."""
    res = {"at": utc(t1), "days": days, "from": utc(t0), "codex_proxy": CODEX_PROXY_SOURCE,
           "retired_from": "factory/fleet.json `retired` (the ledger keeps no retired list)",
           "not_read": "the Mini's transcripts and Gemini (unpriced); laptop seats only", "houses": {}, "rows": [],
           "inputs": {}}
    retired = fleet_why = None
    if isinstance(fleet, dict):
        retired = retired_threads(fleet)
        res["inputs"]["fleet"] = f"{len(retired)} retired thread ids"
    else:
        fleet_why = fleet
        res["inputs"]["fleet"] = "UNKNOWN: " + fleet
    if isinstance(ledger, tuple):
        claude, codex, threads, seat_house, *more = ledger
        projects, proj_why = (more + [None, None])[:2]
        cs = spend(claude, threads, retired or set(), seat_house, home, projects)
        xs = spend(codex, threads, retired or set(), seat_house, home, projects)
        res["inputs"]["ledger"] = f"{len(claude)} Claude calls, {len(codex)} Codex calls"
        res["inputs"]["T3 projects"] = (f"{len(projects['sessions'])} sessions mapped to a project, read-only" if projects
                                        else f"UNKNOWN: {proj_why or 'not read'}; houses fall back to cwd, then seat")
        res["unpriced"] = unpriced_share(projects, cs, xs, home)
    else:
        cs = xs = None
        res["inputs"]["ledger"] = "UNKNOWN: " + ledger
    if isinstance(fixed, tuple):
        res["inputs"]["fixed-twice"] = f"measured {fixed[0].get('measured_at')} ({fixed[1]:.0f} h old)"
    else:
        res["inputs"]["fixed-twice"] = "UNKNOWN: " + fixed
    for house in HOUSES:
        if cs is None:
            why = res["inputs"]["ledger"][9:]
            hc = {k: unknown(why) for k in ("claude_total", "claude_active", "claude_retired", "codex_total", "codex_active")}
        else:
            c = cs.get(house) or {"total": 0.0, "retired": 0.0, "active": 0.0, "no_thread": 0.0, "calls": 0}
            x = xs.get(house) or {"total": 0.0, "retired": 0.0, "active": 0.0, "no_thread": 0.0, "calls": 0, "unpriced": 0}
            split = (lambda v: unknown(fleet_why)) if fleet_why else (lambda v: cell(round(v, 2), M))
            psplit = (lambda v: unknown(fleet_why)) if fleet_why else (lambda v: cell(round(v, 2), P))
            hc = {"claude_total": cell(round(c["total"], 2), M), "claude_active": split(c["active"]),
                  "claude_retired": split(c["retired"]), "claude_calls": c["calls"],
                  "claude_no_thread": round(c["no_thread"], 2),
                  "codex_total": cell(round(x["total"], 2), P), "codex_active": psplit(x["active"]),
                  "codex_calls": x["calls"], "codex_unpriced_calls": x.get("unpriced", 0)}
        res["houses"][house] = hc
    for label, house, repos in ROWS:
        merged, lines, rfx, whys, rfx_why = 0, [], 0, [], None
        for repo in repos:
            got = prs.get(repo, "not asked")
            if isinstance(got, list):
                merged += len(got)
                lines += [(x.get("additions") or 0) + (x.get("deletions") or 0) for x in got]
            else:
                whys.append(f"{repo}: {got}")
            n = refixes(fixed[0], repo, t0) if isinstance(fixed, tuple) else None
            if n is None:
                rfx_why = rfx_why or (f"{repo} is not measured by bin/fixed-twice.py" if isinstance(fixed, tuple) else fixed)
            else:
                rfx += n
        row = {"label": label, "house": house, "repos": list(repos)}
        row["merged"] = unknown("; ".join(whys)) if whys else cell(merged, M)
        row["median_lines"] = unknown("; ".join(whys)) if whys else (
            cell(statistics.median(lines), M) if lines else unknown("no merged PRs to take a median of"))
        row["refixes"] = unknown(rfx_why) if rfx_why else cell(rfx, M)
        row["clean"] = (cell(row["merged"]["v"] - row["refixes"]["v"], M) if known(row["merged"], row["refixes"])
                        else unknown(row["merged"].get("unknown") or row["refixes"].get("unknown")))
        hc = res["houses"][house]
        if label not in PER_PR_ROWS:
            row["per_clean"] = row["per_clean_with_codex"] = {"na": "spend is per house, not per repo"}
        elif not known(row["clean"]) or not row["clean"]["v"]:
            why = row["clean"].get("unknown") or "0 clean PRs"
            row["per_clean"] = row["per_clean_with_codex"] = unknown(why)
        else:
            n = row["clean"]["v"]
            a, x = hc["claude_active"], hc["codex_active"]
            row["per_clean"] = cell(round(a["v"] / n, 2), M) if known(a) else unknown(a["unknown"])
            row["per_clean_with_codex"] = (cell(round((a["v"] + x["v"]) / n, 2), P) if known(a, x)
                                           else unknown((a.get("unknown") or x.get("unknown"))))
        res["rows"].append(row)
    return res


def check(res):
    """(ok, reasons): every house has a measured merged count for each of its repos and a Claude spend figure."""
    bad = []
    for house, repos in HOUSES.items():
        for repo in repos:
            row = next(r for r in res["rows"] if r["repos"] == [repo])
            if not known(row["merged"]):
                bad.append(f"{house} {repo} merged PRs: {row['merged']['unknown']}")
        h = res["houses"][house]
        for k in ("claude_total", "claude_active"):
            if not known(h[k]):
                bad.append(f"{house} {k}: {h[k]['unknown']}")
    return not bad, bad


# ---------- output ----------

def show(c, money=False):
    if c is None:
        return "?"
    if "na" in c:
        return "n/a"
    if "unknown" in c:
        return "UNKNOWN (" + c["unknown"] + ")"
    v = c["v"]
    txt = (f"${v:,.2f}" if abs(v) < 100 else f"${v:,.0f}") if money else (f"{v:g}" if isinstance(v, float) else f"{v:,}")
    return f"{txt} {c['tag']}"


def render(res):
    out = [f"pr-cost: {res['days']} days, {res['from']} to {res['at']}. Claude at list price (laptop seats; "
           f"not read: {res['not_read'].split(';')[0]}); retired list from {res['retired_from']}; Codex PROXY rates: "
           f"{res['codex_proxy']}.", ""]
    out += ["| House | Claude active | Claude retired | Codex active | Merged PRs | Re-fixes | Clean PRs | Median lines "
            "| $ per clean PR (Claude active) | $ per clean PR (+ Codex) |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for r in res["rows"]:
        h = res["houses"][r["house"]]
        own = r["label"] in PER_PR_ROWS
        sp = (lambda k: show(h[k], True)) if own else (lambda k: "(house row)")
        out.append(f"| {r['label']} | {sp('claude_active')} | {sp('claude_retired')} | {sp('codex_active')} "
                   f"| {show(r['merged'])} | {show(r['refixes'])} | {show(r['clean'])} | {show(r['median_lines'])} "
                   f"| {show(r['per_clean'], True)} | {show(r['per_clean_with_codex'], True)} |")
    out.append("")
    for house, h in res["houses"].items():
        if "claude_calls" in h:
            out.append(f"- {house}: Claude total {show(h['claude_total'], True)} over {h['claude_calls']:,} calls "
                       f"(${h['claude_no_thread']:,.0f} of it in no T3 thread, counted active); Codex total "
                       f"{show(h['codex_total'], True)} over {h['codex_calls']:,} calls"
                       + (f", {h['codex_unpriced_calls']} calls on a model with no rate (priced $0, so a floor)"
                          if h.get("codex_unpriced_calls") else "") + ".")
    for house, u in sorted((res.get("unpriced") or {}).items()):
        out.append(f"- {house} unpriced share: {u['unpriced_threads']} of {u['threads']} active T3 threads ({u['share']}%) ran on a provider "
                   f"the dollars above do not cover (Gemini/antigravity, Codex), so the totals are a floor; "
                   f"{u['unpriced_calls']} priced-$0 calls.")
    out.append("- Inputs: " + "; ".join(f"{k}: {v}" for k, v in res["inputs"].items()) + ".")
    return "\n".join(out)


def gather(days, now=None, fixed_path=None):
    t1 = now or time.time()
    t0 = t1 - days * 86400
    led, why = load_ledger()
    if led is None:
        ledger = why
    else:
        got, why = read_spend(led, t0, t1)
        ledger = got if got else why
    fl, why = read_json(FLEET, t1, dated=False)
    fleet = fl[0] if fl else why
    fx, why = read_json(fixed_path or FIXED, t1)
    fixed = fx if fx else why
    prs = {}
    for repos in HOUSES.values():
        for repo in repos:
            try:
                prs[repo] = gh_merged(repo, t0)
            except Exception as e:
                prs[repo] = str(e)[:200]
    return build(t0, t1, days, ledger, fleet, fixed, prs)


def main(argv=None, gather=gather):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--fixed", default=None, help="override path to fixed-twice.json (default factory/fixed-twice.json)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args(argv)
    res = gather(a.days, fixed_path=a.fixed) if a.fixed is not None else gather(a.days)
    ok, bad = check(res)
    res["check"] = {"ok": ok, "missing": bad}
    print(json.dumps(res, ensure_ascii=False, indent=1) if a.json else render(res))
    if a.check:
        for b in bad:
            print(f"- missing: {b}")
        print("PASS" if ok else "FAIL")
        return 0 if ok else 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
