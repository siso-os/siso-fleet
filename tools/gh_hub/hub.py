"""The hub itself: every read is asked once, checked against GitHub's ETag, and paid by whoever has the most left.

A cached body goes out only after GitHub said 304 (unchanged) to this very question, and a 304 is free. So a caller sees what
GitHub would have told it, for less. The one exception is a git tree or blob asked for by its full SHA: that name is a hash of
the content, so it cannot change. A commit's page can (comment count, signature verdict, the author's profile), so it is asked.
"""
from __future__ import annotations

import gzip
import hashlib
import hmac
import http.client
import json
import re
import socket
import ssl
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field, replace
from urllib.parse import urlsplit

from . import keys
from .pace import Pace
from .store import Entry, Store
from .tokens import READS, NoToken, Pool, Token, app_jwt, fingerprint, redact

API = "https://api.github.com"
TIMEOUT = 30
AT_ONCE = 50         # GitHub allows 100 open calls for one account, over all of its machines
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "transfer-encoding", "upgrade",
       "content-length", "content-encoding", "host", "accept-encoding"}
# Reads of a repository that an App answers exactly as the login does: the list in `siso-gh-route.sh`, which already does this.
ALIKE = re.compile(r"/repos/([^/]+)/[^/]+/(?:actions|branches|check-runs|check-suites|commits|compare|contents|git|issues|pulls|statuses)(?:/|$)")
FOREVER = re.compile(r"/repos/[^/]+/[^/]+/git/(?:trees|blobs)/[0-9a-f]{40}")
# What an App must be allowed to read for the part of a path after /repos/OWNER/REPO. The first that fits counts; all else is `contents`.
NEEDS = [(re.compile(pattern), need) for pattern, need in (
    (r"/actions/runners", "administration"), (r"/actions", "actions"), (r"/check-|/commits/.+/check-(?:runs|suites)$", "checks"),
    (r"/statuses|/commits/.+/status(?:es)?$", "statuses"), (r"/pulls|/commits/.+/pulls$", "pull_requests"), (r"/issues", "issues"))]
ASKER = re.compile(r"/reviews|/pending_deployments|@me")                 # answers that depend on who asks
ASKER_QL = re.compile(r"\bviewer|\breviews\b|@me\b")


@dataclass(frozen=True)
class Answer:
    status: int
    headers: dict
    body: bytes = field(default=b"", repr=False)
    how: str = "paid"     # paid, free (304), kept (never asked again), joined, passed (a write) or hub (this program's own words)


def words(status: int, message: str, **more) -> Answer:
    headers = {"content-type": "application/json; charset=utf-8", **{k.replace("_", "-"): str(v) for k, v in more.items()}}
    return Answer(status, headers, json.dumps({"message": f"siso-gh-hub: {message}"}).encode(), "hub")


def needs(path: str, body: bytes) -> frozenset:
    if body:
        return READS       # a GraphQL question may touch anything
    part = "/" + path.split("/", 4)[-1]
    return frozenset({next((need for pattern, need in NEEDS if pattern.match(part)), "contents")})


class Upstream:
    """Calls to one host over connections that stay open."""

    def __init__(self, base: str = API):
        url = urlsplit(base)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost")):
            raise ValueError("tokens only travel over https")
        self.secure, self.host, self.port = url.scheme == "https", url.hostname, url.port
        self.tls = ssl.create_default_context() if self.secure else None
        self.idle: list = []
        self.lock = threading.Lock()
        self.slots = threading.BoundedSemaphore(AT_ONCE)

    def _open(self):
        if self.secure:
            return http.client.HTTPSConnection(self.host, self.port, timeout=TIMEOUT, context=self.tls)
        return http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT)

    def send(self, method: str, target: str, headers: dict, body: bytes = b"", again: bool = True) -> Answer:
        """`again`: a kept connection that died may be tried once more on a new one. Never for a write, which may have arrived."""
        with self.slots:
            line = None
            if again:
                with self.lock:
                    while self.idle and line is None:
                        line, since = self.idle.pop()
                        if time.monotonic() - since > 25:
                            line.close()
                            line = None
            kept, line = line is not None, line or self._open()
            try:
                return self._exchange(line, method, target, headers, body)
            except (OSError, http.client.HTTPException):
                line.close()
                if not kept:
                    raise
            line = self._open()
            try:
                return self._exchange(line, method, target, headers, body)
            except BaseException:
                line.close()
                raise

    def close(self) -> None:
        with self.lock:
            while self.idle:
                self.idle.pop()[0].close()

    def _exchange(self, line, method, target, headers, body) -> Answer:
        line.request(method, target, body=body or None, headers=headers)
        got = line.getresponse()
        data = got.read()
        out: dict = {}
        for name, value in got.getheaders():
            name = name.lower()
            out[name] = f"{out[name]}, {value}" if name in out else value
        if out.get("content-encoding") == "gzip":
            data = gzip.decompress(data) if data else data
        if got.will_close:
            line.close()
        else:
            with self.lock:
                self.idle.append((line, time.monotonic()))
        return Answer(got.status, {name: value for name, value in out.items() if name not in HOP}, data)


class Flights:
    """While a question is on its way to GitHub, everyone else who asks it waits for that one answer."""

    def __init__(self):
        self.lock = threading.Lock()
        self.open: dict = {}
        self.joined = 0

    def do(self, key, work) -> Answer:
        with self.lock:
            flight = self.open.get(key)
            lead = flight is None
            if lead:
                flight = self.open[key] = Future()
            else:
                self.joined += 1
        if not lead:
            return replace(flight.result(timeout=4 * TIMEOUT), how="joined")
        try:
            answer = work()
        except BaseException as error:
            with self.lock:
                del self.open[key]
            flight.set_exception(error)
            raise
        with self.lock:
            del self.open[key]
        flight.set_result(answer)
        return answer


def read_only(body: bytes) -> dict | None:
    """The GraphQL request when it surely changes nothing. Anything doubtful counts as a write."""
    try:
        data = json.loads(body)
        text = data["query"]
        if re.match(r"\s*(?:query\b|fragment\b|\{)", text) and not re.search(r"\b(?:mutation|subscription)\b", text):
            return data
    except (ValueError, KeyError, TypeError):
        pass
    return None


class Hub:
    def __init__(self, store: Store, login=None, apps=(), key: str = "", api: str = API, relogin=None):
        self.store, self.key, self.upstream, self.relogin = store, key, Upstream(api), relogin
        self.pool = Pool(login, list(apps), self._mint)
        self.flights, self.pace = Flights(), Pace()
        self.epoch = 0            # a write starts a new one, so nobody who asks after it joins a question asked before it
        self.count = {name: 0 for name in ("paid", "free", "kept", "joined", "passed", "hub")}
        self.lock = threading.Lock()

    # ---- credentials

    def _as_app(self, method: str, target: str, app: dict) -> dict:
        jwt = app_jwt(app["issuer"], app["key"])
        got = self.upstream.send(method, target, {"authorization": f"Bearer {jwt}", "accept": "application/vnd.github+json", "user-agent": "siso-gh-hub"})
        if got.status not in (200, 201):
            raise RuntimeError(f"GitHub answered {got.status} to App {app['name']}")
        return json.loads(got.body)

    def _mint(self, token: Token) -> tuple[str, float]:
        made = self._as_app("POST", f"/app/installations/{token.app['installation']}/access_tokens", token.app)
        return made["token"], time.time() + 3600

    def find_owners(self) -> list[str]:
        """Asks GitHub whose repositories each App reads, where its file does not say. Drops an App that does not work; returns why."""
        problems = []
        for token in list(self.pool.apps):
            try:
                if not token.owner:
                    token.owner = self._as_app("GET", f"/app/installations/{token.app['installation']}", token.app)["account"]["login"].lower()
            except (OSError, RuntimeError, http.client.HTTPException, ValueError, KeyError) as error:
                self.pool.apps.remove(token)
                problems.append(f"App {token.name} is left out: {redact(error)}")
        return problems

    def caller(self, headers: dict):
        """"hub" (the key file: reads from the pool), "login" (the pool, and writes), a Token of the caller's own, or None."""
        given = headers.get("authorization", "")
        secret = given.partition(" ")[2].strip() if given.lower().startswith(("token ", "bearer ")) else ""
        if secret and self.key and hmac.compare_digest(secret.encode(), self.key.encode()):
            return "hub"
        if secret and self.pool.login and hmac.compare_digest(secret.encode(), self.pool.login.secret.encode()):
            return "login"
        return Token("caller", "caller", fingerprint("caller", secret), secret=secret) if secret else None

    # ---- requests

    def handle(self, method: str, target: str, headers: dict, body: bytes = b"") -> Answer:
        headers = {name.lower(): value for name, value in headers.items()}
        try:
            answer = self._handle(method, target, headers, body)
        except (OSError, http.client.HTTPException, RuntimeError, TimeoutError) as error:
            answer = words(502, f"GitHub could not be reached: {redact(error) or type(error).__name__}")
        self.tally(answer)
        etag = answer.headers.get("etag")
        if method == "GET" and answer.status == 200 and etag and headers.get("if-none-match") == etag:
            return replace(answer, status=304, body=b"")
        return answer

    def tally(self, answer: Answer) -> None:
        with self.lock:
            self.count[answer.how] += 1

    def _handle(self, method, target, headers, body) -> Answer:
        if not target.startswith("/") or headers.get("transfer-encoding"):
            return words(400, "send a path on api.github.com, and a body with its length")
        who = self.caller(headers)
        if who is None:
            return words(401, "who asks? Send the token gh uses, or the key in hub.key")
        path, _, query = target.partition("?")
        if method == "GET":
            owner = ALIKE.match(path)
            return self.read(who, path, query, headers, owner=owner[1].lower() if owner and not ASKER.search(target) else "")
        asked = read_only(body) if method == "POST" and path == "/graphql" else None
        if asked:
            variables = asked.get("variables") or {}
            owner = variables.get("owner") if isinstance(variables, dict) else None
            alike = isinstance(owner, str) and not ASKER_QL.search(body.decode("utf-8", "replace"))
            return self.read(who, path, query, headers, body, owner.lower() if alike else "")
        if who == "hub":
            return words(403, "hub.key only reads. Write with gh itself")
        return self.write(who, method, target, headers, body)

    def new_epoch(self) -> None:
        with self.lock:
            self.epoch += 1

    def write(self, who, method, target, headers, body) -> Answer:
        token = self.pool.login if who == "login" else who
        sent = {name: value for name, value in headers.items() if name not in HOP and name != "authorization"}
        wait = self.pace.enter("graphql" if target.startswith("/graphql") else "rest", write=True)
        if who == "login":
            wait = max(wait, self.pool.quiet_until - time.time())
        if wait > 0:     # it never left, so sending it again is safe
            return words(429, f"not sent: GitHub's limits leave no room for a write. Try again in {int(wait) + 1} s", retry_after=int(wait) + 1)
        self.new_epoch()
        try:
            answer = self.upstream.send(method, target, {**sent, "authorization": f"Bearer {token.secret}"}, body, again=False)
        finally:
            self.new_epoch()
        token.saw(answer.headers)
        if who == "login" and self._wall(answer, b"") == "slow":
            self.pool.slow_down(answer.headers)
        return replace(answer, how="passed")

    def read(self, who, path, query, headers, body=b"", owner="") -> Answer:
        variant = keys.variant_of(headers)
        about = hashlib.sha256(body).hexdigest() if body else ""
        scope = "pool" if isinstance(who, str) else who.scope
        flight = (keys.cache_key("POST" if body else "GET", path, query, scope, variant), about, self.epoch)
        return self.flights.do(flight, lambda: self._read(who, path, query, headers, body, owner, variant))

    def _read(self, who, path, query, headers, body, owner, variant) -> Answer:
        method, target = "POST" if body else "GET", f"{path}?{query}" if query else path
        resource = "graphql" if body else "code_search" if path == "/search/code" else "search" if path.startswith("/search/") else "core"
        sent = {name: value for name, value in headers.items() if name in (*keys.VARIANT_HEADERS, "content-type", "user-agent")}
        sent = {"user-agent": "siso-gh-hub", **sent, "accept-encoding": "gzip"}
        own = None if isinstance(who, str) else who
        tried, denied, renewed = [], None, False

        def key(token):
            return keys.cache_key(method, path, query, token.scope, variant)

        if not own and not body and FOREVER.fullmatch(path):
            for token in self.pool.tokens():
                entry = self.store.get(key(token))
                if entry:
                    return Answer(200, entry.headers, entry.body, "kept")
        while True:
            try:
                wait = self.pace.enter("graphql" if body else "rest")   # before a token is picked: GitHub may ask for quiet meanwhile
                if wait:
                    raise NoToken("this machine already reads as fast as it may", time.time() + wait)
                if own or (path == "/rate_limit" and self.pool.login):   # /rate_limit is free, so no reserve applies
                    token = own or self.pool.login
                else:
                    token = self.pool.pick(resource, owner, tried, lambda t: not body and self.store.has(key(t)), needs(path, body))
            except NoToken as error:
                if denied and not self.pool.login:
                    return denied
                wait = max(1, int(error.retry_at - time.time()))
                return words(429, f"{error}. Try again in {wait} s", retry_after=wait)
            try:
                secret = self.pool.secret(token)
            except (OSError, RuntimeError, http.client.HTTPException, ValueError, KeyError):   # an App whose key no longer works
                tried.append(token)
                continue
            entry = None if body else self.store.get(key(token))
            extra = {"if-none-match": entry.etag} if entry else {}
            answer = self.upstream.send(method, target, {**sent, **extra, "authorization": f"Bearer {secret}"}, body)
            token.saw(answer.headers)
            if answer.status == 304 and entry:
                rate = {name: value for name, value in answer.headers.items() if name.startswith("x-ratelimit-")}
                return Answer(200, {**entry.headers, **rate}, entry.body, "free")
            wall = self._wall(answer, body)
            if wall == "slow":
                if not own:
                    self.pool.slow_down(answer.headers)
                return answer
            if not own and answer.status < 400:
                self.pool.went_well()
            if own:
                pass
            elif wall == "spent":
                tried.append(token)
                continue
            elif token.kind == "app" and wall == "denied":   # the login may see more than the App does
                token.expires = 0.0 if answer.status == 401 else token.expires
                tried += [app for app in self.pool.apps if app not in tried]
                denied = answer
                continue
            elif answer.status == 401 and not renewed and self.relogin:   # somebody signed in again
                renewed, fresh = True, self.relogin()
                if fresh and fresh.scope != token.scope:
                    self.pool.login = fresh
                    continue
            etag = answer.headers.get("etag")
            if answer.status == 200 and etag and not body:
                head = {**dict(zip(keys.FIELDS, (method, path, query, token.scope, variant))), "etag": etag}
                kept = {name: value for name, value in answer.headers.items()
                        if not name.startswith("x-ratelimit-") and name not in ("date", "x-github-request-id", "set-cookie")}
                self.store.put(key(token), Entry(head, kept, answer.body))
            return answer

    @staticmethod
    def _wall(answer: Answer, body: bytes) -> str:
        """Why GitHub did not answer: "slow" (too fast), "spent" (the hour is used up), "denied", or "" when it did."""
        if answer.status in (403, 429):
            if b"secondary rate limit" in answer.body:
                return "slow"
            if answer.headers.get("x-ratelimit-remaining") == "0":
                return "spent"
            return "slow" if answer.status == 429 or "retry-after" in answer.headers else "denied"
        if answer.status in (401, 404):
            return "denied"
        if body and b'"errors"' in answer.body:
            try:
                kinds = {error.get("type") for error in json.loads(answer.body).get("errors") or []}
            except (ValueError, AttributeError):
                return ""
            return "spent" if "RATE_LIMITED" in kinds else "denied" if kinds & {"FORBIDDEN", "NOT_FOUND", "INSUFFICIENT_SCOPES"} else ""
        return ""

    def status(self) -> dict:
        now, asked = time.time(), sum(self.count.values()) - self.count["hub"]
        paid = self.count["paid"] + self.count["passed"]
        return {
            "answers": dict(self.count), "asked": asked, "paid": paid, "times_less": round(asked / paid, 1) if paid else None,
            "pace": self.pace.status(), "quiet_for_s": max(0, int(self.pool.quiet_until - now)),
            "tokens": [{"name": token.name, "kind": token.kind, "owner": token.owner or None, "left": {
                name: {"remaining": budget.remaining, "limit": budget.limit, "resets_in_s": max(0, int(budget.reset - now))}
                for name, budget in sorted(token.budgets.items())}} for token in self.pool.tokens()],
        }
