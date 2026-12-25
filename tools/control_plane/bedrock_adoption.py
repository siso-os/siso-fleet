"""Which repos really use Bedrock: source -> release -> installed -> consumer (no client data).

A consumer is gating-ready only when every link holds on committed objects: its kit.lock names a commit in the Bedrock
source's history at the source's version; its verify workflow is the stamp the lock hashed, not a hand edit; the
workflow checks out the Bedrock commit the lock names; and no concurrency group lets two trunk commits share a key
(GitHub keeps one pending run per group and cancels the pending run before it, so a shared key skips trunk checks).
An unknown is a blocker, never a pass. Before any verdict counts, the controls run the same evaluator on a known-good
consumer and one broken twin per blocker; if any control is misread, every consumer stays advisory.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time

ADOPTION_SCHEMA = "siso.adoption-check/1"
VERIFY_YML = ".github/workflows/verify.yml"
_SHA40 = re.compile(r"[0-9a-f]{40}")
_GH_TOKEN = re.compile(
    r"\s*(?:(\|\||&&|==|!=|!|\(|\))|'((?:[^']|'')*)'|(\d+(?:\.\d+)?)|([A-Za-z_][\w-]*(?:\.[A-Za-z_][\w-]*)*))"
)


def _git_cmd(repo_dir, *args, timeout_s=4.0, strip=True):
    env = dict(os.environ)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1"})
    try:
        p = subprocess.run(["git", "-C", str(repo_dir), *args], capture_output=True, text=True, timeout=timeout_s, env=env)
        return (p.stdout.strip() if strip else p.stdout) if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _semver_tuple(raw):
    if not isinstance(raw, str):
        return (0, 0, 0)
    nums = []
    for part in raw.lstrip("v").split(".")[:3]:
        digits = "".join(ch for ch in part if ch.isdigit())
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    return tuple(nums)


def _read_git_json(repo_dir, rev, relpath):
    txt = _git_cmd(repo_dir, "show", f"{rev}:{relpath}")
    if not txt:
        return None
    try:
        obj = json.loads(txt)
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


def _gh_tokens(expr):
    out, pos, text = [], 0, expr.strip()
    while pos < len(text):
        m = _GH_TOKEN.match(text, pos)
        if m is None or m.end() == pos:
            raise ValueError(f"unsupported expression near {text[pos:pos + 24]!r}")
        op, lit, num, path = m.groups()
        if op is not None:
            out.append(("op", op))
        elif lit is not None:
            out.append(("val", lit.replace("''", "'")))
        elif num is not None:
            out.append(("val", float(num)))
        elif path in ("true", "false", "null"):
            out.append(("val", {"true": True, "false": False, "null": None}[path]))
        else:
            out.append(("path", path))
        pos = m.end()
    return out


def _gh_truthy(v):
    return v not in (None, False, "", 0) and v == v  # NaN is falsy


def _gh_eq(a, b):
    return a.lower() == b.lower() if isinstance(a, str) and isinstance(b, str) else a == b


def _gh_eval(expr, ctx):
    """A GitHub Actions expression over a fixed context: literals, context paths, !, ==, !=, &&, || and parentheses.
    Anything else (a function call, a path the context lacks) raises ValueError: an unread expression is no pass."""
    toks, i = _gh_tokens(expr), 0

    def at(val):
        return i < len(toks) and toks[i] == ("op", val)

    def take(want=None):
        nonlocal i
        if i >= len(toks) or (want is not None and toks[i] != ("op", want)):
            raise ValueError(f"unexpected token in {expr!r}")
        i += 1
        return toks[i - 1]

    def primary():
        if at("("):
            take()
            v = either()
            take(")")
            return v
        if at("!"):
            take()
            return not _gh_truthy(primary())
        kind, val = take()
        if kind == "val":
            return val
        if kind == "path" and val in ctx:
            return ctx[val]
        raise ValueError(f"no context for {val!r} in {expr!r}")

    def compare():
        v = primary()
        while at("==") or at("!="):
            op = take()[1]
            same = _gh_eq(v, primary())
            v = same if op == "==" else not same
        return v

    def both():
        v = compare()
        while at("&&"):
            take()
            w = compare()
            v = w if _gh_truthy(v) else v
        return v

    def either():
        v = both()
        while at("||"):
            take()
            w = both()
            v = v if _gh_truthy(v) else w
        return v

    v = either()
    if i != len(toks):
        raise ValueError(f"unexpected trailing tokens in {expr!r}")
    return v


def _gh_render(text, ctx):
    def one(m):
        v = _gh_eval(m.group(1), ctx)
        if v is None:
            return ""
        if isinstance(v, bool):
            return "true" if v else "false"
        if isinstance(v, float) and v.is_integer():
            return str(int(v))
        return str(v)

    return re.sub(r"\$\{\{(.*?)\}\}", one, text)


def _push_ctx(sha, run_id):
    return {
        "github.workflow": "verify", "github.event_name": "push", "github.ref": "refs/heads/main", "github.ref_name": "main",
        "github.head_ref": "", "github.base_ref": "", "github.sha": sha, "github.run_id": run_id, "github.run_number": run_id,
        "github.run_attempt": 1, "github.repository": "owner/repo", "github.job": "verify",
        "github.event.pull_request.number": None,
    }


def _yaml_scalar(raw):
    s = re.sub(r"\s+#.*$", "", raw.strip())
    return s[1:-1] if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"" else s


def _concurrency(workflow):
    """Every concurrency setting in a workflow, top level and per job, as (group, cancel-in-progress) source strings."""
    out, lines = [], workflow.splitlines()
    for n, line in enumerate(lines):
        m = re.match(r"^([ \t]*)concurrency:(.*)$", line)
        if m is None:
            continue
        indent, rest = len(m.group(1)), _yaml_scalar(m.group(2))
        if rest.startswith("{"):
            g, c = re.search(r"group:\s*([^,}]+)", rest), re.search(r"cancel-in-progress:\s*([^,}]+)", rest)
            out.append((_yaml_scalar(g.group(1)) if g else None, _yaml_scalar(c.group(1)) if c else "false"))
            continue
        if rest:
            out.append((rest, "false"))
            continue
        group, cancel = None, "false"
        for sub in lines[n + 1:]:
            if not sub.strip() or sub.lstrip().startswith("#"):
                continue
            if len(sub) - len(sub.lstrip()) <= indent:
                break
            k = re.match(r"^\s*(group|cancel-in-progress):(.*)$", sub)
            if k and k.group(1) == "group":
                group = _yaml_scalar(k.group(2))
            elif k:
                cancel = _yaml_scalar(k.group(2))
        out.append((group, cancel))
    return out


def _trunk_blockers(workflow):
    """Two trunk commits sharing a concurrency key (one of them is never checked), or a group the check cannot read."""
    blockers = []
    for group, _cancel in _concurrency(workflow):
        try:
            if group is None:
                raise ValueError("concurrency without a group")
            if _gh_render(group, _push_ctx("a" * 40, 101)) == _gh_render(group, _push_ctx("b" * 40, 102)):
                blockers.append("trunk_commits_share_concurrency_key")
        except ValueError:
            blockers.append("concurrency_group_unreadable")
    return blockers


def _bedrock_checkout_ref(workflow):
    """The `ref:` of the checkout step that puts Bedrock at `path: .bedrock`, or None when no such step pins one."""
    for step in re.split(r"\n\s*- ", workflow):
        if re.search(r"^\s*path:\s*['\"]?\.bedrock['\"]?\s*$", step, re.M):
            m = re.search(r"^\s*ref:\s*(\S+)", step, re.M)
            return _yaml_scalar(m.group(1)) if m else None
    return None


def _consumer_blockers(lock, workflow, source_version, in_source):
    """Why one consumer is not gating-ready (empty: it is). lock is its kit.lock or None, workflow its verify.yml text or
    None, source_version Bedrock's version or None when the source is unknown, in_source(ref) whether Bedrock has ref."""
    blockers = [] if source_version is not None else ["bedrock_source_unknown"]
    ref = lock.get("bedrockRef") if isinstance(lock, dict) else None
    if lock is None:
        blockers.append("no_kit_lock_installed")
    else:
        kit = lock.get("kitVersion")
        if source_version is not None and _semver_tuple(kit) < _semver_tuple(source_version):
            blockers.append(f"kit_lock_behind_source ({kit} < {source_version})")
        if not (isinstance(ref, str) and _SHA40.fullmatch(ref)):
            blockers.append("kit_lock_bedrock_ref_not_a_commit")
        elif source_version is not None and not in_source(ref):
            blockers.append("kit_lock_bedrock_ref_not_in_source_history")
    if workflow is None:
        return [*blockers, "verify_workflow_missing"]
    files = lock.get("files") if isinstance(lock, dict) else None
    stamped = files.get(VERIFY_YML) if isinstance(files, dict) else None
    if lock is not None and stamped != hashlib.sha256(workflow.encode("utf-8")).hexdigest():
        blockers.append("verify_workflow_differs_from_its_stamp" if stamped else "verify_workflow_stamp_not_in_kit_lock")
    pinned = _bedrock_checkout_ref(workflow)
    if pinned is None:
        blockers.append("workflow_bedrock_checkout_not_pinned")
    elif isinstance(ref, str) and pinned != ref:
        blockers.append("workflow_bedrock_ref_differs_from_kit_lock")
    return [*blockers, *_trunk_blockers(workflow)]


_CONTROL_REF = "c" * 40
_PER_COMMIT_GROUP = "verify-${{ github.workflow }}-${{ github.event.pull_request.number || github.sha }}"


def _control_consumer(group=_PER_COMMIT_GROUP, ref=_CONTROL_REF, lock_ref=None, version="9.9.9", stamp=None):
    wf = (
        "name: verify\non:\n  pull_request:\n  push:\n    branches: [main]\nconcurrency:\n  group: " + group
        + "\n  cancel-in-progress: false\njobs:\n  verify:\n    runs-on: ubuntu-24.04\n    steps:\n      - uses: actions/checkout@"
        + "1" * 40 + "\n        with:\n          repository: ${{ vars.SISO_BEDROCK_REPO }}\n          ref: " + ref
        + "\n          path: .bedrock\n"
    )
    lock = {"kitVersion": version, "bedrockRef": lock_ref or ref,
            "files": {VERIFY_YML: stamp or hashlib.sha256(wf.encode("utf-8")).hexdigest()}}
    return lock, wf


def adoption_controls():
    """The evaluator on one known-good consumer and one broken twin per blocker. The good one must read as ready and
    every twin as not: an evaluator that misreads any of them cannot be trusted to call a real consumer gating."""
    in_source = lambda ref: ref == _CONTROL_REF  # noqa: E731
    good = _control_consumer()
    cases = {
        "positive": (*good, "9.9.9", True),
        "missingWorkflow": (good[0], None, "9.9.9", False),
        "wrongRef": (*_control_consumer(ref="2" * 40), "9.9.9", False),
        "splitPin": (*_control_consumer(ref="3" * 40, lock_ref=_CONTROL_REF), "9.9.9", False),
        "driftedHash": (*_control_consumer(stamp="4" * 64), "9.9.9", False),
        "refWideGroup": (*_control_consumer(group="verify-${{ github.ref }}"), "9.9.9", False),
        "otherPrefix": (*_control_consumer(group="ci-${{ github.ref }}"), "9.9.9", False),
        "unreadableGroup": (*_control_consumer(group="verify-${{ format('{0}', github.ref) }}"), "9.9.9", False),
        "staleKit": (*_control_consumer(version="9.9.8"), "9.9.9", False),
        "unknownSource": (*good, None, False),
    }
    results = {}
    for name, (lock, wf, version, ready) in cases.items():
        results[name] = {"expected_gating": ready, "gating": not _consumer_blockers(lock, wf, version, in_source)}
    return {"passed": all(r["gating"] == r["expected_gating"] for r in results.values()), "cases": results}


def check_bedrock_adoption(root=None, capabilities_path=None, cohorts=None):
    """Verify Bedrock source -> release -> installed revision -> consumer status, behind controls (0 client data)."""
    t0 = time.perf_counter()
    home = Path(root).expanduser() if root else Path.home()
    caps_file = Path(capabilities_path).expanduser() if capabilities_path else (
        Path(__file__).resolve().parents[2] / "capabilities.json"
    )
    caps = {}
    if caps_file.is_file():
        try:
            caps = json.loads(caps_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            caps = {}
    repos_cfg = caps.get("repos") or {}
    controls = adoption_controls()
    distrust = [] if controls["passed"] else ["adoption_check_controls_failed"]

    # 1. Source & release state from Bedrock committed objects. A configured revision that does not resolve is an
    #    unknown source, never a silent fall back to HEAD.
    bd_cfg = repos_cfg.get("bedrock") or {"path": "Projects/siso-ecosystem", "rev": "origin/main"}
    bd_dir = home / bd_cfg["path"]
    bd_rev_spec = bd_cfg.get("rev") or "HEAD"
    bd_sha = _git_cmd(bd_dir, "rev-parse", "--verify", f"{bd_rev_spec}^{{commit}}") if bd_dir.is_dir() else None
    bd_pkg = _read_git_json(bd_dir, bd_sha, "package.json") if bd_sha else None
    source_version = (bd_pkg or {}).get("version") if bd_sha else None
    tpl_verify = _git_cmd(bd_dir, "show", f"{bd_sha}:packages/teeth/templates/verify.yml") if bd_sha else None
    kit_src = _git_cmd(bd_dir, "show", f"{bd_sha}:packages/kit/kit.ts") if bd_sha else None
    template_has_w4_bug = bool(tpl_verify) and "trunk_commits_share_concurrency_key" in _trunk_blockers(tpl_verify)
    kit_stamp_has_w4_bug = bool(kit_src and re.search(r"group: verify-\\?\$\{\{ github\.ref \}\}", kit_src))

    def in_source(ref):
        return bool(bd_sha) and _git_cmd(bd_dir, "merge-base", "--is-ancestor", ref, bd_sha) is not None

    # 2. Check every mapped consumer repo (committed objects only, read-only)
    consumers = []
    for name, spec in sorted(repos_cfg.items()):
        if name == "bedrock" or spec.get("rev") is None:
            continue
        rdir = home / spec["path"]
        rev_spec = spec.get("rev") or "HEAD"
        rsha = _git_cmd(rdir, "rev-parse", "--verify", f"{rev_spec}^{{commit}}") if rdir.is_dir() else None
        if not rsha:
            consumers.append({
                "cohort": f"internal-{name}",
                "present": False,
                "status": "unknown",
                "installed_kit": None,
                "installed_bedrock_ref": None,
                "w4_trunk_conflation": None,
                "enforcement_tier": "advisory",
                "blockers": ["repo_checkout_absent_on_host" if not rdir.is_dir() else "consumer_rev_unresolved"],
            })
            continue
        lock = None
        lock_file = None
        for cand in ("kit.lock", "agent-kit.lock"):
            lock = _read_git_json(rdir, rsha, cand)
            if lock is not None:
                lock_file = cand
                break
        verify_yml = _git_cmd(rdir, "show", f"{rsha}:{VERIFY_YML}", strip=False)  # byte-exact: the lock hashed it
        blockers = _consumer_blockers(lock, verify_yml, source_version, in_source) + distrust
        inst_kit = lock.get("kitVersion") if isinstance(lock, dict) else None
        inst_ref = lock.get("bedrockRef") if isinstance(lock, dict) else None
        behind = any(b.startswith("kit_lock_behind_source") for b in blockers)
        consumers.append({
            "cohort": f"internal-{name}",
            "present": True,
            "consumer_rev": rsha[:10],
            "lock_file": lock_file,
            "status": "current" if not blockers else ("missing_lock" if lock is None else ("stale" if behind else "blocked")),
            "installed_kit": inst_kit,
            "installed_bedrock_ref": inst_ref[:10] if isinstance(inst_ref, str) else None,
            "w4_trunk_conflation": "trunk_commits_share_concurrency_key" in blockers,
            "enforcement_tier": "gating" if not blockers else "advisory",
            "blockers": blockers,
        })

    # 3. Optional anonymized external/client cohorts (strictly cohort IDs only, zero client names/data)
    for idx, c in enumerate(cohorts or [], 1):
        if not isinstance(c, dict):
            continue
        cid = str(c.get("cohort_id") or f"cohort-{idx}")[:40]
        frozen = bool(c.get("frozen", False))
        inst_kit = c.get("installed_kit")
        verified = bool(c.get("consumer_verified", False))
        blockers = list(c.get("blockers") or []) + distrust
        if source_version is None:
            blockers.append("bedrock_source_unknown")
        if frozen:
            blockers.append("frozen_cohort")
        elif not inst_kit:
            blockers.append("installed_revision_unknown")
        elif source_version is not None and _semver_tuple(inst_kit) < _semver_tuple(source_version):
            blockers.append(f"kit_lock_behind_source ({inst_kit} < {source_version})")
        if not verified:
            blockers.append("unverified_consumer_keep_advisory")
        st = "frozen" if frozen else ("unknown" if not inst_kit else ("current" if not blockers else "stale"))
        consumers.append({
            "cohort": cid,
            "present": bool(inst_kit),
            "status": st,
            "installed_kit": inst_kit,
            "installed_bedrock_ref": (str(c.get("installed_bedrock_ref"))[:10] if c.get("installed_bedrock_ref") else None),
            "w4_trunk_conflation": c.get("w4_trunk_conflation"),
            "enforcement_tier": "gating" if (st == "current" and verified) else "advisory",
            "blockers": sorted(set(blockers)),
        })

    by_status = {}
    for c in consumers:
        by_status[c["status"]] = by_status.get(c["status"], 0) + 1
    source_blockers = [] if source_version is not None else ["bedrock_source_unknown"]
    if template_has_w4_bug:
        source_blockers.append("bedrock_template_verify_yml_w4_trunk_conflation")
    if kit_stamp_has_w4_bug:
        source_blockers.append("bedrock_kit_stamp_w4_trunk_conflation")

    return {
        "schema": ADOPTION_SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "elapsed_ms": int((time.perf_counter() - t0) * 1000),
        "privacy": "anonymized_cohorts_only_zero_client_data",
        "source": {
            "repo": "siso-os/siso-ecosystem",
            "rev": bd_sha[:10] if bd_sha else None,
            "version": source_version or "unknown",
            "template_w4_trunk_conflation": template_has_w4_bug,
            "kit_stamp_w4_trunk_conflation": kit_stamp_has_w4_bug,
            "blockers": source_blockers,
        },
        "controls": controls,
        # Kept for readers of the first schema: it now reports the controls above, which run the real evaluator.
        "stale_control": {"passed": controls["passed"], "checks": sorted(controls["cases"])},
        "summary": {
            "total_cohorts": len(consumers),
            "by_status": by_status,
            "gating_ready": sum(1 for c in consumers if c["enforcement_tier"] == "gating"),
            "advisory_only": sum(1 for c in consumers if c["enforcement_tier"] == "advisory"),
        },
        "consumers": consumers,
    }


def fmt_adoption(r):
    src = r["source"]
    sm = r["summary"]
    ctl = r["controls"]
    held = sum(1 for c in ctl["cases"].values() if c["gating"] == c["expected_gating"])
    lines = [
        f"siso-bets adoption-check | Bedrock {src['version']}@{src['rev'] or 'unknown'} | "
        f"cohorts={sm['total_cohorts']} (gating={sm['gating_ready']}, advisory={sm['advisory_only']}) | "
        f"controls={'PASS' if ctl['passed'] else 'FAIL'} ({held}/{len(ctl['cases'])}) | {r['elapsed_ms']}ms"
    ]
    if src.get("blockers"):
        lines.append(f"  source blockers: {', '.join(src['blockers'])}")
    for c in r["consumers"]:
        bl = f" | blockers: {', '.join(c['blockers'])}" if c["blockers"] else ""
        lines.append(
            f"  - [{c['status']:12s} | {c['enforcement_tier']:8s}] {c['cohort']}: "
            f"kit={c.get('installed_kit') or 'none'} ref={c.get('installed_bedrock_ref') or '-'}{bl}"
        )
    return "\n".join(lines)
