"""SHA-256 deduplicator for workspace AGENTS.md injection (Magic-W4D Dim A).

Collapses duplicate AGENTS.md files across multi-worktree workspaces (e.g. T3's
494 worktrees) into ONE canonical copy per SHA-256 content hash, ordered
deterministically by content hash so the LLM KV-cache prefix stays 100% stable
across worktree additions and deletions.

Pure Python 3 stdlib. Entry point: bin/siso-agents-dedupe.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

DEFAULT_FILENAMES = ("AGENTS.md",)
SKIP_DIRS = frozenset({
    ".git",
    "node_modules",
    ".next",
    "dist",
    "build",
    "target",
    "__pycache__",
    ".venv",
    "venv",
})
BYTES_PER_TOKEN = 4
EXIT_USAGE = 2


def _parse_filenames(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return DEFAULT_FILENAMES
    names = tuple(part.strip() for part in raw.split(",") if part.strip())
    return names or DEFAULT_FILENAMES


def _scan_dir(root: str, filenames: tuple[str, ...], max_depth: int) -> list[str]:
    """Walk `root` up to `max_depth` without following symlinks and collect matching files."""
    found: list[str] = []
    root_abs = os.path.abspath(os.path.expanduser(root))
    if not os.path.isdir(root_abs):
        return found
    wanted = set(filenames)

    def _walk(cur: str, depth: int) -> None:
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.is_symlink():
                continue
            if entry.is_file(follow_symlinks=False):
                if entry.name in wanted:
                    found.append(os.path.abspath(entry.path))
            elif entry.is_dir(follow_symlinks=False):
                if depth < max_depth and entry.name not in SKIP_DIRS:
                    _walk(entry.path, depth + 1)

    _walk(root_abs, 0)
    return found


def discover_agents_files(
    paths: list[str] | None = None,
    *,
    audit_worktrees: str | None = None,
    filenames: tuple[str, ...] = DEFAULT_FILENAMES,
    max_depth: int = 3,
) -> list[str]:
    """Resolve workspace roots, explicit AGENTS.md paths, and an optional worktrees tree."""
    discovered: list[str] = []
    seen: set[str] = set()

    def _add(p: str) -> None:
        norm = os.path.abspath(os.path.expanduser(p))
        if norm not in seen:
            seen.add(norm)
            discovered.append(norm)

    for raw in paths or []:
        expanded = os.path.abspath(os.path.expanduser(raw))
        if os.path.isfile(expanded):
            _add(expanded)
        elif os.path.isdir(expanded):
            for fn in filenames:
                candidate = os.path.join(expanded, fn)
                if os.path.isfile(candidate):
                    _add(candidate)
        else:
            # Keep nonexistent explicit file paths so callers see them reported in `skipped`.
            _add(expanded)

    if audit_worktrees:
        for p in _scan_dir(audit_worktrees, filenames, max_depth=max_depth):
            _add(p)

    return sorted(discovered)


def _repo_hint(path: str) -> str:
    """Best-effort stable repo label from `.../<repo>/<worktree>/AGENTS.md` or `<repo>/AGENTS.md`."""
    parts = Path(path).parts
    if len(parts) >= 3:
        parent = parts[-2]
        grandparent = parts[-3]
        if parent.startswith(("t3-", "feat-", "fix-", "chore-", "worktree-")):
            return grandparent
        return parent
    if len(parts) >= 2:
        return parts[-2]
    return ""


def render_canonical_bundle(groups: list[dict], contents_by_hash: dict[str, bytes]) -> str:
    """Render ONE canonical copy per unique SHA-256 in deterministic hash-sorted order.

    Headers intentionally contain ONLY content hash and byte size — never volatile
    worktree directory paths or duplicate counts — so the resulting KV-cache prefix
    stays 100% byte-identical as worktrees are added or removed.
    """
    blocks: list[str] = []
    for g in groups:
        digest = g["sha256"]
        raw = contents_by_hash[digest]
        text = raw.decode("utf-8", errors="replace").rstrip("\n")
        header = f"<!-- siso-agents-dedupe sha256:{digest[:16]} bytes:{g['bytes']} -->"
        blocks.append(f"{header}\n{text}\n")
    return "\n".join(blocks)


def dedupe_agents_files(
    file_paths: list[str],
    *,
    include_content: bool = False,
) -> dict:
    """Hash and group identical AGENTS.md files, keeping one canonical copy per SHA-256."""
    by_hash: dict[str, list[str]] = {}
    contents_by_hash: dict[str, bytes] = {}
    skipped: list[dict[str, str]] = []
    total_files = 0
    total_bytes = 0

    for path in sorted(set(file_paths)):
        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            skipped.append({"path": path, "error": str(exc)})
            continue
        digest = hashlib.sha256(data).hexdigest()
        total_files += 1
        total_bytes += len(data)
        by_hash.setdefault(digest, []).append(path)
        if digest not in contents_by_hash:
            contents_by_hash[digest] = data

    # Deterministic content-hash ordering guarantees KV-prefix stability across worktree churn.
    groups: list[dict] = []
    unique_bytes = 0
    for digest in sorted(by_hash):
        paths_for_hash = sorted(by_hash[digest])
        size = len(contents_by_hash[digest])
        count = len(paths_for_hash)
        dup_count = count - 1
        saved_b = size * dup_count
        unique_bytes += size
        hints = sorted({h for h in (_repo_hint(p) for p in paths_for_hash) if h})
        entry: dict = {
            "sha256": digest,
            "short_hash": digest[:16],
            "bytes": size,
            "est_tokens": size // BYTES_PER_TOKEN,
            "count": count,
            "duplicate_count": dup_count,
            "saved_bytes": saved_b,
            "saved_tokens": saved_b // BYTES_PER_TOKEN,
            "canonical_path": paths_for_hash[0],
            "paths": paths_for_hash,
            "repo_hints": hints,
        }
        if include_content:
            entry["content"] = contents_by_hash[digest].decode("utf-8", errors="replace")
        groups.append(entry)

    bundle = render_canonical_bundle(groups, contents_by_hash)
    kv_prefix_sha256 = hashlib.sha256(bundle.encode("utf-8")).hexdigest()
    saved_bytes = total_bytes - unique_bytes
    savings_pct = round((saved_bytes / total_bytes) * 100.0, 2) if total_bytes else 0.0

    return {
        "schema": "siso.agents-dedupe/1",
        "ordering": "sha256-asc",
        "total_files": total_files,
        "unique_hashes": len(groups),
        "duplicate_files": total_files - len(groups),
        "total_bytes": total_bytes,
        "unique_bytes": unique_bytes,
        "saved_bytes": saved_bytes,
        "savings_pct": savings_pct,
        "est_tokens_before": total_bytes // BYTES_PER_TOKEN,
        "est_tokens_after": unique_bytes // BYTES_PER_TOKEN,
        "saved_tokens": saved_bytes // BYTES_PER_TOKEN,
        "token_note": f"ESTIMATE at {BYTES_PER_TOKEN} bytes/token",
        "kv_prefix_sha256": kv_prefix_sha256,
        "groups": groups,
        "skipped": skipped,
        "_bundle": bundle,
    }


def format_human(report: dict) -> str:
    lines = [
        f"siso-agents-dedupe: {report['total_files']} files -> {report['unique_hashes']} unique "
        f"({report['duplicate_files']} duplicates collapsed)",
        f"bytes: {report['total_bytes']:,} -> {report['unique_bytes']:,} "
        f"(saved {report['saved_bytes']:,} B / {report['savings_pct']:.1f}%)",
        f"est. tokens: {report['est_tokens_before']:,} -> {report['est_tokens_after']:,} "
        f"(saved ~{report['saved_tokens']:,} tokens; {report['token_note']})",
        f"kv_prefix_sha256: {report['kv_prefix_sha256'][:16]} (ordering={report['ordering']})",
    ]
    for g in report["groups"]:
        hint = ",".join(g["repo_hints"][:3]) or "-"
        lines.append(
            f"  {g['short_hash']}  x{g['count']:<3d}  {g['bytes']:>7,} B  "
            f"saved {g['saved_bytes']:>8,} B  [{hint}]  {g['canonical_path']}"
        )
    if report["skipped"]:
        lines.append(f"skipped: {len(report['skipped'])} unreadable path(s)")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="siso-agents-dedupe",
        description="Deduplicate workspace AGENTS.md injections by SHA-256 with KV-stable ordering.",
    )
    ap.add_argument("paths", nargs="*", help="Workspace directories or explicit AGENTS.md file paths.")
    ap.add_argument("--audit-worktrees", metavar="DIR", help="Scan a worktrees directory (e.g. ~/.t3/worktrees).")
    ap.add_argument("--max-depth", type=int, default=3, help="Max scan depth for --audit-worktrees (default: 3).")
    ap.add_argument("--filenames", default="AGENTS.md", help="Comma-separated filenames to match (default: AGENTS.md).")
    ap.add_argument("--json", action="store_true", help="Print structured JSON report.")
    ap.add_argument("--emit", action="store_true", help="Emit the deduplicated KV-stable AGENTS.md bundle.")
    ap.add_argument("--include-content", action="store_true", help="Include file content in --json groups.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if not args.paths and not args.audit_worktrees:
        ap.print_usage(sys.stderr)
        print("siso-agents-dedupe: pass one or more paths or --audit-worktrees DIR", file=sys.stderr)
        return EXIT_USAGE
    if args.max_depth < 0:
        print("siso-agents-dedupe: --max-depth must be >= 0", file=sys.stderr)
        return EXIT_USAGE
    if args.audit_worktrees and not os.path.isdir(os.path.expanduser(args.audit_worktrees)):
        print(f"siso-agents-dedupe: --audit-worktrees directory not found: {args.audit_worktrees}", file=sys.stderr)
        return EXIT_USAGE

    filenames = _parse_filenames(args.filenames)
    files = discover_agents_files(
        args.paths,
        audit_worktrees=args.audit_worktrees,
        filenames=filenames,
        max_depth=args.max_depth,
    )
    report = dedupe_agents_files(files, include_content=args.include_content)
    bundle = report.pop("_bundle")

    if args.emit:
        sys.stdout.write(bundle)
        return 0
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=False))
        return 0
    print(format_human(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
