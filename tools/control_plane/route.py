"""Owner route + return check: who may run which role, on which plan and machine, handing what to whom.

Pure and deterministic. No network, no T3 reads, no writes (the CLI's --record is the only opt-in write).
Failures this exists to stop (all seen 13 Dec 2026):
  1. WRONG_PLAN         a quota fallback moved a lead onto another Claude plan. Instance ids differ per machine
                        (Mini claudeAgent = laptop claudeOne's plan), so routes name a plan identity and an
                        executed instance is resolved through a per-machine plan map, never compared bare.
                        An instance the map does not list is PLAN_UNKNOWN: a hold, not a pass.
  2. ROLE_CONFUSION     a verifier was taken for the integration owner.
  3. LOCAL_ONLY_HANDOFF a handoff lived in one machine's scratch.
  4. PARKED_WITH_CAPACITY an owner parked on the Mini's disk floor while the laptop had room.
Also: STALE_PROOF (proof older than its artifact, or the head moved), NO_RESUME (no or vague resume event),
NO_CONSUMER, WRONG_MACHINE, and on returns DUPLICATE (identical status hash, dropped).

Zero-rework return gate (13 Dec 2026: #158-#161 each went red on CI for one missing SISO_OS_TOOLS entry, and the
leverage ingest dry run rejected 51 of 52 scout rows): a result that names a commit carries an ACCEPT receipt from
`siso-route accept` (the role's consumer.check run on that clean tree). Missing or dirty: NO_ACCEPTANCE. Another tree:
STALE_PROOF. Another check: WRONG_CHECK. Non-zero exit: CHECK_FAILED. All four go back to the worker, not the lead.
A route sets "accept": "off" to waive it.

Model policy rides on the plan check (the owner, 13 Dec 2026: "Sol should not be used", any version). WRONG_MODEL is a
denied planned, served or fallback model: any Sol, or a governed family below its current floor (Astra 6.3, Claude
5.5, Neon 4). MODEL_UNKNOWN is its own verdict (no pinned plan, no served identity, "inherit", or a floored family
with no version), never allow and never deny. A route that sets "model_policy": "governed" (SISO's and a client's routes) also
holds a model of no known family as MODEL_UNKNOWN; other clients' custom routes ("open", the default) still pass it.

Room verdicts are `siso-room status --json` snapshots (bin/siso-room): available/reserved/ready/ok/go count as go,
wait/defer as wait, anything else (unknown, missing) as unknown, which never counts as capacity.

In one repo, launches passed with no model, missing or unknown host readings, zero slots or incomplete snapshots.
A governed route now requires a pinned model, agent capacity on the chosen host (a slot in a `siso-room agents --json`
reading or a reservation by --admit), permission for the role to use that host, and both lease and thread snapshots.
Build capacity and unknown or missing readings do not count. Open routes and records without a launch are judged as before.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone

from .overlay import load_overlay_json

SCHEMA = "siso-route/1"
ROLES = ("lead", "implementer", "verifier", "integration", "consumer")
ROLE_ALIASES = {"owner": "lead", "lead/owner": "lead", "integration_owner": "integration",
                "integration-owner": "integration"}
RETURN_KINDS = ("status", "result", "failure", "decision")
DONE_STATES = ("done", "accepted")
GO = {"available", "reserved", "ready", "ok", "go"}
WAIT = {"wait", "defer", "deferred"}
MAX_TEXT = 400  # a route carries ids, codes and commands, never transcript text

SHA40 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# Paths that exist on one machine only. A handoff under any of these is invisible to the other machine.
ONE_MACHINE = re.compile(
    r"(^/tmp/|^/private/|^/var/folders/|/_data/scratch/|/scratchpad/|/\.config/claude[^/]*/tmp/|"
    r"/\.local/state/|/\.cache/|^/Volumes/)")
VAGUE = re.compile(r"^\s*(later|soon|tbd|todo|eventually|asap|when (ready|possible|free|done)|next time|"
                   r"tomorrow|n/?a|none|-|\?)?\s*$", re.I)
# Free-text resume events that are precise enough to wait on.
RESUME_TEXT = (
    (re.compile(r"^PR #(?P<pr>\d+) CI conclusion on (?:head )?(?P<sha>[0-9a-f]{7,40})$", re.I), "pr_ci"),
    (re.compile(r"^siso-room go on (?:host )?(?P<host>[A-Za-z0-9_.-]+)$", re.I), "room_go"),
    (re.compile(r"^return from (?P<who>\S+)$", re.I), "return"),
    (re.compile(r"^at (?P<at>\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?Z)$", re.I), "at"),
    (re.compile(r"^lease (?P<lease>ls-[0-9a-f]+) released$", re.I), "lease_released"),
    (re.compile(r"^PR #(?P<pr>\d+) merged$", re.I), "pr_merged"),
)
RESUME_FIELDS = {"pr_ci": ("pr", "sha"), "room_go": ("host",), "return": ("who",), "at": ("at",),
                 "lease_released": ("lease",), "pr_merged": ("pr",)}


class RouteError(ValueError):
    """Bad input: exit 2."""


def _need(ok, msg):
    if not ok:
        raise RouteError(msg)


def _text(v, what):
    _need(isinstance(v, str) and v.strip() != "", f"{what} must be a non-empty string")
    _need(len(v) <= MAX_TEXT, f"{what} is longer than {MAX_TEXT} characters (ids and codes only, no transcripts)")
    return v


def _time(v, what):
    _need(isinstance(v, str), f"{what} must be an ISO time")
    try:
        t = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as e:
        raise RouteError(f"{what} is not an ISO time") from e
    _need(t.tzinfo is not None, f"{what} needs a timezone")
    return t.astimezone(timezone.utc)


def role_name(v):
    _need(isinstance(v, str), "role must be a string")
    r = ROLE_ALIASES.get(v.strip().lower(), v.strip().lower())
    _need(r in ROLES, f"unknown role {v!r} (use {', '.join(ROLES)})")
    return r


def verdict(snapshot):
    """go | wait | unknown from a siso-room status --json snapshot (or a bare verdict string)."""
    if isinstance(snapshot, str):
        v = snapshot
    elif isinstance(snapshot, dict):
        v = snapshot.get("verdict")
    else:
        return "unknown"
    v = str(v or "").strip().lower()
    return "go" if v in GO else "wait" if v in WAIT else "unknown"


# ---------------------------------------------------------------- plan identity

def plan_map(doc):
    """{machine: {providerInstanceId: plan}}; plan labels are identities (seat/account), never instance ids."""
    plans = doc.get("plans", {})
    _need(isinstance(plans, dict), "plans must map machine -> {providerInstanceId: plan}")
    out, labels, instances = {}, set(), set()
    for machine, m in plans.items():
        _need(isinstance(m, dict), f"plans.{machine} must map providerInstanceId -> plan")
        for inst, plan in m.items():
            _text(plan, f"plans.{machine}.{inst}")
            labels.add(plan)
            instances.add(inst)
        out[machine] = dict(m)
    clash = labels & instances
    _need(not clash, f"plan labels {sorted(clash)} are also providerInstanceIds; name the account/seat plan")
    return out, instances


def resolve_plan(plans, machine, instance):
    """The plan an instance signs into on that machine, or None when the map does not say (never guessed)."""
    if not machine or not instance:
        return None
    return plans.get(machine, {}).get(instance)


def instances_for(plans, machine, allowed):
    return sorted(i for i, p in plans.get(machine, {}).items() if p in allowed)


# ---------------------------------------------------------------- model policy

# The owner, 13 Dec 2026: "Sol should not be used". Every Sol is denied: any version, no version, any case or punctuation
# (gpt-6.3-sol-preview, SOL, gpt_6_sol). Families match whole words only, so "solar" and "console" are not Sol.
DENY_FAMILIES = ("sol",)
# Governed routes run the current generation or newer (agents/machine-profile.md, siso-platform-owner): Codex
# gpt-6.3-astra, Claude 5.5 (Opus, Sonnet, Haiku), gemini-4-neon. Below a floor is denied; a floored family
# with no version cannot be checked and is unknown. Checked in this order, so a Claude line beats the generic Claude
# floor (claude-fable-5-2 meets Claude 5, claude-3-5-sonnet misses Sonnet 5.5). Families not listed are not floored.
MODEL_FLOORS = (("astra", (6, 3)), ("neon", (4,)), ("opus", (5, 5)), ("sonnet", (5, 5)), ("haiku", (5, 5)),
                ("claude", (5,)))
# The other families we run (T3's own list of threads, December 2026), for governed routes and launches only. Helium and the
# Antigravity orchestrator carry no version in their names. Looked up before MODEL_FLOORS, except the last two.
ALSO_USED = (("helium", ()), ("orchestrator", ()), ("hydrogen", (4,)), ("luna", (6,)))
ALSO_USED_LAST = (("fable", (5,)), ("gemini", (4,)))
# What Claude Code's own helper tool may be given: it turns each into the current model by itself.
CLAUDE_ALIASES = {"opus", "sonnet", "haiku", "fable"}
# Names that say nothing about the served model. A native child that "inherits" is not a verified identity.
PLACEHOLDER_MODELS = {"", "inherit", "inherited", "auto", "default", "unknown", "?", "none", "null", "same",
                      "parent", "n/a"}
VERDICT_RANK = {"allow": 0, "unknown": 1, "deny": 2}
_MODEL_TOKEN = re.compile(r"[a-z]+|\d+(?:\.\d+)*")


def _model_version(toks):
    """The first run of adjacent number tokens as a tuple (claude-opus-5-5 -> (5, 5), gpt-6.3-astra -> (6, 3)).
    Date stamps (six or more digits) are not versions. None when the name carries no version."""
    run = []
    for t in toks:
        if t[0].isdigit() and len(t) < 6:
            run.extend(int(x) for x in t.split("."))
        elif run:
            break
    return tuple(run) or None


def _plain(model):
    """The name without its case and its context size: opus[1m] is opus, not version 1."""
    return re.sub(r"\[\d+[km]\]$", "", model.strip().lower())


def model_floors_text():
    return ", ".join(f"{fam.capitalize()} {'.'.join(map(str, floor))}" for fam, floor in MODEL_FLOORS)


def model_verdict(model, governed=False):
    """('allow' | 'deny' | 'unknown', why) for one model name. Unknown is never allow and never deny.
    governed: a name of no known family (not Sol, not floored) is unknown instead of allowed."""
    if model is None:
        return "unknown", "no model identity"
    if not isinstance(model, str):
        return "unknown", f"model {model!r} is not a name"
    s = _plain(model)
    if s in PLACEHOLDER_MODELS:
        return "unknown", f"model {model!r} names no served identity"
    toks = _MODEL_TOKEN.findall(s)
    for fam in DENY_FAMILIES:
        if fam in toks:
            return "deny", f"{model} is denied ({fam.capitalize()} is not used, any version)"
    for fam, floor in (ALSO_USED + MODEL_FLOORS + ALSO_USED_LAST if governed else MODEL_FLOORS):
        # claude-gpt-5-6-terra is another maker's model behind Claude's door: it is no Claude 5.
        if fam in toks and not (governed and fam == "claude" and "gpt" in toks):
            label = f"{fam.capitalize()} {'.'.join(map(str, floor))}"
            v = _model_version(toks)
            if not floor:
                return "allow", f"{model} is allowed"
            if v is None:
                return "unknown", f"{model} names no version (governed floor {label})"
            if v < floor:
                return "deny", f"{model} is below the governed floor ({label} or newer)"
            return "allow", f"{model} is allowed"
    if governed:
        return "unknown", f"{model} names no governed family ({', '.join(f.capitalize() for f, _ in MODEL_FLOORS)})"
    return "allow", f"{model} is allowed"


def launch_refusal(model, helper=False):
    """Why no agent may start on this model name, or None. A name nobody here knows is refused, like an old model: until
    23 Dec 2026 both launch guards let it through, gpt-5.5 for one. A helper runs inside its parent's program, which picks
    the current model for an alias, or its own when none is named; a launch of its own names its model in full."""
    verdict, why = model_verdict(model, governed=True)
    if verdict == "allow":
        return None
    if verdict == "unknown" and helper and (model is None or _plain(str(model)) in PLACEHOLDER_MODELS | CLAUDE_ALIASES):
        return None
    return why


def _worst(verdicts):
    return max(verdicts, key=lambda v: VERDICT_RANK[v[0]])


def check_model(rec, returned=False, governed=False):
    """WRONG_MODEL / MODEL_UNKNOWN findings for a role's planned model and the identity it ran on.

    planned  {provider, model}: dispatch preflight (check).
    executed.model (runtime record) wins over executed.reported_model (the child's self-report); every name in
             executed.fallback_models counts too, so a fallback from an allowed model to a denied one is denied.
    returned  a result came back: a planned role whose child names no identity at all is MODEL_UNKNOWN.
    governed  the route's model_policy is "governed": a model of no known family is MODEL_UNKNOWN.
    Roles with no planned model and no identity are not model-checked (verdict None)."""
    planned = rec.get("planned")
    _need(planned is None or isinstance(planned, dict), "planned must be {provider, model} or null")
    ex = rec.get("executed") or {}
    served, reported = ex.get("model"), ex.get("reported_model")
    fallback = ex.get("fallback_models") or []
    _need(isinstance(fallback, list), "executed.fallback_models must be a list")
    has_identity = served is not None or reported is not None or bool(fallback)
    if planned is None and not has_identity:
        return [], None
    role, who = rec["role"], rec["who"]
    out, verdicts = [], []
    planned_model = (planned or {}).get("model")
    if planned is not None:
        v, why = model_verdict(planned_model, governed)
        verdicts.append((v, why))
        via = (planned or {}).get("provider") or "?"
        if v == "deny":
            out.append(_finding("WRONG_MODEL", role, who, f"planned {why} via {via}", stage="planned", verdict=v))
        elif v == "unknown":
            out.append(_finding("MODEL_UNKNOWN", role, who, f"planned via {via}: {why}; pin a model", stage="planned",
                                verdict=v))
    if has_identity or (returned and planned is not None):
        source, ident = ("runtime", served) if served is not None else ("self_report", reported)
        names = ([ident] if ident is not None or not fallback else []) + list(fallback)
        got = [model_verdict(m, governed) for m in names]
        v, why = _worst(got)
        verdicts.append((v, why))
        if v == "deny":
            fell = planned_model is not None and model_verdict(planned_model, governed)[0] == "allow"
            msg = (f"fallback from {planned_model} to a denied model: {why}" if fell else f"ran on {why}")
            out.append(_finding("WRONG_MODEL", role, who, f"{msg} ({source})", stage="executed", verdict=v,
                                source=source))
        elif v == "unknown":
            extra = f"; self-report {reported}" if source == "runtime" and reported is not None else ""
            out.append(_finding("MODEL_UNKNOWN", role, who,
                                f"served identity unverified ({source}): {why}{extra}", stage="executed",
                                verdict=v, source=source))
    return out, _worst(verdicts)[0]


# ---------------------------------------------------------------- acceptance receipts

RECEIPT = re.compile(r"^\s*ACCEPT((?:\s+[a-z]+=\S+)+)\s*$")
TREE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def check_hash(check):
    """sha256 of a consumer check command, as `siso-route accept` prints it."""
    return hashlib.sha256(check.strip().encode()).hexdigest()


def receipt_line(tree, dirty, check, exit_code, secs, head=None):
    line = f"ACCEPT tree={tree} dirty={1 if dirty else 0} check={check_hash(check)} exit={exit_code} secs={secs:.1f}"
    return line + (f" head={head}" if head else "")


def parse_receipt(v):
    """{tree, dirty, check, exit, secs[, head]} from an ACCEPT line (or the same as an object), else None."""
    if isinstance(v, dict):
        d = {k: str(x) for k, x in v.items()}
    elif isinstance(v, str) and len(v) <= MAX_TEXT and RECEIPT.match(v):
        d = dict(p.split("=", 1) for p in v.split()[1:])
    else:
        return None
    if not (TREE.match(d.get("tree", "")) and d.get("dirty") in ("0", "1") and SHA256.match(d.get("check", ""))
            and d.get("exit")):
        return None
    return d


def acceptance_commit(art):
    """The commit whose tree a receipt must cover, or None for an artifact that names no commit."""
    if not isinstance(art, dict):
        return None
    if art.get("kind") in ("commit", "pr_head"):
        return art.get("sha")
    git = art.get("git")
    return git.get("commit") if isinstance(git, dict) else None


def accept_required(doc, art):
    """Every result that names a commit needs a receipt unless the route sets "accept": "off"."""
    mode = doc.get("accept", "required")
    _need(mode in ("required", "off"), 'accept must be "required" or "off"')
    return mode == "required" and acceptance_commit(art) is not None


def check_acceptance(receipt, art, check, trees=None):
    """(code, msg) for a result's ACCEPT receipt, or (None, msg) when it proves the consumer check passed on the
    returned tree. trees maps a commit to its tree (dict or callable); unresolved means the receipt's head= must
    equal the commit, else the proof cannot be tied to what was returned."""
    r = parse_receipt(receipt)
    want = check_hash(check)
    if r is None:
        return "NO_ACCEPTANCE", f"no ACCEPT receipt; run `siso-route accept` (check {want[:12]}) and return its line"
    if r["dirty"] != "0":
        return "NO_ACCEPTANCE", "receipt is from a dirty tree; commit, then run `siso-route accept` again"
    if r["check"] != want:
        return "WRONG_CHECK", f"receipt ran check {r['check'][:12]}, the route's consumer check is {want[:12]}"
    commit = acceptance_commit(art)
    if commit:
        tree = trees.get(commit) if isinstance(trees, dict) else trees(commit) if callable(trees) else None
        if tree is not None and r["tree"] != tree:
            return "STALE_PROOF", f"receipt tree {r['tree'][:12]} is not the tree {tree[:12]} of {commit[:12]}"
        if tree is None and r.get("head") != commit:
            return "STALE_PROOF", f"receipt does not cover {commit[:12]} (tree not resolvable here, head differs)"
    if r["exit"] != "0":
        return "CHECK_FAILED", f"consumer check exited {r['exit']} on tree {r['tree'][:12]}; fix it before returning"
    return None, f"accepted on tree {r['tree'][:12]} in {r.get('secs', '?')}s"


# ---------------------------------------------------------------- artifacts and resume events

def artifact_problem(art, shared_roots=()):
    """None when the pointer is immutable and both machines can reach it, else why not."""
    if not isinstance(art, dict):
        return "no artifact pointer"
    kind = art.get("kind")
    if kind in ("commit", "pr_head"):
        repo = art.get("repo")
        if not isinstance(repo, str) or not SLUG.match(repo):
            return f"repo {repo!r} is not a remote owner/name, so the other machine cannot fetch it"
        if not isinstance(art.get("sha"), str) or not SHA40.match(art["sha"]):
            return "sha must be a full 40-hex commit (a branch name or short sha can move)"
        if kind == "pr_head" and (type(art.get("pr")) is not int or art["pr"] < 1):
            return "pr_head needs a PR number"
        return None
    if kind == "file":
        path = art.get("path")
        if not isinstance(path, str) or not path:
            return "file artifact needs a path"
        if ONE_MACHINE.search(path):
            return f"{path} is one-machine scratch"
        if not isinstance(art.get("sha256"), str) or not SHA256.match(art["sha256"]):
            return "file artifact needs its sha256 content hash"
        git = art.get("git")
        if isinstance(git, dict):
            if not (isinstance(git.get("repo"), str) and SLUG.match(git["repo"])):
                return "file git.repo must be a remote owner/name"
            if not (isinstance(git.get("commit"), str) and SHA40.match(git["commit"])):
                return "file git.commit must be a full 40-hex commit"
            return None
        if any(path.startswith(r) for r in shared_roots):
            return None
        return f"{path} is neither in git nor under a both-machine root"
    return f"unknown artifact kind {kind!r} (commit, pr_head or file)"


def parse_resume(ev):
    """(kind, fields) for a precise resume event, or None when absent or vague."""
    if isinstance(ev, dict):
        kind = ev.get("kind")
        if kind not in RESUME_FIELDS:
            return None
        fields = {k: ev.get(k) for k in RESUME_FIELDS[kind]}
        if any(v in (None, "") for v in fields.values()):
            return None
        if kind == "pr_ci" and not re.fullmatch(r"[0-9a-f]{7,40}", str(fields["sha"])):
            return None
        return kind, fields
    if isinstance(ev, str) and not VAGUE.match(ev):
        for pat, kind in RESUME_TEXT:
            m = pat.match(ev.strip())
            if m:
                return kind, {k: m.group(k) for k in RESUME_FIELDS[kind]}
    return None


def describe_resume(parsed):
    if not parsed:
        return "no resume event"
    kind, f = parsed
    return {"pr_ci": "PR #{pr} CI conclusion on {sha}", "room_go": "siso-room go on {host}",
            "return": "return from {who}", "at": "at {at}", "lease_released": "lease {lease} released",
            "pr_merged": "PR #{pr} merged"}[kind].format(**f)


# ---------------------------------------------------------------- route check

def _finding(code, role, who, msg, **extra):
    return {"code": code, "role": role, "who": who, "msg": msg, **extra}


def load_route(doc, rooms_override=None):
    _need(isinstance(doc, dict), "route must be a JSON object")
    _need(doc.get("schema") == SCHEMA, f"schema must be {SCHEMA}")
    policy = doc.get("model_policy", "open")
    _need(policy in ("open", "governed"), 'model_policy must be "open" or "governed"')
    plans, instances = plan_map(doc)
    rooms = dict(doc.get("rooms") or {})
    rooms.update(rooms_override or {})
    shared = doc.get("shared_roots") or []
    _need(isinstance(shared, list) and all(isinstance(s, str) and s.startswith("/") for s in shared),
          "shared_roots must be absolute paths")
    for s in shared:
        _need(not ONE_MACHINE.search(s), f"shared root {s} is one-machine scratch")
    records = doc.get("roles")
    _need(isinstance(records, list) and records, "roles must be a non-empty list")
    recs = []
    for i, r in enumerate(records):
        _need(isinstance(r, dict), f"roles[{i}] must be an object")
        rec = dict(r)
        rec["role"] = role_name(r.get("role"))
        _text(r.get("who"), f"roles[{i}].who")
        allowed = r.get("allowed_plans")
        _need(isinstance(allowed, list) and allowed and all(isinstance(p, str) for p in allowed),
              f"roles[{i}].allowed_plans must list plan identities")
        bare = [p for p in allowed if p in instances]
        _need(not bare, f"roles[{i}].allowed_plans names providerInstanceId {bare}; "
                        "ids differ per machine, name the plan (account/seat)")
        machines = r.get("allowed_machines")
        _need(isinstance(machines, list) and machines and all(isinstance(m, str) for m in machines),
              f"roles[{i}].allowed_machines must list machines")
        ex = r.get("executed")
        _need(ex is None or isinstance(ex, dict), f"roles[{i}].executed must be an object or null")
        for k in ("ongoing", "machine"):
            if r.get(k) is not None:
                _text(r[k], f"roles[{i}].{k}")
        la = r.get("launch")
        if la is not None:
            _need(isinstance(la, dict), f"roles[{i}].launch must be an object")
            _need(isinstance(la.get("repo"), str) and SLUG.match(la["repo"]), f"roles[{i}].launch.repo must be owner/name")
            paths = la.get("paths")
            _need(isinstance(paths, list) and 0 < len(paths) <= 50 and all(isinstance(p, str) and p.strip() for p in paths),
                  f"roles[{i}].launch.paths must list 1-50 repo paths")
            for p in paths:
                _text(p, f"roles[{i}].launch.paths[]")
            _text(la.get("goal"), f"roles[{i}].launch.goal")
            if la.get("owner") is not None:
                _text(la["owner"], f"roles[{i}].launch.owner")
            ok = la.get("overlap_ok")
            _need(ok is None or (isinstance(ok, list) and all(isinstance(x, str) and x for x in ok)),
                  f"roles[{i}].launch.overlap_ok must list owners")
        recs.append(rec)
    return {"plans": plans, "instances": instances, "rooms": rooms, "shared": tuple(shared), "roles": recs,
            "governed": policy == "governed"}


def check_plan(rec, plans, returned=False, governed=False):
    """WRONG_PLAN / PLAN_UNKNOWN / WRONG_MACHINE / WRONG_MODEL / MODEL_UNKNOWN findings and the executed plan (None when
    unknown). The model policy rides here so every place that checks a plan checks the model too."""
    out, _ = check_model(rec, returned, governed)
    ex = rec.get("executed") or {}
    machine, inst, claimed = ex.get("machine"), ex.get("provider_instance"), ex.get("plan")
    resolved = resolve_plan(plans, machine, inst)
    if claimed is not None and resolved is not None and claimed != resolved:
        out.append(_finding("WRONG_PLAN", rec["role"], rec["who"],
                            f"says it runs {claimed} but {inst} on {machine} is {resolved}",
                            executed_plan=resolved))
    if machine and inst and resolved is None:
        fix = instances_for(plans, machine, rec["allowed_plans"])
        out.append(_finding("PLAN_UNKNOWN", rec["role"], rec["who"],
                            f"{inst} on {machine} is not in this route's plan map"
                            + (f", so {claimed} is only its word" if claimed else "")
                            + "; add it to plans" + (f" or use {fix[0]}" if fix else "")))
    plan = resolved if resolved is not None else claimed
    if plan is not None and plan not in rec["allowed_plans"]:
        fix = instances_for(plans, machine, rec["allowed_plans"])
        out.append(_finding("WRONG_PLAN", rec["role"], rec["who"],
                            f"executed {plan} via {inst or '?'} on {machine or '?'}; allowed "
                            f"{', '.join(rec['allowed_plans'])}"
                            + (f"; move to {fix[0]} on {machine}" if fix else ""),
                            executed_plan=plan, fix_instance=fix[0] if fix else None))
    if machine is not None and machine not in rec["allowed_machines"]:
        out.append(_finding("WRONG_MACHINE", rec["role"], rec["who"],
                            f"executed on {machine}; allowed {', '.join(rec['allowed_machines'])}"))
    return out, plan


def check_record(rec, route, now=None):
    plans, rooms = route["plans"], route["rooms"]
    out, _ = check_plan(rec, plans, governed=route["governed"])
    who, role = rec["who"], rec["role"]
    done = rec.get("state") in DONE_STATES
    art = rec.get("artifact")
    if art is not None or role in ("implementer", "verifier", "lead"):
        why = artifact_problem(art, route["shared"])
        if why and not (art is None and not done and rec.get("ongoing")):
            out.append(_finding("LOCAL_ONLY_HANDOFF", role, who, why))
        elif why is None and art is not None:
            proof = rec.get("proof")
            if proof is not None:
                _need(isinstance(proof, dict), "proof must be an object")
            if proof or art.get("observed_head"):
                proof = proof or {}
                head = art.get("sha") or art.get("sha256")
                if proof.get("sha") not in (None, head):
                    out.append(_finding("STALE_PROOF", role, who,
                                        f"proof is for {str(proof['sha'])[:12]}, artifact is {head[:12]}"))
                elif art.get("observed_head") not in (None, head):
                    out.append(_finding("STALE_PROOF", role, who,
                                        f"head moved to {art['observed_head'][:12]} after the artifact {head[:12]}"))
                elif proof.get("at") and art.get("at") and _time(proof["at"], "proof.at") < _time(art["at"], "artifact.at"):
                    out.append(_finding("STALE_PROOF", role, who, f"proof {proof['at']} is older than artifact {art['at']}"))
    cons = rec.get("consumer")
    if role != "consumer" and not done:
        if not (isinstance(cons, dict) and isinstance(cons.get("who"), str) and cons["who"]
                and isinstance(cons.get("check"), str) and cons["check"].strip()):
            out.append(_finding("NO_CONSUMER", role, who, "no destination consumer with a check command"))
        elif len(cons["check"]) > MAX_TEXT:
            raise RouteError("consumer.check is too long")
    parsed = parse_resume(rec.get("resume"))
    if not done and parsed is None:
        out.append(_finding("NO_RESUME", role, who,
                            f"resume event {rec.get('resume')!r} is missing or vague; name e.g. "
                            "'PR #N CI conclusion on <sha>' or 'siso-room go on <host>'"))
    # Parking: assigned machine says wait while another allowed machine says go and carries an allowed plan.
    machine = rec.get("machine") or (rec.get("executed") or {}).get("machine")
    if not done and machine and verdict(rooms.get(machine)) == "wait":
        for alt in rec["allowed_machines"]:
            if alt != machine and verdict(rooms.get(alt)) == "go":
                fit = instances_for(plans, alt, rec["allowed_plans"])
                if fit or not plans:
                    via = f" via {fit[0]} ({plans[alt][fit[0]]})" if fit else ""
                    out.append(_finding("PARKED_WITH_CAPACITY", role, who,
                                        f"{machine} says wait, {alt} says go; run it on {alt}{via}",
                                        alternative=alt, alternative_instance=fit[0] if fit else None))
                    break
    return out, parsed


# ---------------------------------------------------------------- launch preflight (dedupe)
# 13 Dec 2026: two agents built the same spawn command 37 minutes apart in two repos, one full send started ~20
# overlapping workers, and seven full checkouts took the Mini to 95% disk. A role that starts work declares it as
# "launch": {repo, paths, goal, owner?, overlap_ok?}; check judges it against saved snapshots, offline like --room:
#   DUPLICATE_LAUNCH    another owner's active lease covers a launch path in the same repo (never waivable)
#   OVERLAPPING_LAUNCH  a lease (any repo) or a running thread looks like the same work: LAUNCH_SHARED distinctive
#                       words of paths + goal (or title) in common, at least LAUNCH_OVERLAP of the smaller side's
#                       words. Names the owner; waived only by listing that owner in launch.overlap_ok after checking
# Replay of the 140 T3 launches of 13 Dec against the threads running at each launch: 4 flagged (two same-gate speed
# builds, two sibling fix lanes); the spawn pair is flagged however it is declared (folders, files, PR title).
#   LAUNCH_WAIT         siso-room on the launch machine says wait and no allowed machine says go
#   LAUNCH_UNCHECKED    a launch with no lease or thread snapshot: nothing was checked
# A governed route holds every launch that lacks affirmative evidence, whatever another machine says:
#   LAUNCH_WAIT         the chosen host says wait, or its agent reading has no slot left
#   LAUNCH_ROOM_UNKNOWN no chosen host, or no agent reading for it: missing, unknown, another host's, or build capacity
#   LAUNCH_UNCHECKED    the lease or the thread snapshot is missing (both owners' work is checked)
#   MODEL_UNKNOWN       no planned model (check_model judges a planned one)
#   WRONG_MACHINE       the chosen host is not among the role's allowed machines
# Only ids, codes, shared words and a similarity leave here; titles and goals are never echoed.
ACTIVE_THREAD = frozenset({"running", "starting", "preparing", "queued", "waiting"})
LAUNCH_INPUTS = ("leases", "threads")
AGENT_CAPACITY = "siso.agent-capacity/1"   # `siso-room agents --json`; `siso-room status --json` is build capacity
# Words that name where or how work runs, not what it is: layout, machines, models, batch labels, product areas and
# activity verbs. Calibrated on the 140 launches of 13 Dec, whose titles share these freely across unrelated work.
GENERIC_WORDS = frozenset("""siso bin src lib packages package index main init readme skill skills test tests spec specs
    agents agent tools tool control plane cli core utils util common config configs docs doc fixtures fixture templates
    template files file scripts script settings github workflows workflow data home claude codex json yaml toml tmpl
    feat chore command lane lanes wave waves work thread task advisor owner kit mini laptop opus sonnet haiku neon astra
    builder builders claw swarm speed 1000x 100x 10x labs bedrock library graph world people omarchy
    ecosystem agency token factory review audit proof verify measure implement design wire wiring ship close real
    honest fast faster""".split()) | frozenset(
    load_overlay_json("factory/overlay/tools-control_plane.json", {}).get("generic_words", ())) | frozenset(
    load_overlay_json("factory/overlay/tools-receiver_recovery.json", {}).get("seat_words", ()))
LAUNCH_SHARED = 2      # distinctive words in common, and
LAUNCH_OVERLAP = 0.4   # their share of the smaller side's distinctive words


def _words(text):
    return set(re.findall(r"[a-z0-9]+", str(text).lower()))


def _stem(w):
    """Fold plurals so "births" meets "birth" and "templates" meets "template"."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def launch_words(paths=(), goal=""):
    """Distinctive words of a launch, lease or thread: every folder and file name plus the goal, 4+ characters,
    plurals folded, not a number, not fleet-generic (siso, agent, skills, tests...) and not a lease-plane stopword."""
    from .leases import STOP
    out = set()
    for text in [*paths, goal]:
        for w in _words(text):
            s = _stem(w)
            if len(w) >= 4 and not w.isdigit() and w not in STOP and w not in GENERIC_WORDS and s not in GENERIC_WORDS:
                out.add(s)
    return out


def load_active(leases=None, threads=None):
    """{leases, threads, inputs} from `siso-lease-plane --json list` output and a T3 thread list (each an object
    holding the list, or the list). None when neither was given; inputs names the snapshots that were. Expired leases
    and threads not working right now are dropped."""
    if leases is None and threads is None:
        return None

    def rows(doc, key):
        if doc is None:
            return []
        items = doc.get(key) if isinstance(doc, dict) else doc
        _need(isinstance(items, list), f"the {key} snapshot must be a list or an object with a {key!r} list")
        return items
    out = {"leases": [], "threads": [],
           "inputs": [k for k, doc in zip(LAUNCH_INPUTS, (leases, threads)) if doc is not None]}
    for i, l in enumerate(rows(leases, "leases")):
        _need(isinstance(l, dict) and isinstance(l.get("repo"), str) and isinstance(l.get("owner"), str),
              f"leases[{i}] needs repo and owner")
        paths = l.get("paths") or []
        _need(isinstance(paths, list) and all(isinstance(p, str) for p in paths), f"leases[{i}].paths must be a list")
        left = l.get("expires_in_s")
        if isinstance(left, (int, float)) and left <= 0:
            continue
        out["leases"].append({"id": str(l.get("id") or l.get("lease_id") or "?"), "repo": l["repo"],
                              "owner": l["owner"], "paths": paths, "goal": str(l.get("goal") or ""),
                              "kind": str(l.get("kind") or "claimed")})
    for i, t in enumerate(rows(threads, "threads")):
        _need(isinstance(t, dict), f"threads[{i}] must be an object")
        tid = t.get("threadId") or t.get("id")
        if isinstance(tid, str) and t.get("status") in ACTIVE_THREAD and not t.get("settled"):
            out["threads"].append({"who": tid, "title": str(t.get("title") or "")})
    return out


def _same_owner(a, mine):
    return a in mine or (a.startswith("thread:") and a[7:] in mine) or f"thread:{a}" in mine


def agent_capacity(snapshot, host):
    """('go' | 'wait' | 'unknown', why) for starting one more agent on host, from its `siso-room agents --json`
    reading (siso.agent-capacity/1: a verdict and the agent slots left). Capacity is affirmative only: a go verdict
    with at least one slot, or reserved (--admit holds this start; slots then counts what is left). A build reading
    (`siso-room status --json`: heavy-job slots, no agent slots) or a bare verdict cannot admit a start; a missing,
    unknown or another host's reading is unknown, never idle."""
    if snapshot is None:
        return "unknown", f"no siso-room agents reading for {host}"
    if isinstance(snapshot, dict) and snapshot.get("host") not in (None, host):
        return "unknown", f"the reading given for {host} is another host's"
    v = verdict(snapshot)
    if v == "wait":
        return "wait", f"siso-room on {host} says wait"
    if v == "unknown":
        return "unknown", f"siso-room capacity on {host} is unknown"
    if not (isinstance(snapshot, dict) and "slots" in snapshot
            and snapshot.get("schema", AGENT_CAPACITY) == AGENT_CAPACITY):
        return "unknown", (f"the {host} reading is build capacity (siso-room status), not agent slots; "
                           "pass siso-room agents --json")
    slots = snapshot["slots"]
    if type(slots) is not int:
        return "unknown", f"the {host} reading's agent slots is not a count"
    if str(snapshot.get("verdict")).strip().lower() == "reserved":
        return "go", f"a start is reserved on {host}"
    if slots < 1:
        return "wait", f"siso-room on {host} has no agent slot left"
    return "go", f"{slots} agent slot{'s' if slots > 1 else ''} on {host}"


def governed_admission(rec, route, active):
    """The affirmative evidence a governed route needs before a launch: both snapshots, a pinned model and agent
    capacity on an allowed chosen host. Anything missing holds the launch; another machine's room is only advice."""
    role, who, out = rec["role"], rec["who"], []
    if active is not None:
        missing = [k for k in LAUNCH_INPUTS if k not in active.get("inputs", LAUNCH_INPUTS)]
        if missing:
            out.append(_finding("LAUNCH_UNCHECKED", role, who, f"governed launch without the {missing[0]} snapshot; "
                                "pass both --leases (siso-lease-plane --json list) and --threads (T3 thread list)",
                                missing=missing))
    if rec.get("planned") is None:
        out.append(_finding("MODEL_UNKNOWN", role, who, "governed launch names no planned model; pin planned "
                            "{provider, model}", stage="planned", verdict="unknown"))
    allowed = rec["allowed_machines"]
    host = rec.get("machine") or (rec.get("executed") or {}).get("machine") or (allowed[0] if len(allowed) == 1
                                                                                  else None)
    if host is None:
        out.append(_finding("LAUNCH_ROOM_UNKNOWN", role, who, "governed launch names no machine; set machine to one "
                            f"of {', '.join(allowed)} with agent capacity"))
        return out
    if host not in allowed and host != (rec.get("executed") or {}).get("machine"):  # check_plan flags that one
        out.append(_finding("WRONG_MACHINE", role, who, f"launch on {host}; allowed {', '.join(allowed)}",
                            stage="planned"))
    cap, why = agent_capacity(route["rooms"].get(host), host)
    if cap != "go":
        alt = next((m for m in allowed if m != host and agent_capacity(route["rooms"].get(m), m)[0] == "go"), None)
        hint = (f"; {alt} has agent capacity: set machine to {alt}" if alt
                else "; queue it behind `siso-room agents --admit` instead of launching now")
        out.append(_finding("LAUNCH_WAIT" if cap == "wait" else "LAUNCH_ROOM_UNKNOWN", role, who, why + hint,
                            host=host, alternative=alt))
    return out


def check_launch(rec, route, active, mine):
    """DUPLICATE_LAUNCH / OVERLAPPING_LAUNCH / LAUNCH_WAIT / LAUNCH_UNCHECKED for a role that declares a launch, and on
    a governed route the admission evidence (governed_admission).
    mine: every who in this route plus launch.owner; their own leases and threads never count against them."""
    la = rec.get("launch")
    if not la or rec.get("state") in DONE_STATES:
        return []
    from .leases import overlapping_paths, same_repo
    role, who, out = rec["role"], rec["who"], []
    waived = set(la.get("overlap_ok") or [])
    words = launch_words(la["paths"], la.get("goal", ""))

    def overlap(kind, owner, other_words, **extra):
        shared = sorted(words & other_words)
        sim = len(shared) / min(len(words), len(other_words)) if words and other_words else 0.0
        if len(shared) >= LAUNCH_SHARED and sim >= LAUNCH_OVERLAP:
            out.append(_finding("OVERLAPPING_LAUNCH", role, who,
                                f"{kind} of {owner} looks like the same work (shares {', '.join(shared)}; "
                                f"overlap {sim:.2f}); check it, then hand the work to it or list "
                                f"{owner} in launch.overlap_ok", owner=owner, shared=shared,
                                similarity=round(sim, 2), **extra))
    if active is None:
        out.append(_finding("LAUNCH_UNCHECKED", role, who, "launch declared without a lease or thread snapshot; "
                            "pass --leases (siso-lease-plane --json list) and --threads (T3 thread list)"))
    else:
        for l in active["leases"]:
            if _same_owner(l["owner"], mine):
                continue
            hit = overlapping_paths(la["paths"], l["paths"]) if same_repo(la["repo"], l["repo"]) else []
            if hit:
                out.append(_finding("DUPLICATE_LAUNCH", role, who,
                                    f"{hit[0][0]} overlaps {l['kind']} lease {l['id']} of {l['owner']} in "
                                    f"{l['repo']}; resume there or wait for its release", owner=l["owner"],
                                    lease=l["id"]))
            elif l["owner"] not in waived:
                overlap(f"lease {l['id']} ({l['repo']})", l["owner"], launch_words(l["paths"], l["goal"]), lease=l["id"])
        for t in active["threads"]:
            if not _same_owner(t["who"], mine) and t["who"] not in waived:
                overlap("running thread", t["who"], launch_words((), t["title"]))
    if route["governed"]:
        return out + governed_admission(rec, route, active)
    machine = rec.get("machine") or (rec["allowed_machines"][0] if len(rec["allowed_machines"]) == 1 else None)
    rooms = route["rooms"]
    if machine and verdict(rooms.get(machine)) == "wait" and not any(
            m != machine and verdict(rooms.get(m)) == "go" for m in rec["allowed_machines"]):
        out.append(_finding("LAUNCH_WAIT", role, who, f"siso-room on {machine} says wait and no allowed machine says "
                            "go; queue it behind `siso-room run --heavy` instead of launching now"))
    return out


def check_route(doc, rooms_override=None, now=None, active=None):
    """active: load_active(...) snapshots for roles that declare a launch (None: none were given)."""
    route = load_route(doc, rooms_override)
    findings = []
    by_role = {}
    for rec in route["roles"]:
        by_role.setdefault(rec["role"], set()).add(rec["who"])
    mine = {r["who"] for r in route["roles"]} | {r["launch"]["owner"] for r in route["roles"]
                                                 if (r.get("launch") or {}).get("owner")}
    for rec in route["roles"]:
        f, _ = check_record(rec, route, now)
        findings.extend(f)
        findings.extend(check_launch(rec, route, active, mine))
    # A verifier is never the integration owner or the lead of the same work.
    for clash_role in ("integration", "lead"):
        for who in sorted(by_role.get("verifier", set()) & by_role.get(clash_role, set())):
            findings.append(_finding("ROLE_CONFUSION", "verifier", who,
                                     f"{who} is both verifier and {clash_role}; a verifier cannot own integration"))
    for rec in route["roles"]:
        ref = rec.get("integration_owner")
        if isinstance(ref, str) and ref in by_role.get("verifier", set()):
            findings.append(_finding("ROLE_CONFUSION", rec["role"], rec["who"],
                                     f"names verifier {ref} as its integration owner"))
    findings.sort(key=lambda f: (f["code"], f["role"], f["who"], f["msg"]))
    return {"schema": SCHEMA, "ok": not findings, "findings": findings,
            "codes": sorted({f["code"] for f in findings})}


# ---------------------------------------------------------------- return check

def status_hash(ret, binding=None):
    """Identity of a return for deduplication: what it says, not when or how it was worded."""
    keep = {k: ret.get(k) for k in ("from", "role", "kind", "status", "artifact", "proof", "executed", "detail")}
    for field in ("work_id", "attempt", "claims_integration", "acceptance"):
        if field in ret:
            keep[field] = ret[field]
    if ret.get("work_id") and ret.get("attempt") and ret.get("kind") == "result":
        keep.pop("detail")  # same immutable result and attempt, only the wording changed
    if binding is not None:
        keep["binding"] = binding
    return hashlib.sha256(json.dumps(keep, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _first(route, role):
    for rec in route["roles"]:
        if rec["role"] == role:
            return rec
    return None


def check_return(doc, ret, seen=(), rooms_override=None, trees=None):
    """Route one worker return. Exactly one next action and one recipient, always.

    forward=True means one message is sent; routine status and duplicates are dropped (forward=False).
    trees maps a returned commit to its git tree (dict or callable) for the ACCEPT receipt check."""
    route = load_route(doc, rooms_override)
    _need(isinstance(ret, dict), "return must be a JSON object")
    sender = _text(ret.get("from"), "return.from")
    kind = ret.get("kind")
    _need(kind in RETURN_KINDS, f"return.kind must be one of {', '.join(RETURN_KINDS)}")
    _text(ret.get("status"), "return.status")
    if ret.get("detail") is not None:
        _text(ret["detail"], "return.detail")
    rec = next((r for r in route["roles"] if r["who"] == sender), None)
    _need(rec is not None, f"{sender} has no route record")
    role = rec["role"]
    lead = _first(route, "lead") or rec
    # A repeated payload can mean new work after reassignment, a moved head or a change of consumer.
    binding = {k: rec.get(k) for k in ("consumer", "repair_owner", "executed", "artifact", "proof",
                                      "allowed_machines", "allowed_plans")}
    binding["lead"] = lead["who"]
    binding["plans"] = route["plans"]
    binding["destinations"] = [(r["role"], r["who"]) for r in route["roles"]]
    seen = set(seen)
    local = (kind == "failure" and role == "implementer" and rec.get("repair_owner") == sender
             and ret["status"] == "test_failed" and isinstance(ret.get("work_id"), str)
             and ret["work_id"].strip() and type(ret.get("attempt")) is int and ret["attempt"] == 1)
    repair = status_hash({"from": sender, "kind": "repair", "work_id": ret.get("work_id")})
    h = status_hash(ret, binding)
    if local and repair in seen:
        # A repeat with any wording after a confirmed local repair escalates once.
        h = status_hash({"from": sender, "kind": "exhausted", "work_id": ret["work_id"]}, lead["who"])
    res = {"schema": SCHEMA, "from": sender, "role": role, "kind": kind, "status_hash": h, "codes": []}

    def out(recipient, action, forward, *codes, violation=False):
        res.update(recipient=recipient, next_action=action, forward=forward, violation=violation)
        res["codes"] = sorted(set(codes))
        return res

    resume = describe_resume(parse_resume(rec.get("resume")))
    if h in seen:
        return out(sender, f"continue; nothing new routed (duplicate); resume on {resume}", False, "DUPLICATE")
    merged = dict(rec)
    for k in ("artifact", "proof", "executed"):
        if ret.get(k) is not None:
            merged[k] = ret[k]
    plan_f, _ = check_plan(merged, route["plans"], returned=kind == "result", governed=route["governed"])
    _, mv = check_model(merged, returned=kind == "result", governed=route["governed"])
    if mv:
        res["model_verdict"] = mv
    if plan_f:
        fix = next((f.get("fix_instance") for f in plan_f if f.get("fix_instance")), None)
        machine = (merged.get("executed") or {}).get("machine")
        act = (f"reroute {sender} to {fix} on {machine} ({', '.join(rec['allowed_plans'])})" if fix
               else f"reroute {sender} to an allowed plan ({', '.join(rec['allowed_plans'])})")
        if all(f["code"] == "WRONG_MODEL" for f in plan_f):
            act = (f"rerun {sender}'s work on an allowed model (never Sol; {model_floors_text()} or newer); "
                   "discard this result")
        elif all(f["code"] == "PLAN_UNKNOWN" for f in plan_f):
            act = f"hold {sender}'s result: {plan_f[0]['msg']}"
        elif all(f["code"] == "MODEL_UNKNOWN" for f in plan_f):
            act = (f"hold {sender}'s result: confirm its served model from the runtime record, or rerun it on a "
                   "pinned allowed model")
        res["findings"] = plan_f
        return out(lead["who"], act, True, *[f["code"] for f in plan_f], violation=True)
    if kind == "failure":
        # An opt-in, bounded repair of the sender's own test. A failed retry reaches the lead.
        if local:
            if repair in seen:
                return out(lead["who"], "local repair used, inspect the repeated failure", True, "REPAIR_EXHAUSTED")
            res["status_hash"] = repair
            return out(sender, "repair the failing check within your assignment and rerun once, then return attempt 2",
                       False, "LOCAL_REPAIR")
        return out(lead["who"], f"decide on {sender}'s failure {ret['status']}: fix, reassign or stop", True)
    if kind == "decision":
        return out(lead["who"], f"decide {ret['status']} for {sender}", True)
    if kind == "status":
        return out(sender, f"continue; routine status not routed; resume on {resume}", False)
    # kind == result
    if role == "verifier" and ret.get("claims_integration"):
        integ = _first(route, "integration") or lead
        return out(integ["who"], f"integrate yourself; {sender} only verifies", True, "ROLE_CONFUSION", violation=True)
    art = merged.get("artifact")
    why = artifact_problem(art, route["shared"])
    if why:
        res["findings"] = [_finding("LOCAL_ONLY_HANDOFF", role, sender, why)]
        return out(sender, f"publish the result as a pushed commit or PR head and return again ({why})", True,
                   "LOCAL_ONLY_HANDOFF", violation=True)
    if role == "verifier" and not (isinstance(ret.get("proof"), dict) and ret["proof"].get("sha")):
        return out(sender, "attach verification for this artifact revision", True, "NO_PROOF", violation=True)
    f, _ = check_record({**merged, "state": "done"}, route)
    stale = [x for x in f if x["code"] == "STALE_PROOF"]
    if stale:
        ver = _first(route, "verifier")
        res["findings"] = stale
        return out(ver["who"] if ver else lead["who"], f"re-verify on head {art.get('sha') or art.get('sha256')}",
                   True, "STALE_PROOF", violation=True)
    cons = rec.get("consumer") or {}
    if not (isinstance(cons, dict) and isinstance(cons.get("who"), str) and cons["who"].strip()
            and isinstance(cons.get("check"), str) and cons["check"].strip() and len(cons["check"]) <= MAX_TEXT):
        return out(lead["who"], f"name a consumer and its check for {sender}'s result", True, "NO_CONSUMER", violation=True)
    if accept_required(doc, art) or ret.get("acceptance") is not None:
        code, why = check_acceptance(ret.get("acceptance"), art, cons["check"], trees)
        if code:
            res["findings"] = [_finding(code, role, sender, why)]
            return out(sender, f"{why}; then return again", True, code, violation=True)
        res["acceptance"] = why
    head = art.get("sha") or art.get("sha256")
    return out(cons["who"], f"run `{cons['check']}` on {head}", True)


# ---------------------------------------------------------------- simulation (measure)

def simulate(scn, use_route):
    """Replay a sanitized scenario on a simulated event clock.

    Baseline (use_route=False): every return goes to the lead and a fault is found only where the scenario says the
    old process found it (`baseline_caught_at`, None = never). With the route: each event goes through the real
    check_route/check_return, and a fault is caught at the first event (at or after it happened) whose check
    reports its code. Time to accepted result = ready_at + per blocking fault (caught - happened + fix_min)
    + lead reading time (messages to the lead x lead_min_per_message). Faults that are never caught reach
    acceptance and are counted, not timed.

    Rework (faults with `cycle_min_est: [lo, hi]`): a fault the old process found after the return (CI red, owner
    diagnosis) costs one rework cycle of cycle_min_est. With the route, a fault bounced straight back to the worker
    that returned it costs no cycle, only `local_min_est`; one that still reaches the lead or a consumer costs a cycle.
    A fault with `event` matches only catches at that event. Minutes are estimates and are labelled so."""
    p = scn["params"]
    trees = scn.get("trees") or {}
    seen, caught_codes, messages, to_lead, trail = [], [], 0, 0, []
    lead_who = next(r["who"] for r in scn["route"]["roles"] if role_name(r["role"]) == "lead")
    for ev in sorted(scn["events"], key=lambda e: (e["t"], e.get("id", ""))):
        t = ev["t"]
        doc = scn["route"] if "route_patch" not in ev else _patched(scn["route"], ev["route_patch"])
        if ev["type"] == "assign":
            if use_route:
                r = check_route(doc)
                for f in r["findings"]:
                    caught_codes.append((t, f["code"], ev.get("id"), False))
                trail.append({"t": t, "event": ev.get("id"), "codes": r["codes"]})
            continue
        ret = ev["return"]
        if not use_route:
            messages += 1
            to_lead += 1
            trail.append({"t": t, "event": ev.get("id"), "to": lead_who})
            continue
        r = check_return(doc, ret, seen, trees=trees)
        seen.append(r["status_hash"])
        for c in r["codes"]:
            caught_codes.append((t, c, ev.get("id"), r["recipient"] == ret["from"]))
        if r["forward"]:
            messages += 1
            to_lead += r["recipient"] == lead_who
        trail.append({"t": t, "event": ev.get("id"), "to": r["recipient"] if r["forward"] else None,
                      "codes": r["codes"]})
    delay, escaped, faults = 0, 0, []
    cycles, rework_lo, rework_hi, local = 0, 0, 0, 0
    for fault in scn["faults"]:
        at_worker = False
        if use_route:
            hits = sorted((t, w) for t, c, e, w in caught_codes if c == fault["code"] and t >= fault["t"]
                          and fault.get("event") in (None, e))
            at, at_worker = hits[0] if hits else (None, False)
        else:
            at = fault.get("baseline_caught_at")
        est = fault.get("cycle_min_est")
        if est is not None and at is not None:
            lo, hi = (fault.get("local_min_est") or [0, 0]) if at_worker else est
            cycles += 0 if at_worker else 1
            local += 1 if at_worker else 0
            rework_lo, rework_hi = rework_lo + lo, rework_hi + hi
        d = 0
        if at is None:
            escaped += 1
        elif fault.get("blocking", True):
            d = at - fault["t"] + fault.get("fix_min", 0)
        elif at is not None:
            d = fault.get("reroute_min", 0)
        delay += d
        faults.append({"id": fault["id"], "code": fault["code"], "caught_at": at, "delay_min": d,
                       "caught_at_worker": at_worker})
    accepted = p["ready_at"] + delay + to_lead * p["lead_min_per_message"]
    return {"policy": "route" if use_route else "baseline", "accepted_at_min": accepted,
            "messages_routed": messages, "messages_to_lead": to_lead, "violations_reaching_acceptance": escaped,
            "rework_cycles": cycles, "rework_min_est": [rework_lo, rework_hi], "caught_at_worker": local,
            "faults": faults, "trail": trail}


def _patched(doc, patch):
    d = json.loads(json.dumps(doc))
    for i, r in enumerate(d["roles"]):
        if r["who"] in patch:
            d["roles"][i] = {**r, **patch[r["who"]]}
    for k in ("rooms",):
        if k in patch:
            d[k] = {**d.get(k, {}), **patch[k]}
    return d
