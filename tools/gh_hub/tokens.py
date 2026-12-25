"""Which credential pays for a call, and how much each has left.

GitHub App tokens go first, because each installation has an hourly limit of its own. The login goes last, and its last
RESERVE calls are kept for merges and other writes. When GitHub says "secondary rate limit" the whole pool stops reading:
that answer means slow down, and moving to the next token instead is what gets an account banned.
"""
from __future__ import annotations

import base64
import json
import os
import re
import stat
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .keys import fingerprint

RESERVE = 200        # of the login's 5,000, for writes
READS = frozenset({"actions", "administration", "checks", "contents", "issues", "pull_requests", "statuses"})   # what a general App may read
APP_FLOOR = 50       # an App this low hands over to the next one
SECRET = re.compile(r"gh[a-z]_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{10,}|eyJ[\w-]{10,}\.[\w-]+\.[\w-]+"
                    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S)


def redact(text: str) -> str:
    return SECRET.sub("<secret>", str(text))


class NoToken(Exception):
    """Nothing in the pool may pay for this call now."""

    def __init__(self, message: str, retry_at: float):
        super().__init__(message)
        self.retry_at = retry_at


@dataclass
class Budget:
    limit: int = 5000
    remaining: int = 5000
    reset: float = 0.0

    def above(self, floor: int) -> bool:
        """More left than the floor, which shrinks with the limit: search allows 30 a minute, not 5,000 an hour."""
        return self.remaining > floor * min(self.limit, 5000) // 5000


@dataclass(eq=False)
class Token:
    name: str
    kind: str                       # "app" or "login"
    scope: str                      # fingerprint: safe to write down
    owner: str = ""                 # the account an App is installed on, in small letters
    secret: str = field(default="", repr=False)
    expires: float = float("inf")
    app: dict = field(default_factory=dict, repr=False)
    reads: frozenset = frozenset()  # what GitHub lets an App read; empty when its file does not say, and then it is tried
    budgets: dict = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    minting: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def budget(self, resource: str) -> Budget:
        with self.lock:
            budget = self.budgets.setdefault(resource, Budget())
            if budget.reset and budget.reset <= time.time():   # a new hour began
                budget.remaining, budget.reset = budget.limit, 0.0
            return budget

    def saw(self, headers) -> None:
        """Learns from the rate-limit headers of any answer. Answers overtake each other, so inside one hour the lowest number wins."""
        try:
            limit, remaining, reset = (int(headers["x-ratelimit-" + name]) for name in ("limit", "remaining", "reset"))
        except (KeyError, TypeError, ValueError):
            return
        budget = self.budget(headers.get("x-ratelimit-resource") or "core")
        with self.lock:
            if reset > budget.reset + 5:
                budget.remaining = remaining
            elif reset >= budget.reset - 5:
                budget.remaining = min(budget.remaining, remaining)
            else:
                return
            budget.limit, budget.reset = limit, max(reset, budget.reset)


def login_token(secret: str) -> Token:
    return Token("login", "login", fingerprint("login", secret), secret=secret)


class Pool:
    def __init__(self, login: Token | None, apps: list[Token] = (), mint=None):
        self.login, self.apps, self.mint = login, list(apps), mint
        self.quiet_until, self.strikes = 0.0, 0

    def tokens(self) -> list[Token]:
        return self.apps + ([self.login] if self.login else [])

    def slow_down(self, headers) -> None:
        """As GitHub's docs ask: wait what retry-after says, or until the reset when nothing is left, or a minute, doubled each time it happens again."""
        now = time.time()
        after, reset = (str(headers.get(name, "")) for name in ("retry-after", "x-ratelimit-reset"))
        if self.quiet_until <= now:      # twenty calls under way that all hear it are one strike
            self.strikes = min(self.strikes + 1, 5)
        if after.isdigit():
            seconds = int(after)
        elif headers.get("x-ratelimit-remaining") == "0" and reset.isdigit():
            seconds = int(reset) - now
        else:
            seconds = 60 * 2 ** (self.strikes - 1)
        self.quiet_until = max(self.quiet_until, now + max(1, seconds))

    def went_well(self) -> None:
        if self.quiet_until <= time.time():
            self.strikes = 0

    def pick(self, resource: str, owner: str = "", skip=(), cached=lambda token: False, needs=frozenset()) -> Token:
        """The token for a read. `owner` is set only when an App would get the same answer as the login; `needs` is what it must be allowed to read."""
        if self.quiet_until > time.time():
            raise NoToken("GitHub asked this machine to slow down (secondary rate limit)", self.quiet_until)
        apps = [t for t in self.apps if owner and t.owner == owner and t not in skip and (not t.reads or needs <= t.reads) and t.budget(resource).above(APP_FLOOR)]
        if apps:   # one that holds the answer already will most likely pay nothing
            return max(apps, key=lambda t: (cached(t), t.budget(resource).remaining))
        if self.login:
            budget = self.login.budget(resource)
            if self.login not in skip and budget.above(RESERVE):
                return self.login
            raise NoToken(f"the login has {budget.remaining} {resource} calls left, and the last of them are kept for merges and other writes",
                          budget.reset)
        raise NoToken("no GitHub credential can pay for this read", time.time() + 60)

    def secret(self, token: Token) -> str:
        """The text for the Authorization header, minted again five minutes before an App's hour is over."""
        if token.kind == "app" and token.expires - 300 < time.time():
            with token.minting:
                if token.expires - 300 < time.time():
                    token.secret, token.expires = self.mint(token)
        return token.secret


# ---- GitHub Apps on disk ---------------------------------------------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def private_file(path: Path) -> Path:
    """Refuses a key that others on this machine could read, as ssh does."""
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError(f"{path} can be read by others; run: chmod 600 {path}")
    return path


def app_jwt(issuer: str, key_file: Path) -> str:
    """Proof, good for nine minutes, that this machine holds the App's key. Python has no RSA of its own; openssl is everywhere."""
    now = int(time.time())
    text = ".".join(_b64(json.dumps(part, separators=(",", ":")).encode())
                    for part in ({"alg": "RS256", "typ": "JWT"}, {"iat": now - 60, "exp": now + 540, "iss": str(issuer)}))
    done = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(private_file(key_file))], input=text.encode(), capture_output=True, timeout=20)
    if done.returncode:
        raise RuntimeError(f"openssl could not sign with {key_file}")
    return f"{text}.{_b64(done.stdout)}"


def config_home() -> Path:
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def app_records(home: Path | None = None) -> list[dict]:
    """Installed Apps: ours in siso/gh-apps, and those `siso-gh-app-setup` (siso, agents/harness/fleet-cli) made in siso-stack/policy.d."""
    home, rows = home or config_home(), []
    for file in sorted((home / "siso/gh-apps").glob("*.json")) + sorted((home / "siso-stack/policy.d").glob("*.json")):
        try:
            data = json.loads(file.read_text())
        except (OSError, ValueError):
            continue
        old = data.get("githubApp") if isinstance(data, dict) else None
        if old:
            data = {"issuer": old.get("clientId") or old.get("appId"), "installation": old.get("installationId"), "key": old.get("privateKeyPath")}
        if isinstance(data, dict) and data.get("issuer") and data.get("installation") and data.get("key"):
            key = Path(data["key"]).expanduser()
            rows.append({**data, "name": file.stem, "key": key if key.is_absolute() else file.parent / key})
    return rows


def app_token(record: dict) -> Token:
    return Token(record["name"], "app", fingerprint("app", f"{record['issuer']}\n{record['installation']}"),
                 owner=str(record.get("owner") or "").lower(), expires=0.0, app=record, reads=frozenset(record.get("permissions") or ()))
