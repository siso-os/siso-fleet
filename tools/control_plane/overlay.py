"""Private overlay discovery for portable fleet tools.

Portable code in `bin/`, `tools/`, `kit/`, and `rust/` must stay free of client,
partner, or personal-machine literals so it can be published and tested on
hosted public CI. Machine- or org-specific config lives in a private overlay
directory (`SISO_OVERLAY`), defaulting to the surrounding checkout when a
private `factory/` or `files/` tree is present.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

_DISABLED = frozenset({"", "0", "false", "none", "/dev/null"})
_REPO_ROOT = Path(__file__).resolve().parents[2]


def _has_private_tree(root: Path) -> bool:
    return (root / "factory").is_dir() or (root / "files").is_dir()


def overlay_root(repo_root: Path | None = None, *, local_only: bool = False) -> Path | None:
    """Return the active private overlay root, or None when running overlay-free."""
    raw = os.environ.get("SISO_OVERLAY")
    if raw is not None:
        cleaned = raw.strip()
        if cleaned.lower() in _DISABLED:
            return None
        return Path(cleaned).expanduser()

    base = Path(repo_root).resolve() if repo_root is not None else _REPO_ROOT
    if _has_private_tree(base):
        return base
    if local_only:
        return None

    home = Path.home()
    for candidate in (home / ".config/siso/overlay", home / "Projects/siso-os"):
        if candidate.is_dir() and (candidate.name == "overlay" or _has_private_tree(candidate)):
            return candidate
    return None


def overlay_path(rel_path: str, *, repo_root: Path | None = None, local_only: bool = False) -> Path | None:
    """Return an existing path inside the active overlay, or None if unavailable."""
    root = overlay_root(repo_root=repo_root, local_only=local_only)
    if root is None:
        return None
    target = root / rel_path
    return target if target.exists() else None


def load_overlay_json(
    rel_path: str,
    default=None,
    *,
    repo_root: Path | None = None,
    local_only: bool = False,
):
    """Load JSON from the active overlay; return `default` when absent, raise ValueError if corrupt."""
    target = overlay_path(rel_path, repo_root=repo_root, local_only=local_only)
    if target is None or not target.is_file():
        return default
    try:
        return json.loads(target.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid overlay JSON in {target}: {exc}") from exc
