"""siso-gh-hub: ask GitHub once for all agents on this machine. A read nobody's change has touched costs nothing.

  siso-gh-hub get /repos/OWNER/REPO/pulls/12     one REST read, body on stdout (-i: headers too)
  siso-gh-hub batch-prs OWNER/REPO#1 OWNER/REPO#2 ...   state, head, mergeable, checks and reviews of up to 25 for 1 point
  siso-gh-hub exec gh pr view 12                 gh itself, through the hub when it is a plain read, else untouched
  siso-gh-hub status [--json]                    what each credential has left, and what the hub saved
  siso-gh-hub serve | stop | gc                  the first three start it by themselves; it leaves after an idle hour
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import http.client
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from . import batch
from .hub import API, Hub
from .server import Server
from .store import Store
from .tokens import app_records, app_token, login_token, redact

PORT = 18450
HERE = Path(__file__).resolve().parent
OWN_LOGIN = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")
READS = {("pr", "view"), ("pr", "list"), ("pr", "checks"), ("pr", "diff"), ("issue", "view"), ("issue", "list"), ("run", "list"),
         ("run", "view"), ("workflow", "list"), ("workflow", "view")}
# These open a browser, wait for hours, read a file or fetch from a host that is not api.github.com.
APART = re.compile(r"--(?:web|watch|log|log-failed|input|hostname|help)(?:=.*)?|-h|.*@(?:-|/dev/).*")
ELSEWHERE = re.compile(r"/(?:logs|zip|zipball|tarball|assets)(?:[/?]|$)")


def home() -> Path:
    folder = Path(os.environ.get("SISO_GH_HUB_DIR") or Path.home() / ".cache/siso-gh-hub")
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    return folder


def version() -> str:
    return hashlib.sha256(b"".join(file.read_bytes() for file in sorted(HERE.glob("*.py")) if not file.name.startswith("test_"))).hexdigest()[:12]


def hub_key() -> str:
    """The word that lets a process on this machine read through the hub. Made once; only this user can read it."""
    file = home() / "hub.key"
    try:
        with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write("hub_" + secrets.token_hex(24))
    except FileExistsError:
        pass
    return file.read_text().strip()


def saved_login():
    """The login `gh` has stored. A GH_TOKEN in the environment belongs to one caller, so it never pays for the others."""
    gh = shutil.which("gh")
    if not gh:
        return None
    env = {name: value for name, value in os.environ.items() if name not in OWN_LOGIN}
    done = subprocess.run([gh, "auth", "token", "--hostname", "github.com"], capture_output=True, text=True, env=env, timeout=30)
    return login_token(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def make_hub() -> Hub:
    hub = Hub(Store(home() / "etags"), saved_login(), [app_token(record) for record in app_records()], hub_key(),
              os.environ.get("SISO_GH_HUB_API") or API, saved_login)
    for problem in hub.find_owners():
        print(f"siso-gh-hub: {problem}", file=sys.stderr)
    return hub


# ---- talking to the running hub

class Line(http.client.HTTPConnection):
    def __init__(self, sock: Path, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self.path = str(sock)

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def ask(method: str, target: str, body: bytes = b"", timeout: float = 130):
    line = Line(home() / "hub.sock", timeout)
    try:
        line.request(method, target, body=body or None, headers={"authorization": f"Bearer {hub_key()}", "accept": "application/vnd.github+json"})
        got = line.getresponse()
        return got.status, got.headers, got.read()
    finally:
        line.close()


def alive() -> bool:
    try:
        return ask("GET", "/_hub/health", timeout=3)[0] == 200
    except (OSError, http.client.HTTPException):
        return False


def ensure(wait: float = 8) -> bool:
    """A hub that answers, started if need be. The lock in `serve` leaves one standing when twenty agents start one at once."""
    if alive():
        return True
    with open(home() / "hub.log", "a") as log:
        subprocess.Popen([sys.executable, str(HERE.parents[1] / "bin/siso-gh-hub"), "serve", "--idle-min", "60"], stdin=subprocess.DEVNULL, stdout=log,
                         stderr=log, start_new_session=True, env={name: value for name, value in os.environ.items() if name not in OWN_LOGIN})
    until = time.monotonic() + wait
    while time.monotonic() < until:
        time.sleep(0.1)
        if alive():
            return True
    return False


# ---- commands

def serve(args) -> int:
    lock = open(home() / "hub.lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("siso-gh-hub: one is running already")
        return 0
    log = home() / "hub.log"
    if log.exists() and log.stat().st_size > 1 << 20:
        os.truncate(log, 0)
    mine, sock = version(), home() / "hub.sock"
    options = {"bind": args.bind, "allow_non_loopback": args.allow_non_loopback, "version": mine, "idle_min": args.idle_min}
    hub = make_hub()
    if not hub.pool.login and not hub.pool.apps:
        print("siso-gh-hub: no GitHub credential here. Run `gh auth login`, or siso-gh-app-init", file=sys.stderr)
        return 1
    try:
        server = Server(hub, port=args.port, sock=sock, **options)
        print(f"siso-gh-hub: http://{args.bind}:{server.port} and {sock}, {len(hub.pool.apps)} App(s)", flush=True)
    except OSError as error:
        if args.port != PORT:
            raise
        server = Server(hub, port=None, sock=sock, **options)
        print(f"siso-gh-hub: {sock} only; port {PORT} is taken ({error.strerror})", flush=True)
    server.start().wait(lambda: version() != mine)
    return 0


def get(args) -> int:
    target = "/" + re.sub(r"^https://api\.github\.com", "", args.path).lstrip("/")
    if ensure():
        status, headers, body = ask("GET", target)
        headers = dict(headers.items())
    else:
        answer = make_hub().handle("GET", target, {"authorization": f"Bearer {hub_key()}", "accept": "application/vnd.github+json"})
        status, headers, body = answer.status, {**answer.headers, "x-siso-hub": answer.how}, answer.body
    if args.include:
        print(f"HTTP {status}", *(f"{name}: {value}" for name, value in headers.items()), "", sep="\n", flush=True)
    out = sys.stdout if status < 400 or args.include else sys.stderr
    out.buffer.write(body + (b"" if body.endswith(b"\n") else b"\n"))
    return 0 if status < 400 else 1


def batch_prs(args) -> int:
    for ref in args.refs:
        batch.parse(ref)
    if ensure():
        status, _, body = ask("POST", "/_hub/batch-prs", json.dumps({"refs": args.refs}).encode())
        got = json.loads(body)
        if status != 200:
            raise RuntimeError(got.get("message"))
    else:
        got = batch.run(make_hub(), "hub", args.refs)
    if args.table:
        for pr in got["prs"]:
            print(pr["ref"], *([pr["error"]] if "error" in pr else [pr["state"].lower(), pr["head_sha"][:9], pr["merge_state"].lower(),
                  f"checks {(pr['rollup'] or 'none').lower()} ({pr['checks_total']})", f"auto-merge {pr['auto_merge'] or 'off'}"]), sep="  ")
        print(f"{len(got['prs'])} pull requests, {got['requests']} request(s), {got['points']} point(s)", file=sys.stderr)
    else:
        print(json.dumps(got, indent=1))
    return 1 if any("error" in pr for pr in got["prs"]) else 0


def through_hub(args: list[str]) -> bool:
    """Is this gh call a plain read of api.github.com? Everything else runs exactly as if there were no hub."""
    if any(APART.fullmatch(arg) for arg in args) or len(args) < 2:
        return False
    if args[0] == "api":
        method, fields, named = "", False, []
        for before, arg in zip(args, args[1:]):
            if before in ("-X", "--method"):
                method = arg.upper()
            elif arg in ("-X", "--method"):
                continue
            elif arg.startswith(("-X", "--method=")):
                method = arg.replace("--method=", "").replace("-X", "", 1).upper()
            elif re.match(r"-[fF]|--(?:raw-)?field\b", arg):
                fields = True
            elif re.match(r"-[^-]", arg) and re.search(r"[XfF]", arg):   # packed short flags may hide a write
                return False
            elif not arg.startswith("-") and not re.fullmatch(r"-[fFHqtp]|--(?:raw-)?field|--(?:header|jq|template|preview|cache)", before):
                named.append(arg)
        if len(named) != 1 or any(re.search("authorization", arg, re.I) for arg in args):
            return False
        if named[0] == "graphql":
            return method in ("", "POST") and not any("mutation" in arg or "=@" in arg for arg in args)
        return not ELSEWHERE.search(named[0]) and (method == "GET" or (not method and not fields))
    return tuple(args[:2]) in READS and not ("-w" in args and args[:2] != ["run", "list"])


def exec_gh(args: list[str]) -> int:
    if not args or Path(args[0]).name != "gh":
        raise ValueError("exec runs gh: siso-gh-hub exec gh pr view 12")
    env = dict(os.environ)
    if through_hub(args[1:]) and not any(env.get(name) for name in OWN_LOGIN) and env.get("GH_HOST", "github.com") == "github.com" and ensure():
        config = home() / "gh"
        config.mkdir(exist_ok=True, mode=0o700)
        want = f"version: \"1\"\nprompt: disabled\nhttp_unix_socket: {home() / 'hub.sock'}\n"
        file = config / "config.yml"
        if not file.exists() or file.read_text() != want:
            part = config / f"config.{os.getpid()}"
            part.write_text(want)
            os.replace(part, file)
        env.update(GH_CONFIG_DIR=str(config), GH_TOKEN=hub_key(), GH_NO_UPDATE_NOTIFIER="1", GH_TELEMETRY="false")
    sys.stdout.flush()
    os.execvpe(args[0], args, env)


def show_status(args) -> int:
    if not alive():
        print("siso-gh-hub: not running; it starts with the first call")
        return 1
    got = json.loads(ask("GET", "/_hub/status")[2])
    if args.json:
        print(json.dumps(got, indent=1))
        return 0
    for token in got["tokens"]:
        left = ", ".join(f"{name} {b['remaining']}/{b['limit']}" for name, b in token["left"].items()) or "not used yet"
        print(f"{token['name']:<28} {token['owner'] or token['kind']:<16} {left}")
    count = got["answers"]
    less = f", {got['times_less']} times less" if got["times_less"] else ""
    print(f"{got['asked']} answers for {got['paid']} paid calls{less}: {count['free']} unchanged (free), {count['kept']} that cannot change, {count['joined']} joined one under way")
    return 0


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    parser = argparse.ArgumentParser(prog="siso-gh-hub", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    todo = parser.add_subparsers(dest="what", required=True, metavar="get|batch-prs|exec|status|serve|stop|gc")
    one = todo.add_parser("get")
    one.add_argument("path")
    one.add_argument("-i", "--include", action="store_true")
    one = todo.add_parser("batch-prs")
    one.add_argument("refs", nargs="+", metavar="OWNER/REPO#N")
    one.add_argument("--table", action="store_true")
    todo.add_parser("exec")
    one = todo.add_parser("status")
    one.add_argument("--json", action="store_true")
    one = todo.add_parser("serve")
    one.add_argument("--port", type=int, default=PORT)
    one.add_argument("--bind", default="127.0.0.1")
    one.add_argument("--allow-non-loopback", action="store_true")
    one.add_argument("--idle-min", type=float, default=0)
    todo.add_parser("stop")
    todo.add_parser("gc")
    try:
        if argv[:1] == ["exec"]:   # its arguments are gh's
            return exec_gh(argv[1:])
        args = parser.parse_args(argv)
        if args.what == "stop":
            if alive():
                ask("POST", "/_hub/stop")
            return 0
        if args.what == "gc":
            print(json.dumps(Store(home() / "etags").verify()))
            return 0
        return {"get": get, "batch-prs": batch_prs, "status": show_status, "serve": serve}[args.what](args)
    except (OSError, RuntimeError, ValueError, http.client.HTTPException) as error:
        print(f"siso-gh-hub: {redact(error)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
