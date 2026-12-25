"""siso-inquiry core: scaffold, validate, summarize, and distill multi-pass research gold."""

from __future__ import annotations

import collections
import datetime
import json
import re
import shlex
from pathlib import Path
from typing import Any

SCHEMA = "siso.inquiry-gold/1"
MANIFEST_SCHEMA = "siso.inquiry/1"
DEFAULT_BACKUP_REPO = "sisodias/siso-inquiries"

VALID_SCOPES = frozenset({"siso", "client-private"})
VALID_CONFIDENCE = frozenset({"high", "medium", "low", "speculative"})
VALID_KINDS = frozenset(
    {
        "gold_nugget",
        "hole_found",
        "blind_spot",
        "primary_source_deep_read",
        "paradigm_inversion",
        "bigger_objective",
        "counter_proof",
        "asymmetric_bet",
        "frontier_question",
        "mechanism_design",
    }
)
EVIDENCE_REQUIRED_KINDS = frozenset(
    {
        "gold_nugget",
        "hole_found",
        "primary_source_deep_read",
        "counter_proof",
        "mechanism_design",
    }
)
REQUIRED_FIELDS = (
    "id",
    "lane",
    "pass_num",
    "wave",
    "kind",
    "title",
    "claim",
    "deep_reasoning",
    "primary_sources",
    "steelman_objection",
    "unlock_10x_1000x",
    "confidence",
    "at",
)

# Routing table: every kind maps to a primary distillation sink so gold compounds instead of rotting.
KIND_TO_SINK = {
    "gold_nugget": "leverage",
    "mechanism_design": "leverage",
    "paradigm_inversion": "leverage",
    "asymmetric_bet": "leverage",
    "bigger_objective": "objectives",
    "hole_found": "domain_memory",
    "blind_spot": "domain_memory",
    "counter_proof": "domain_memory",
    "primary_source_deep_read": "library",
    "frontier_question": "library",
}

LEAK_PATTERNS = (
    ("api-key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|AKIA[0-9A-Z]{16}|xox[bp]-[A-Za-z0-9-]{10,})\b")),
    ("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("credentials-path", re.compile(r"(?:\.credentials/|demo-logins|auth\.json|seat-tokens)", re.I)),
    ("bearer-secret", re.compile(r"Authorization:\s*Bearer\s+[A-Za-z0-9._-]{20,}", re.I)),
)


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scan_text_leaks(text: str, rel: str) -> list[str]:
    hits: list[str] = []
    for label, pat in LEAK_PATTERNS:
        if pat.search(text):
            hits.append(f"{rel}: matched leak rule '{label}'")
    return hits


def init_inquiry(
    root: Path,
    subject: str,
    lanes: list[str],
    scope: str = "siso",
    backup_repo: str | None = None,
) -> dict[str, Any]:
    """Scaffold a canonical inquiry directory with per-lane files and MANIFEST.json."""
    if scope not in VALID_SCOPES:
        raise ValueError(f"invalid scope '{scope}'; expected one of {sorted(VALID_SCOPES)}")
    clean_lanes = [ln.strip() for ln in lanes if ln.strip()]
    if not clean_lanes:
        raise ValueError("at least one lane is required")
    for ln in clean_lanes:
        if not re.match(r"^[a-z0-9][a-z0-9_-]{0,48}$", ln):
            raise ValueError(f"invalid lane slug '{ln}'")

    effective_backup = None if scope == "client-private" else (backup_repo or DEFAULT_BACKUP_REPO)
    root.mkdir(parents=True, exist_ok=True)
    created_lanes: list[str] = []
    for ln in clean_lanes:
        ldir = root / ln
        ldir.mkdir(parents=True, exist_ok=True)
        for fname, header in (
            ("brief.md", f"# {subject} · {ln} — Brief\n\n"),
            ("journal.md", f"# {subject} · {ln} — Research Journal\n\n"),
            ("evidence-ledger.md", f"# {subject} · {ln} — Evidence Ledger\n\n"),
            ("corpus.jsonl", ""),
        ):
            fpath = ldir / fname
            if not fpath.exists():
                fpath.write_text(header, encoding="utf-8")
        created_lanes.append(ln)

    manifest = {
        "schema": MANIFEST_SCHEMA,
        "record_schema": SCHEMA,
        "subject": subject,
        "scope": scope,
        "created_at": utc_now(),
        "lanes": created_lanes,
        "backup_repo": effective_backup,
        "distillation_sinks": {
            "leverage": "siso-leverage (unmeasured ideas & graveyard candidates)",
            "objectives": "Founder review for OBJECTIVES.md / GOALS/",
            "domain_memory": "<repo>/.agents/memory/ or _data/advisors/<domain>/",
            "library": (
                f"{effective_backup} + Great_Library_of_SISO catalog"
                if effective_backup
                else "client-local only (NEVER shared SISO repo)"
            ),
        },
    }
    (root / "MANIFEST.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    start_here = root / "START-HERE.md"
    if not start_here.exists():
        links = "\n".join(f"- [{ln}/brief.md]({ln}/brief.md) · [{ln}/corpus.jsonl]({ln}/corpus.jsonl)" for ln in created_lanes)
        start_here.write_text(
            f"# Inquiry: {subject}\n\n- **Scope:** `{scope}`\n- **Backup:** `{effective_backup or 'client-local only'}`\n\n## Lanes\n{links}\n",
            encoding="utf-8",
        )
    return manifest


def _load_manifest(root: Path) -> tuple[dict[str, Any], str | None]:
    mp = root / "MANIFEST.json"
    if mp.is_file():
        try:
            data = json.loads(mp.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return (
                {"schema": MANIFEST_SCHEMA, "subject": root.name, "scope": "siso", "backup_repo": None},
                f"MANIFEST.json: invalid JSON ({exc.msg})",
            )
        if not isinstance(data, dict):
            return (
                {"schema": MANIFEST_SCHEMA, "subject": root.name, "scope": "siso", "backup_repo": None},
                "MANIFEST.json: must be a JSON object",
            )
        return data, None
    return {"schema": MANIFEST_SCHEMA, "subject": root.name, "scope": "siso", "backup_repo": DEFAULT_BACKUP_REPO}, None


def _iter_corpus_files(root: Path) -> list[Path]:
    return sorted(p for p in root.glob("*/corpus.jsonl") if p.is_file())


def _extract_source_urls(sources: Any) -> list[str]:
    urls: list[str] = []
    if not isinstance(sources, list):
        return urls
    for s in sources:
        if isinstance(s, dict):
            u = str(s.get("url_or_doi") or s.get("url") or s.get("doi") or "").strip()
            if u:
                urls.append(u)
        elif isinstance(s, str) and s.strip():
            urls.append(s.strip())
    return urls


def validate_inquiry(root: Path) -> dict[str, Any]:
    """Validate all */corpus.jsonl shards and scan markdown/JSONL for secret/PII leaks."""
    errors: list[str] = []
    leaks: list[str] = []
    records: list[dict[str, Any]] = []
    seen_ids: dict[str, str] = {}
    lanes_seen: dict[str, int] = {}

    if not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "total_records": 0,
            "lanes": {},
            "errors": [f"directory does not exist: {root}"],
            "leaks": [],
            "backup_safe": False,
        }

    manifest, manifest_err = _load_manifest(root)
    if manifest_err:
        errors.append(manifest_err)
    scope = manifest.get("scope", "siso")
    if scope not in VALID_SCOPES:
        errors.append(f"MANIFEST.json: invalid scope '{scope}'")

    corpus_files = _iter_corpus_files(root)
    if not corpus_files:
        errors.append(f"no */corpus.jsonl files found under {root}")

    for cf in corpus_files:
        lane_dir = cf.parent.name
        lanes_seen[lane_dir] = 0
        raw_text = cf.read_text(encoding="utf-8")
        leaks.extend(_scan_text_leaks(raw_text, f"{lane_dir}/corpus.jsonl"))
        for lineno, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            loc = f"{lane_dir}/corpus.jsonl:{lineno}"
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as exc:
                errors.append(f"{loc}: invalid JSON ({exc.msg})")
                continue
            if not isinstance(rec, dict):
                errors.append(f"{loc}: record must be a JSON object")
                continue

            missing = [k for k in REQUIRED_FIELDS if k not in rec]
            if missing:
                errors.append(f"{loc}: missing required fields: {', '.join(missing)}")
                continue

            rec_id = str(rec["id"]).strip()
            if not rec_id:
                errors.append(f"{loc}: empty id")
            elif rec_id in seen_ids:
                errors.append(f"{loc}: duplicate id '{rec_id}' (first seen in {seen_ids[rec_id]})")
            else:
                seen_ids[rec_id] = loc

            if rec["lane"] != lane_dir:
                errors.append(f"{loc}: lane '{rec['lane']}' does not match folder '{lane_dir}'")

            if isinstance(rec["pass_num"], bool) or not isinstance(rec["pass_num"], int) or rec["pass_num"] < 1:
                errors.append(f"{loc}: pass_num must be int >= 1")
            if isinstance(rec["wave"], bool) or not isinstance(rec["wave"], int) or rec["wave"] < 1:
                errors.append(f"{loc}: wave must be int >= 1")

            kind = rec["kind"]
            if kind not in VALID_KINDS:
                errors.append(f"{loc}: invalid kind '{kind}'")

            conf = rec["confidence"]
            if conf not in VALID_CONFIDENCE:
                errors.append(f"{loc}: invalid confidence '{conf}'")

            for tf in ("title", "claim", "deep_reasoning", "steelman_objection", "unlock_10x_1000x"):
                if not isinstance(rec[tf], str) or len(rec[tf].strip()) < 3:
                    errors.append(f"{loc}: field '{tf}' must be a non-empty string")

            ps = rec["primary_sources"]
            if not isinstance(ps, list):
                errors.append(f"{loc}: primary_sources must be a list")
            elif kind in EVIDENCE_REQUIRED_KINDS and not ps:
                errors.append(f"{loc}: kind '{kind}' requires at least 1 primary_sources entry")

            lanes_seen[lane_dir] += 1
            records.append(rec)

    # Also scan markdown briefs/journals/ledgers for accidental secret/credential leaks.
    for md in sorted(root.rglob("*.md")):
        rel = str(md.relative_to(root))
        leaks.extend(_scan_text_leaks(md.read_text(encoding="utf-8", errors="ignore"), rel))

    ok = not errors and not leaks
    backup_safe = ok and scope == "siso" and bool(records)
    return {
        "ok": ok,
        "root": str(root),
        "subject": manifest.get("subject", root.name),
        "scope": scope,
        "backup_repo": manifest.get("backup_repo") if scope == "siso" else None,
        "total_records": len(records),
        "lanes": lanes_seen,
        "errors": errors,
        "leaks": leaks,
        "backup_safe": backup_safe,
        "_records": records,
    }


def stats_inquiry(root: Path) -> dict[str, Any]:
    """Compute pass depth, kind breakdown, unique citations, and distillation sink totals."""
    v = validate_inquiry(root)
    records: list[dict[str, Any]] = v.pop("_records", [])
    by_kind = collections.Counter(r["kind"] for r in records)
    by_conf = collections.Counter(r["confidence"] for r in records)
    by_sink = collections.Counter(KIND_TO_SINK.get(r["kind"], "library") for r in records)
    max_pass_by_lane: dict[str, int] = {}
    max_wave_by_lane: dict[str, int] = {}
    unique_sources: set[str] = set()
    for r in records:
        ln = r["lane"]
        max_pass_by_lane[ln] = max(max_pass_by_lane.get(ln, 0), r["pass_num"])
        max_wave_by_lane[ln] = max(max_wave_by_lane.get(ln, 0), r["wave"])
        unique_sources.update(_extract_source_urls(r.get("primary_sources")))

    return {
        "ok": v["ok"],
        "root": v["root"],
        "subject": v["subject"],
        "scope": v["scope"],
        "backup_safe": v["backup_safe"],
        "backup_repo": v["backup_repo"],
        "total_records": v["total_records"],
        "lanes": {
            ln: {
                "records": cnt,
                "max_pass": max_pass_by_lane.get(ln, 0),
                "max_wave": max_wave_by_lane.get(ln, 0),
            }
            for ln, cnt in v["lanes"].items()
        },
        "by_kind": dict(by_kind),
        "by_confidence": dict(by_conf),
        "by_sink": dict(by_sink),
        "unique_primary_sources": len(unique_sources),
        "error_count": len(v["errors"]),
        "leak_count": len(v["leaks"]),
    }


# Leverage routing (fix for PR #215): every emitted `siso-leverage propose` must run as printed. Domains mirror
# control_plane.leverage.DOMAINS and targets are benchmark ids in leverage/benchmarks.jsonl (a test pins both).
# Order: a record's own leverage_domain/leverage_target when valid, else a keyword rule on title+claim, else the
# lane (folder name or id prefix), else the default. Never a <PLACEHOLDER>.
LEVERAGE_DOMAINS = frozenset({"ci-speed", "test-mutation", "token-burn", "code-discovery", "workflow-shortcuts",
                              "compute-cost", "cohesion-reliability", "machine-health", "outcomes"})
LEVERAGE_DOMAIN_BENCHMARK = {
    "ci-speed": "BM-CI-LEAF-SCOPE",
    "test-mutation": "BM-MUT-FLOOR-GAPS",
    "token-burn": "BM-TB-BOOT-TAX",
    "code-discovery": "BM-DISC-FIND-MS",
    "workflow-shortcuts": "BM-KIT-DISCOVER-M",
    "compute-cost": "BM-COST-GCP-IDLE",
    "cohesion-reliability": "BM-REFIX",
    "machine-health": "BM-MACH-DRIFT-ERR",
    "outcomes": "BM-OUTCOME-RECORD",
}
LEVERAGE_LANE_ROUTE = {  # lane folder or record-id prefix -> (domain, benchmark)
    "bedrock": ("cohesion-reliability", "BM-REFIX"),
    "BG": ("cohesion-reliability", "BM-REFIX"),
    "agent-kit": ("workflow-shortcuts", "BM-KIT-DISCOVER-M"),
    "AG": ("workflow-shortcuts", "BM-KIT-DISCOVER-M"),
    "ecosystem": ("cohesion-reliability", "BM-PRIM-ADOPT"),
    "EG": ("cohesion-reliability", "BM-PRIM-ADOPT"),
    "redteam-gold": ("cohesion-reliability", "BM-UNVERIFIED-HANDBACK"),
    "RT": ("cohesion-reliability", "BM-UNVERIFIED-HANDBACK"),
}
LEVERAGE_KEYWORD_ROUTE = (
    (re.compile(r"\bmutat(?:ion|ions|ant|ants)\b", re.I), "test-mutation"),
    (re.compile(r"\b(?:CI|continuous integration)\b|\bwall[- ]time\b"), "ci-speed"),
    (re.compile(r"\b(?:token burn|tokens? per|context window|prompt cache|cache miss|compaction)\b", re.I),
     "token-burn"),
    (re.compile(r"\b(?:codegraph|symbol lookup|code search)\b", re.I), "code-discovery"),
)
LEVERAGE_DEFAULT = ("cohesion-reliability", "BM-REFIX")


def leverage_route(rec: dict[str, Any]) -> tuple[str, str, str]:
    """(domain, benchmark_id, source) for one leverage-sink record; source is record|keyword|lane|default."""
    domain = str(rec.get("leverage_domain") or "").strip()
    target = str(rec.get("leverage_target") or "").strip()
    if domain in LEVERAGE_DOMAINS:
        return domain, target if re.fullmatch(r"BM-[A-Z0-9-]+", target) else LEVERAGE_DOMAIN_BENCHMARK[domain], "record"
    text = f"{rec.get('title', '')} {rec.get('claim', '')}"
    for pat, dom in LEVERAGE_KEYWORD_ROUTE:
        if pat.search(text):
            return dom, LEVERAGE_DOMAIN_BENCHMARK[dom], "keyword"
    lane = str(rec.get("lane") or "")
    prefix = str(rec.get("id") or "").split("-", 1)[0]
    hit = LEVERAGE_LANE_ROUTE.get(lane) or LEVERAGE_LANE_ROUTE.get(prefix)
    if hit:
        return hit[0], hit[1], "lane"
    return LEVERAGE_DEFAULT[0], LEVERAGE_DEFAULT[1], "default"


def _leverage_propose_cmd(rec: dict[str, Any], subject: str) -> str:
    title = rec["title"].strip()[:140]
    mech = rec["deep_reasoning"].strip().replace("\n", " ")[:320]
    ev = f"Distilled from inquiry '{subject}' ({rec['id']}, pass {rec['pass_num']}, {rec['lane']}): {rec['claim'][:220]}"
    domain, target, _ = leverage_route(rec)
    return (
        "siso-leverage propose "
        f"--title {shlex.quote(title)} "
        f"--domain {shlex.quote(domain)} "
        f"--target {shlex.quote(target)} "
        f"--mechanism {shlex.quote(mech)} "
        "--unmeasured --effort M "
        f"--scout {shlex.quote('gold-inquiry:' + rec['lane'])} "
        f"--evidence {shlex.quote(ev)}"
    )


def distill_inquiry(
    root: Path,
    out_md: Path | None = None,
    out_json: Path | None = None,
) -> dict[str, Any]:
    """Fail-closed 4-sink distillation: routes validated gold into actionable SISO sinks."""
    v = validate_inquiry(root)
    records: list[dict[str, Any]] = v.pop("_records", [])
    if not v["ok"]:
        return {
            "ok": False,
            "error": "validation failed; fix errors/leaks before distilling",
            "errors": v["errors"],
            "leaks": v["leaks"],
        }

    sinks: dict[str, list[dict[str, Any]]] = {
        "leverage": [],
        "objectives": [],
        "domain_memory": [],
        "library": [],
    }
    for rec in records:
        sink = rec.get("distill_target")
        if sink not in sinks:
            sink = KIND_TO_SINK.get(rec["kind"], "library")
        item = {
            "id": rec["id"],
            "lane": rec["lane"],
            "pass_num": rec["pass_num"],
            "kind": rec["kind"],
            "confidence": rec["confidence"],
            "title": rec["title"],
            "claim": rec["claim"],
            "steelman_objection": rec["steelman_objection"],
            "unlock_10x_1000x": rec["unlock_10x_1000x"],
            "primary_sources": _extract_source_urls(rec.get("primary_sources")),
        }
        if sink == "leverage":
            item["leverage_domain"], item["leverage_target"], item["leverage_route"] = leverage_route(rec)
            item["leverage_cmd"] = _leverage_propose_cmd(rec, v["subject"])
        sinks[sink].append(item)

    payload = {
        "schema": "siso.inquiry-distillation/1",
        "generated_at": utc_now(),
        "subject": v["subject"],
        "scope": v["scope"],
        "backup_safe": v["backup_safe"],
        "backup_repo": v["backup_repo"],
        "total_records": len(records),
        "counts": {k: len(val) for k, val in sinks.items()},
        "sinks": sinks,
    }

    md_lines = [
        f"# Distillation Queue · {v['subject']}",
        "",
        f"- **Generated:** `{payload['generated_at']}`",
        f"- **Scope:** `{v['scope']}` · **Backup to shared repo:** `{v['backup_repo'] if v['backup_safe'] else 'BLOCKED (client-private or empty)'}`",
        f"- **Validated records:** `{len(records)}` (`leverage={len(sinks['leverage'])}`, `objectives={len(sinks['objectives'])}`, `domain_memory={len(sinks['domain_memory'])}`, `library={len(sinks['library'])}`)",
        "",
        "## 1. Objectives Sink (Founder Approval Required -> `OBJECTIVES.md` / `GOALS/`)",
    ]
    if sinks["objectives"]:
        for it in sinks["objectives"]:
            md_lines.append(f"- **`{it['id']}` ({it['lane']} p{it['pass_num']}, {it['confidence']}): {it['title']}**")
            md_lines.append(f"  - *Claim:* {it['claim']}")
            md_lines.append(f"  - *10x–1,000x unlock:* {it['unlock_10x_1000x']}")
            md_lines.append(f"  - *Steelman objection:* {it['steelman_objection']}")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## 2. Leverage Atlas Sink (`siso-leverage propose --unmeasured`)"])
    if sinks["leverage"]:
        for it in sinks["leverage"]:
            md_lines.append(f"- **`{it['id']}` ({it['kind']}, {it['confidence']}): {it['title']}** — {it['claim']}")
            md_lines.append(f"  ```sh\n  {it['leverage_cmd']}\n  ```")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## 3. Domain Memory & Counter-Proof Sink (`<repo>/.agents/memory/` & `_data/advisors/`) "])
    if sinks["domain_memory"]:
        for it in sinks["domain_memory"]:
            md_lines.append(f"- **`{it['id']}` ({it['kind']}, {it['lane']} p{it['pass_num']}): {it['title']}** — {it['claim']}")
            md_lines.append(f"  - *Steelman objection:* {it['steelman_objection']}")
    else:
        md_lines.append("- *(none)*")

    md_lines.extend(["", "## 4. Great Library & Cross-Project Research Sink (`sisodias/siso-inquiries`)"])
    if sinks["library"]:
        for it in sinks["library"]:
            srcs = ", ".join(it["primary_sources"][:3]) or "none"
            md_lines.append(f"- **`{it['id']}` ({it['kind']}, {it['lane']} p{it['pass_num']}): {it['title']}** — {it['claim']} *(sources: {srcs})*")
    else:
        md_lines.append("- *(none)*")

    md_text = "\n".join(md_lines) + "\n"
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    return {"ok": True, "payload": payload, "markdown": md_text}
