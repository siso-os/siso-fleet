"""Deterministic Read-Budget Guard (Magic-W4D Dim A).

Flags oversized whole-file Read payloads (>16 KB without a StartLine/EndLine or
offset/limit window) and recommends exact windowed slices plus `siso-codegraph`
(for code files) or `siso vault find` (for docs/notes/data files).

Pure Python 3 stdlib. Never reads secret/credential paths.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

DEFAULT_MAX_BYTES = 16 * 1024
DEFAULT_WINDOW_LINES = 200
COUNT_LIMIT_BYTES = 8 * 1024 * 1024
SIG_LIMIT_BYTES = 256 * 1024
BYTES_PER_TOKEN = 4

CODE_EXT = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts",
    ".go", ".rs", ".java", ".kt", ".swift", ".rb", ".php", ".c", ".h",
    ".cc", ".cpp", ".hpp", ".cs", ".scala", ".lua", ".sh", ".vue",
    ".svelte", ".sql", ".dart", ".m", ".mm", ".ex", ".exs", ".zig",
})
DOC_EXT = frozenset({
    ".md", ".mdx", ".txt", ".rst", ".json", ".jsonl", ".yaml", ".yml",
    ".toml", ".tsv", ".csv", ".log", ".html", ".xml",
})
SECRET_PATH_RE = re.compile(
    r"(?:^|/)(?:\.env[^/]*|\.credentials|\.ssh|\.gnupg|\.aws|secrets?|credentials?|id_[a-z0-9]+)"
    r"(?:/|$)|\.(?:pem|key|p12|pfx|keystore)$|secret|credential|token|passw",
    re.I,
)
SIG_RE = re.compile(
    rb"^[ \t]*(?:export[ \t]+(?:default[ \t]+)?)?(?:public[ \t]+|private[ \t]+|static[ \t]+|"
    rb"pub(?:\([^)]*\))?[ \t]+|abstract[ \t]+)*(?:async[ \t]+)?(?:def|class|function\*?|func|fn|"
    rb"interface|struct|enum|trait|impl|type)[ \t]+([A-Za-z_$][\w$]*)",
    re.M,
)


def is_secret_path(path: str) -> bool:
    return bool(SECRET_PATH_RE.search(path))


def _extract_signatures(data: bytes, limit: int = 8) -> list[dict]:
    found: list[dict] = []
    for match in SIG_RE.finditer(data):
        line_no = data.count(b"\n", 0, match.start()) + 1
        found.append({
            "line": line_no,
            "symbol": match.group(1).decode("utf-8", errors="replace"),
            "snippet": match.group(0).decode("utf-8", errors="replace").strip()[:100],
        })
        if len(found) >= limit:
            break
    return found


def _normalize_input(
    payload_or_path: str | dict,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    offset: int | None = None,
    limit: int | None = None,
) -> tuple[str, int | None, int | None, int | None, int | None]:
    if isinstance(payload_or_path, dict):
        inner = payload_or_path.get("tool_input") if isinstance(payload_or_path.get("tool_input"), dict) else payload_or_path
        path = inner.get("Path") or inner.get("file_path") or inner.get("path") or ""
        s_line = inner.get("StartLine", inner.get("start_line", start_line))
        e_line = inner.get("EndLine", inner.get("end_line", end_line))
        off = inner.get("offset", offset)
        lim = inner.get("limit", limit)
        return str(path), s_line, e_line, off, lim
    return str(payload_or_path or ""), start_line, end_line, offset, limit


def inspect_read(
    payload_or_path: str | dict,
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    offset: int | None = None,
    limit: int | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    window_lines: int = DEFAULT_WINDOW_LINES,
) -> dict:
    """Inspect a Read request and flag unwindowed reads exceeding `max_bytes`."""
    path, s_line, e_line, off, lim = _normalize_input(
        payload_or_path,
        start_line=start_line,
        end_line=end_line,
        offset=offset,
        limit=limit,
    )
    if not path:
        return {"schema": "siso.read-guard/1", "flagged": False, "reason": "empty_path", "path": ""}

    if s_line is not None or e_line is not None or off is not None or lim is not None:
        return {
            "schema": "siso.read-guard/1",
            "flagged": False,
            "reason": "windowed",
            "path": path,
            "max_bytes": max_bytes,
        }

    if is_secret_path(path):
        return {
            "schema": "siso.read-guard/1",
            "flagged": False,
            "reason": "secret_path_skipped",
            "path": path,
            "max_bytes": max_bytes,
        }

    expanded = os.path.expanduser(path)
    try:
        st = os.stat(expanded)
    except OSError:
        return {
            "schema": "siso.read-guard/1",
            "flagged": False,
            "reason": "not_found",
            "path": path,
            "max_bytes": max_bytes,
        }
    if not os.path.isfile(expanded):
        return {
            "schema": "siso.read-guard/1",
            "flagged": False,
            "reason": "not_a_file",
            "path": path,
            "max_bytes": max_bytes,
        }

    size = st.st_size
    if size <= max_bytes:
        return {
            "schema": "siso.read-guard/1",
            "flagged": False,
            "reason": "within_budget",
            "path": path,
            "size_bytes": size,
            "max_bytes": max_bytes,
            "est_tokens": size // BYTES_PER_TOKEN,
        }

    ext = os.path.splitext(expanded)[1].lower()
    file_kind = "code" if ext in CODE_EXT else ("doc" if ext in DOC_EXT else "other")
    total_lines: int | None = None
    sigs: list[dict] = []
    if size <= COUNT_LIMIT_BYTES:
        try:
            with open(expanded, "rb") as fh:
                data = fh.read()
            total_lines = data.count(b"\n") + (0 if data.endswith(b"\n") else 1) if data else 0
            if file_kind == "code" and size <= SIG_LIMIT_BYTES:
                sigs = _extract_signatures(data)
        except OSError:
            pass

    end_rec = min(total_lines, window_lines) if total_lines is not None and total_lines > 0 else window_lines
    recommended_window = {
        "StartLine": 1,
        "EndLine": end_rec,
        "offset": 1,
        "limit": end_rec,
    }

    stem = os.path.splitext(os.path.basename(expanded))[0]
    recommended_commands: list[str] = []
    if file_kind == "code":
        first_sym = sigs[0]["symbol"] if sigs else stem
        recommended_commands.append(f"siso-codegraph find {first_sym}")
        recommended_commands.append(f"siso-codegraph slice {os.path.basename(expanded)}:{first_sym}")
    else:
        recommended_commands.append(f"siso vault find {stem}")
        recommended_commands.append(f"siso-codegraph find {stem}")

    lines_desc = f"{total_lines:,} lines, " if total_lines is not None else ""
    est_tokens = size // BYTES_PER_TOKEN
    msg = (
        f"read-guard: {os.path.basename(expanded)} is {lines_desc}{size:,} B "
        f"(~{est_tokens:,} tokens > {max_bytes:,} B budget) without StartLine/EndLine. "
        f"Use StartLine=1, EndLine={end_rec} or run: {' | '.join(recommended_commands)}"
    )

    return {
        "schema": "siso.read-guard/1",
        "flagged": True,
        "reason": "oversized_unwindowed_read",
        "path": path,
        "file_kind": file_kind,
        "size_bytes": size,
        "max_bytes": max_bytes,
        "est_tokens": est_tokens,
        "total_lines": total_lines,
        "signatures": sigs,
        "recommended_window": recommended_window,
        "recommended_commands": recommended_commands,
        "message": msg,
    }


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="read_guard",
        description="Flag oversized Read payloads (>16 KB without StartLine/EndLine) and suggest slices/lookups.",
    )
    ap.add_argument("path", nargs="?", help="File path to check.")
    ap.add_argument("--payload-json", help="JSON Read tool payload (e.g. '{\"Path\":\"...\",\"StartLine\":1}').")
    ap.add_argument("--start-line", type=int, default=None, help="StartLine parameter if set.")
    ap.add_argument("--end-line", type=int, default=None, help="EndLine parameter if set.")
    ap.add_argument("--offset", type=int, default=None, help="offset parameter if set.")
    ap.add_argument("--limit", type=int, default=None, help="limit parameter if set.")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Max unwindowed bytes (default: 16384).")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    ap.add_argument("--fail-on-flag", action="store_true", help="Exit 1 when an oversized Read is flagged.")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.payload_json:
        try:
            payload = json.loads(args.payload_json)
        except ValueError as exc:
            print(f"read-guard: invalid --payload-json: {exc}", file=sys.stderr)
            return 2
        result = inspect_read(payload, max_bytes=args.max_bytes)
    elif args.path:
        result = inspect_read(
            args.path,
            start_line=args.start_line,
            end_line=args.end_line,
            offset=args.offset,
            limit=args.limit,
            max_bytes=args.max_bytes,
        )
    else:
        ap.print_usage(sys.stderr)
        print("read-guard: provide a path or --payload-json", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(result, indent=2))
    elif result.get("flagged"):
        print(result["message"])
    else:
        print(f"read-guard: ok ({result['reason']}) {result.get('path', '')}".strip())

    if args.fail_on_flag and result.get("flagged"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
