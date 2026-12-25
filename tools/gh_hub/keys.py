"""Cache keys, and the check that a cache file is what its name says.

A key covers everything that can change an answer: method, path, query, who asks (a fingerprint, never the token) and the
headers GitHub varies on. Two scopes never share an entry, so a private answer cannot reach a caller who may not see it.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess

FIELDS = ("method", "path", "query", "scope", "variant")
# Headers that change the body GitHub sends back. Anything else a client sends does not split the cache.
VARIANT_HEADERS = ("accept", "graphql-features", "x-github-api-version", "x-github-next-global-id")


def fingerprint(kind: str, identity: str) -> str:
    """Names a credential without holding it. An App's identity is its installation, because its token changes every hour."""
    return hashlib.sha256(f"{kind}\n{identity}".encode()).hexdigest()[:32]


def variant_of(headers) -> str:
    got = {name.lower(): value.strip() for name, value in headers.items()}
    return "&".join(f"{name}={got[name]}" for name in VARIANT_HEADERS if got.get(name))


def canonical_query(query: str) -> str:
    """Parameters in name order. Repeats of one name keep their order, because there the order means something."""
    return "&".join(sorted((part for part in query.split("&") if part), key=lambda part: part.split("=", 1)[0].encode()))


def cache_key(method: str, path: str, query: str, scope: str, variant: str = "") -> str:
    parts = (method.upper(), path, canonical_query(query), scope, variant)
    # Each part carries its length, so no two different requests can spell the same text.
    return hashlib.sha256("".join(f"{len(part.encode())}:{part}\n" for part in parts).encode()).hexdigest()


def index_lines(text: str) -> str:
    """JSON lines of entry heads in, `key<TAB>etag` lines out. blood/ghkey.blood does the same, byte for byte."""
    out = []
    for line in filter(None, text.split("\n")):
        head = json.loads(line)
        out.append(f"{cache_key(*(head[field] for field in FIELDS))}\t{head['etag']}\n")
    return "".join(out)


def blood_helper() -> str | None:
    """The compiled helper, if this machine has one. Intel Macs cannot run Blood, and nothing needs it."""
    path = os.environ.get("SISO_GH_HUB_BLOOD") or shutil.which("siso-ghkey")
    return path if path and os.access(path, os.X_OK) else None


def index(text: str) -> tuple[str, str]:
    """`index_lines` through the Blood helper where there is one; any trouble there falls back to Python. Returns (lines, engine)."""
    helper = blood_helper()
    if helper and text:
        try:
            done = subprocess.run([helper], input=text.encode(), capture_output=True, timeout=30)
            if done.returncode == 0 and done.stdout.count(b"\n") == text.count("\n"):
                return done.stdout.decode(), "blood"
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            pass
    return index_lines(text), "python"
