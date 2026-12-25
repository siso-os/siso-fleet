"""The hub's two doors: 127.0.0.1, and a Unix socket only this user can open (the one `gh` can use)."""
from __future__ import annotations

import ipaddress
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import batch
from .hub import Answer, Hub, words
from .tokens import redact

MAX_ASK = 20 << 20


def loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def own(hub: Hub, method: str, path: str, body: bytes, stop) -> Answer:
    """/_hub/...: the hub's own pages. Everything but `health` needs the key or the login."""
    if (method, path) == ("GET", "/_hub/status"):
        return Answer(200, {"content-type": "application/json"}, json.dumps(hub.status()).encode(), "hub")
    if (method, path) == ("POST", "/_hub/batch-prs"):
        try:
            refs = json.loads(body)["refs"]
            return Answer(200, {"content-type": "application/json"}, json.dumps(batch.run(hub, "hub", refs)).encode(), "hub")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            return words(400, redact(error))
    if (method, path) == ("POST", "/_hub/stop"):
        threading.Thread(target=stop, daemon=True).start()
        return words(200, "stopping")
    return words(404, "no such page")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120
    server: "Door"

    def serve(self) -> None:
        self.server.last[0] = time.monotonic()
        with self.server.busy_lock:
            self.server.busy += 1
        try:
            self.answer()
        finally:
            with self.server.busy_lock:
                self.server.busy -= 1

    def answer(self) -> None:
        try:
            size = int(self.headers.get("content-length") or 0)
        except ValueError:
            size = -1
        if not 0 <= size <= MAX_ASK:
            self.close_connection = True
            return self.reply(words(413, "that body is too large"))
        body = self.rfile.read(size) if size else b""
        hub, path = self.server.hub, self.path.partition("?")[0]
        if path == "/_hub/health":
            return self.reply(Answer(200, {"content-type": "application/json"}, json.dumps({"ok": True, "version": self.server.version}).encode()))
        if path.startswith("/_hub/"):
            if not isinstance(hub.caller({"authorization": self.headers.get("authorization", "")}), str):
                return self.reply(words(401, "send the key in hub.key"))
            try:
                return self.reply(own(hub, self.command, path, body, self.server.stop))
            except Exception as error:   # noqa: BLE001 - said to the caller, without what a traceback could show
                return self.reply(words(502, redact(error) or type(error).__name__))
        self.reply(hub.handle(self.command, self.path, dict(self.headers.items()), body))

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = serve

    def reply(self, answer: Answer) -> None:
        self.send_response_only(answer.status)
        for name, value in answer.headers.items():
            self.send_header(name, value)
        self.send_header("x-siso-hub", answer.how)
        if answer.status != 304:
            self.send_header("content-length", str(len(answer.body)))
        self.end_headers()
        if self.command != "HEAD" and answer.status != 304:
            self.wfile.write(answer.body)

    def log_message(self, *_args) -> None:
        """Nothing about a request is ever written down."""


class Door(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256     # twenty agents knock at once; Python's own number is 5
    busy = 0

    def __init__(self, *args):
        self.busy_lock = threading.Lock()
        super().__init__(*args)

    def handle_error(self, _request, _address) -> None:
        error = sys.exc_info()[1]
        if not isinstance(error, (ConnectionError, TimeoutError)):
            print(f"siso-gh-hub: {type(error).__name__}: {redact(error)}", file=sys.stderr, flush=True)


class SocketDoor(Door):
    address_family = socket.AF_UNIX

    def server_bind(self) -> None:
        Path(self.server_address).unlink(missing_ok=True)
        self.socket.bind(self.server_address)
        os.chmod(self.server_address, 0o600)
        self.server_name, self.server_port = "localhost", 0

    def get_request(self):
        line, _ = self.socket.accept()
        return line, ("local", 0)


class Server:
    def __init__(self, hub: Hub, bind: str = "127.0.0.1", port: int | None = 0, sock: Path | None = None, allow_non_loopback: bool = False,
                 version: str = "", idle_min: float = 0):
        if port is not None and not loopback(bind) and not allow_non_loopback:
            raise ValueError(f"refusing to listen on {bind}: this door leads to your GitHub login. --allow-non-loopback overrides it")
        self.doors: list[Door] = []
        self.idle_min, self.last, self.ended, self.started = idle_min, [time.monotonic()], threading.Event(), False
        if sock:
            self.doors.append(SocketDoor(str(sock), Handler))
        if port is not None:
            self.doors.append(Door((bind, port), Handler))
            self.port = self.doors[-1].server_address[1]
        for door in self.doors:
            door.hub, door.version, door.last, door.stop = hub, version, self.last, self.stop

    def start(self) -> "Server":
        self.started = True
        for door in self.doors:
            threading.Thread(target=door.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        return self

    def wait(self, outdated=lambda: False) -> None:
        """Until told to stop, until nobody has asked anything for `idle_min` minutes, or until its own code changed on disk."""
        while not self.ended.wait(5):
            if outdated() or (self.idle_min and time.monotonic() - self.last[0] > self.idle_min * 60):
                self.stop()

    def stop(self) -> None:
        """Takes no new callers, and gives those inside time to get their answer."""
        for door in self.doors:
            if self.started:   # shutdown waits for a loop, and would wait for ever for one that never ran
                door.shutdown()
            until = time.monotonic() + 35
            while door.busy and time.monotonic() < until:
                time.sleep(0.02)
            door.server_close()
            if isinstance(door, SocketDoor):
                Path(door.server_address).unlink(missing_ok=True)
            door.hub.upstream.close()
        self.doors = []
        self.ended.set()
