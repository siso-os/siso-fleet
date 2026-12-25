"""Deterministic LRU Auto-GC for ~/.cache/siso-spill (Magic-W4D Dim A).

Enforces a hard byte cap (default 200 MB) on the siso-spill cache directory via
deterministic LRU eviction (oldest mtime first, lexicographic filename tie-break)
while keeping the newest handles and `.meter.jsonl` intact.

Safety guarantees:
  - Refuses path traversal (`..` segments) and symlinked target directories.
  - Refuses dangerous system roots (`/`, `$HOME`, `/etc`, `/usr`, `/tmp`, ...).
  - Never touches symlinks, subdirectories, or any path resolving outside the
    validated spill directory.

Pure Python 3 stdlib.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

DEFAULT_MAX_MB = 200.0
PROTECTED_NAMES = frozenset({".meter.jsonl"})
FORBIDDEN_RESOLVED_DIRS = frozenset({
    "/",
    "/bin",
    "/sbin",
    "/etc",
    "/usr",
    "/var",
    "/tmp",
    "/private/tmp",
    "/private/var",
    "/private/etc",
    "/System",
    "/Library",
    "/Applications",
})
EXIT_USAGE = 2


def default_spill_dir() -> str:
    return os.environ.get("SISO_SPILL_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "siso-spill")


def validate_spill_dir(raw_path: str) -> str:
    """Validate and resolve a spill directory path. Raises ValueError on unsafe paths."""
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise ValueError("spill directory path must be non-empty")
    raw_clean = raw_path.strip()
    # Reject explicit path traversal segments before expansion/normalization.
    if ".." in Path(raw_clean).parts:
        raise ValueError(f"path traversal ('..') is refused: {raw_clean}")
    expanded = os.path.expanduser(raw_clean)
    if ".." in Path(expanded).parts:
        raise ValueError(f"path traversal ('..') is refused: {expanded}")
    # Refuse a symlinked target directory itself so GC can never be redirected.
    norm_no_trailing = expanded.rstrip(os.sep) or os.sep
    if os.path.islink(norm_no_trailing):
        raise ValueError(f"symlinked spill directory is refused: {raw_clean}")
    resolved = os.path.realpath(norm_no_trailing)
    home_resolved = os.path.realpath(os.path.expanduser("~"))
    if resolved in FORBIDDEN_RESOLVED_DIRS or resolved == home_resolved:
        raise ValueError(f"refusing to run spill GC on protected directory: {resolved}")
    return resolved


def _is_inside_dir(candidate_path: str, resolved_root: str) -> bool:
    """True only when `candidate_path` resolves strictly inside `resolved_root`."""
    try:
        cand_real = os.path.realpath(candidate_path)
    except OSError:
        return False
    prefix = resolved_root.rstrip(os.sep) + os.sep
    return cand_real.startswith(prefix) and os.path.dirname(cand_real) == resolved_root.rstrip(os.sep)


def enforce_cap(
    spill_dir: str | None = None,
    *,
    max_mb: float = DEFAULT_MAX_MB,
    max_bytes: int | None = None,
    dry_run: bool = False,
) -> dict:
    """Enforce a hard byte ceiling on `spill_dir` by evicting oldest handles first."""
    target = validate_spill_dir(default_spill_dir() if spill_dir is None else spill_dir)
    if max_bytes is not None:
        cap = int(max_bytes)
    else:
        cap = int(float(max_mb) * 1024 * 1024)
    if cap < 0:
        raise ValueError("cap must be >= 0 bytes")

    if not os.path.exists(target):
        return {
            "schema": "siso.spill-gc/1",
            "dir": target,
            "exists": False,
            "dry_run": bool(dry_run),
            "max_bytes": cap,
            "max_mb": round(cap / (1024 * 1024), 4),
            "bytes_before": 0,
            "bytes_after": 0,
            "reclaimed_bytes": 0,
            "files_before": 0,
            "files_after": 0,
            "evicted_count": 0,
            "kept_count": 0,
            "evicted": [],
            "kept_newest": [],
        }

    if not os.path.isdir(target):
        raise ValueError(f"spill path is not a directory: {target}")

    # Gather ONLY direct regular files inside `target`; skip symlinks, dirs, and `.meter.jsonl`.
    candidates: list[tuple[int, int, str, int, str]] = []
    for entry in os.scandir(target):
        name = entry.name
        if name in PROTECTED_NAMES:
            continue
        if entry.is_symlink():
            continue
        if not entry.is_file(follow_symlinks=False):
            continue
        if not _is_inside_dir(entry.path, target):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        # Evict leftover `.tmp-*` scratch files before content-addressed handles;
        # within each tier, evict oldest mtime_ns first with lexicographic tie-break.
        tier = 0 if name.startswith(".tmp-") else 1
        candidates.append((tier, st.st_mtime_ns, name, st.st_size, entry.path))

    # Deterministic oldest-first order.
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    bytes_before = sum(item[3] for item in candidates)
    files_before = len(candidates)
    remaining_bytes = bytes_before
    evicted: list[dict] = []
    kept: list[tuple[int, int, str, int, str]] = []

    for item in candidates:
        tier, mtime_ns, name, size, path = item
        if remaining_bytes > cap:
            if not dry_run:
                try:
                    # Double-check containment immediately before unlinking.
                    if not os.path.islink(path) and _is_inside_dir(path, target):
                        os.unlink(path)
                except OSError:
                    kept.append(item)
                    continue
            remaining_bytes -= size
            evicted.append({
                "name": name,
                "bytes": size,
                "mtime": round(mtime_ns / 1_000_000_000, 3),
            })
        else:
            kept.append(item)

    # Newest kept files first for quick inspection.
    kept_newest = [item[2] for item in sorted(kept, key=lambda x: (-x[1], x[2]))[:10]]
    reclaimed = bytes_before - remaining_bytes

    return {
        "schema": "siso.spill-gc/1",
        "dir": target,
        "exists": True,
        "dry_run": bool(dry_run),
        "max_bytes": cap,
        "max_mb": round(cap / (1024 * 1024), 4),
        "bytes_before": bytes_before,
        "bytes_after": remaining_bytes,
        "reclaimed_bytes": reclaimed,
        "files_before": files_before,
        "files_after": len(kept),
        "evicted_count": len(evicted),
        "kept_count": len(kept),
        "evicted": evicted,
        "kept_newest": kept_newest,
    }


def format_human(report: dict) -> str:
    mode = "dry-run" if report["dry_run"] else "applied"
    mb_before = report["bytes_before"] / (1024 * 1024)
    mb_after = report["bytes_after"] / (1024 * 1024)
    mb_reclaimed = report["reclaimed_bytes"] / (1024 * 1024)
    return (
        f"siso-spill-gc ({mode}): {report['dir']} | "
        f"{mb_before:.2f} MB -> {mb_after:.2f} MB (cap {report['max_mb']:.2f} MB) | "
        f"evicted {report['evicted_count']} files ({mb_reclaimed:.2f} MB), kept {report['kept_count']}"
    )


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="spill_gc",
        description="Deterministic LRU cap enforcer for ~/.cache/siso-spill (default 200 MB).",
    )
    ap.add_argument("--dir", dest="spill_dir", default=None, help="Spill directory (default: $SISO_SPILL_DIR or ~/.cache/siso-spill).")
    ap.add_argument("--max-mb", type=float, default=float(os.environ.get("SISO_SPILL_MAX_MB", str(DEFAULT_MAX_MB))),
                    help="Maximum cache size in MB (default: 200).")
    ap.add_argument("--max-bytes", type=int, default=None, help="Exact maximum cache size in bytes (overrides --max-mb).")
    ap.add_argument("--dry-run", action="store_true", help="Plan evictions without deleting any files.")
    ap.add_argument("--json", action="store_true", help="Emit JSON summary.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        report = enforce_cap(
            args.spill_dir,
            max_mb=args.max_mb,
            max_bytes=args.max_bytes,
            dry_run=args.dry_run,
        )
    except ValueError as exc:
        print(f"siso-spill-gc: error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
