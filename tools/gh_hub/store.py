"""Answers kept with their ETag, in memory and on disk. The hub asks GitHub about each one before it is used again."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from . import keys

MAX_BODY = 8 << 20
KEY = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class Entry:
    head: dict           # keys.FIELDS and the etag
    headers: dict        # what the client got the first time, without the rate-limit headers
    body: bytes = field(repr=False)

    @property
    def etag(self) -> str:
        return self.head["etag"]


class Store:
    def __init__(self, folder: Path, memory_bytes: int = 64 << 20, disk_bytes: int = 256 << 20):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        self.memory_bytes, self.disk_bytes = memory_bytes, disk_bytes
        self.lock = threading.Lock()
        self.memory: OrderedDict[str, Entry] = OrderedDict()
        self.used = 0
        self.writes = 0

    def file(self, key: str) -> Path:
        return self.folder / key[:2] / key

    def get(self, key: str) -> Entry | None:
        with self.lock:
            if key in self.memory:
                self.memory.move_to_end(key)
                return self.memory[key]
        entry = self._read(self.file(key))
        if entry:
            self._remember(key, entry)
        return entry

    def has(self, key: str) -> bool:
        with self.lock:
            if key in self.memory:
                return True
        return self.file(key).exists()

    def put(self, key: str, entry: Entry) -> None:
        if len(entry.body) > MAX_BODY:
            return
        self._remember(key, entry)
        file = self.file(key)
        file.parent.mkdir(exist_ok=True, mode=0o700)
        head = json.dumps({**entry.head, "headers": entry.headers, "sha256": hashlib.sha256(entry.body).hexdigest()})
        handle, name = tempfile.mkstemp(dir=file.parent)   # 0600 by itself
        try:
            with os.fdopen(handle, "wb") as out:
                out.write(head.encode() + b"\n" + entry.body)
            os.replace(name, file)
        except OSError:   # a full disk costs the saving, never the answer
            Path(name).unlink(missing_ok=True)
        with self.lock:
            self.writes += 1
            due = self.writes % 500 == 0
        if due:
            self.trim()

    def _remember(self, key: str, entry: Entry) -> None:
        with self.lock:
            old = self.memory.pop(key, None)
            self.used += len(entry.body) - (len(old.body) if old else 0)
            self.memory[key] = entry
            while self.used > self.memory_bytes and len(self.memory) > 1:
                self.used -= len(self.memory.popitem(last=False)[1].body)

    @staticmethod
    def _read(file: Path) -> Entry | None:
        """None for a file that is missing, cut short or damaged: it is asked for again."""
        try:
            line, _, body = file.read_bytes().partition(b"\n")
            head = json.loads(line)
            if hashlib.sha256(body).hexdigest() != head.pop("sha256"):
                return None
            return Entry(headers=head.pop("headers"), body=body, head={name: head[name] for name in (*keys.FIELDS, "etag")})
        except (OSError, ValueError, KeyError, AttributeError):
            return None

    def files(self) -> list[Path]:
        return [file for file in self.folder.glob("??/*") if file.is_file()]

    def trim(self) -> int:
        """Oldest first, down to the disk limit. Returns how many went."""
        rows = []
        for file in self.files():
            try:
                stat = file.stat()
            except OSError:
                continue
            rows.append((stat.st_mtime, stat.st_size, file))
        size, gone = sum(row[1] for row in rows), 0
        for _, bytes_, file in sorted(rows, key=lambda row: row[0]):
            if size <= self.disk_bytes:
                break
            file.unlink(missing_ok=True)
            size, gone = size - bytes_, gone + 1
        return gone

    def verify(self) -> dict:
        """Drops every file whose content does not make the key it is named after, then trims."""
        good, bad = [], 0
        for file in self.files():
            entry = self._read(file) if KEY.fullmatch(file.name) else None
            if entry:
                good.append((file, json.dumps(entry.head)))
            else:
                file.unlink(missing_ok=True)
                bad += 1
        lines, engine = keys.index("".join(f"{head}\n" for _, head in good))
        for (file, _), line in zip(good, lines.splitlines()):
            if line.split("\t", 1)[0] != file.name:
                file.unlink(missing_ok=True)
                bad += 1
        return {"checked": len(good), "dropped": bad, "trimmed": self.trim(), "engine": engine}
