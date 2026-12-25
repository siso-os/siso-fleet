"""siso-gh-app-init: a read-only GitHub App of your own in two clicks, with its own 5,000 to 12,500 reads an hour.

  siso-gh-app-init --owner sisodias              then Create and Install in the browser that opens
  siso-gh-app-init --owner siso-os --org
  siso-gh-app-init --list
  siso-gh-app-init --owner sisodias --print      browser on another machine: the form's address and what to do with the key
  siso-gh-app-init --owner sisodias --app-id 123 --key-file ~/Downloads/x.pem     finish that by hand

Run it where your browser is: GitHub hands the key to 127.0.0.1 there. It is kept in ~/.config/siso/gh-apps, readable by
you alone, and is never printed. siso-gh-hub uses the App from its next start.
"""
from __future__ import annotations

import argparse
import hmac
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .hub import API, Upstream
from .tokens import READS, app_jwt, app_records, config_home, redact

LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
# Reads only, so a leaked key can change nothing. `administration` is what lists a repository's CI runners.
GENERAL = {"metadata", *READS}
# Known jobs that need less. The hub gives an App only the reads its permissions cover, so each pays for its own kind of work.
JOBS = {"ci-read": {"metadata", "actions", "administration", "checks", "statuses"},
        "pr-hub": {"metadata", "checks", "pull_requests", "statuses"},
        "agent-ro": {"metadata", "contents", "issues", "pull_requests"}}
SECOND = """{owner} already has the App {names}. One App reads every repository of an owner, and its limit grows by 50 for each
repository after the 20th, up to 12,500. GitHub's terms (section H) forbid sharing tokens to get past its limits, and the
account it would suspend is {owner}. Make a second App only for a different job, and name the job: --job "nightly CI reports".
These jobs get only the permissions they need: {jobs}."""


class Setup:
    """One App from form to installation. Every step is saved, so running it again picks up where it stopped."""

    def __init__(self, owner: str, org: bool = False, job: str = "", name: str = "", folder: Path | None = None, api: str = API, web: str = "https://github.com"):
        if not LOGIN.fullmatch(owner):
            raise ValueError(f"--owner must be a GitHub login: {owner!r}")
        self.owner, self.org, self.job, self.web = owner, org, job, web
        self.folder = folder or config_home() / "siso/gh-apps"
        self.upstream, self.state, self.done = Upstream(api), secrets.token_hex(24), threading.Event()
        slug = re.sub(r"[^a-z0-9]+", "-", job.lower()).strip("-")
        self.permissions = {what: "read" for what in sorted(JOBS.get(slug, GENERAL))}
        self.file = self.folder / (f"{owner.lower()}-{slug}.json" if slug else f"{owner.lower()}.json")
        self.name = (name or f"{owner}-{slug or 'agent-reads'}")[:34].rstrip("-")
        self.origin = ""

    def record(self) -> dict:
        try:
            return json.loads(self.file.read_text())
        except FileNotFoundError:
            return {}

    def save(self, **fields) -> None:
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.folder, 0o700)
        part = self.file.with_suffix(".part")
        with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump({**self.record(), "owner": self.owner, "job": self.job, **fields}, out, indent=1)
        os.replace(part, self.file)

    def keep_key(self, pem: str) -> str:
        if "PRIVATE KEY-----" not in pem:
            raise ValueError("that is not a private key")
        self.folder.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = self.file.with_suffix(".pem")
        with os.fdopen(os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:   # never over an older key
            out.write(pem)
        return key.name

    def settings_page(self) -> str:
        return f"{self.web}/organizations/{self.owner}/settings/apps/new" if self.org else f"{self.web}/settings/apps/new"

    def about(self) -> str:
        return f"Read-only: gives {self.job or 'agents'} its own GitHub request limit." if self.job else "Read-only: gives agents their own GitHub request limit."

    def manifest(self) -> dict:
        return {"name": self.name, "url": f"{self.web}/{self.owner}", "description": self.about(), "public": False,
                "redirect_url": f"{self.origin}/created", "setup_url": f"{self.origin}/installed", "default_permissions": self.permissions, "default_events": []}

    def form_url(self) -> str:
        """The same form, filled in through its address, for a browser that cannot reach this machine."""
        return self.settings_page() + "?" + urlencode({"name": self.name, "url": f"{self.web}/{self.owner}", "description": self.about(),
                                                       "public": "false", "webhook_active": "false", **self.permissions})

    def _as_app(self, path: str):
        record = self.record()
        got = self.upstream.send("GET", path, {"authorization": f"Bearer {app_jwt(record['issuer'], self.folder / record['key'])}",
                                               "accept": "application/vnd.github+json", "user-agent": "siso-gh-app-init"})
        if got.status != 200:
            raise RuntimeError(f"GitHub answered {got.status} to the new App")
        return json.loads(got.body)

    def create(self, code: str) -> None:
        if not re.fullmatch(r"[\w-]+", code):
            raise RuntimeError("GitHub sent no usable code")
        if self.file.with_suffix(".pem").exists():
            raise RuntimeError(f"a key is already kept at {self.file.with_suffix('.pem')}; move it away first")
        got = self.upstream.send("POST", f"/app-manifests/{code}/conversions", {"accept": "application/vnd.github+json", "user-agent": "siso-gh-app-init"}, again=False)
        if got.status != 201:
            raise RuntimeError(f"GitHub refused the new App: {got.status}")
        made = json.loads(got.body)   # it also holds a client secret and a webhook secret, which a read-only App never needs
        key = self.keep_key(made["pem"])
        self.save(issuer=made.get("client_id") or made["id"], slug=made.get("slug"), key=key)

    def installed(self) -> dict | None:
        """Read back with the App's own key, because the id in a redirect can be forged."""
        return next((one for one in self._as_app("/app/installations") if one["account"]["login"].lower() == self.owner.lower()), None)

    def install_page(self) -> str:
        return f"{self._as_app('/app')['html_url']}/installations/new"

    def page(self, path: str, query: dict) -> tuple[int, str]:
        """(302, address) or (status, HTML)."""
        have = bool(self.record().get("issuer"))
        if path == "/created":
            if not hmac.compare_digest(query.get("state", "").encode(), self.state.encode()):
                return 400, "This link is from another setup. Start again from the first page."
            if not have:
                self.create(query.get("code", ""))
            return 302, self.install_page()
        if path == "/installed" or (path == "/" and have):
            found = self.installed()
            if not found:
                return (302, self.install_page()) if path == "/" else (200, f'Not installed on <b>{html.escape(self.owner)}</b> yet. <a href="/">Install it</a>')
            if found["repository_selection"] != "all":   # a list through the App would silently leave out the rest
                return 200, (f'The App sees only some repositories. <a href="{html.escape(found["html_url"])}">Choose <b>All repositories</b></a>, save, '
                             'then <a href="/installed">check again</a>.')
            self.save(installation=found["id"], permissions=sorted(found.get("permissions") or ()))
            self.done.set()
            return 200, "<h1>Done</h1>You can close this tab."
        if path != "/":
            return 404, "Nothing here."
        return 200, (f"<h1>GitHub App for {html.escape(self.owner)}</h1><p>It can read repositories and change nothing.</p>"
                     f'<form method="post" action="{self.settings_page()}?state={self.state}">'
                     f'<input type="hidden" name="manifest" value="{html.escape(json.dumps(self.manifest()))}">'
                     '<button style="font:inherit;padding:.5rem 1rem">Continue to GitHub</button></form>')

    def serve(self, port: int = 0) -> ThreadingHTTPServer:
        setup = self

        class Page(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlsplit(self.path)
                try:   # another site that points its own name at 127.0.0.1 must not read the state
                    status, body = (403, "Refused.") if f"http://{self.headers.get('host')}" != setup.origin else setup.page(
                        url.path, {name: values[0] for name, values in parse_qs(url.query).items()})
                except Exception as error:   # noqa: BLE001 - shown to the person in the browser
                    status, body = 500, html.escape(redact(error))
                self.send_response_only(status)
                if status == 302:
                    self.send_header("location", body)
                    body = ""
                data = f'<!doctype html><meta charset="utf-8"><title>GitHub App</title><body style="font:18px system-ui;margin:3rem">{body}'.encode()
                self.send_header("content-type", "text/html; charset=utf-8")
                self.send_header("cache-control", "no-store")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_args):
                """The address holds GitHub's one-time code."""

        server = ThreadingHTTPServer(("127.0.0.1", port), Page)
        self.origin = f"http://127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True).start()
        return server


def check(setup: Setup) -> None:
    found = setup.installed()
    if not found:
        raise RuntimeError(f"the App is not installed on {setup.owner} yet: {setup.install_page()}")
    if found["repository_selection"] != "all":
        raise RuntimeError(f"the App sees only some repositories; choose All repositories at {found['html_url']}")
    setup.save(installation=found["id"], permissions=sorted(found.get("permissions") or ()))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="siso-gh-app-init", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--owner")
    parser.add_argument("--org", action="store_true", help="the owner is an organization")
    parser.add_argument("--job", default="", help=f"what a second App for the same owner is for: your own words, or {', '.join(JOBS)}, which get only the permissions they need")
    parser.add_argument("--name", default="", help="the App's name on GitHub (34 letters at most, unique on all of GitHub)")
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--print", action="store_true", dest="show")
    parser.add_argument("--app-id")
    parser.add_argument("--key-file", type=Path)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--no-open", action="store_true")
    parser.add_argument("--wait-min", type=float, default=30)
    args = parser.parse_args(argv)
    try:
        apps = app_records()
        if args.list:
            for app in apps:
                print(f"{app['name']:<28} {app.get('owner') or '(asked from GitHub at start)':<30} {app.get('job') or 'agent reads'}")
            print(f"{len(apps)} App(s)", file=sys.stderr)
            return 0
        if not args.owner:
            parser.error("--owner is needed")
        setup = Setup(args.owner, args.org, args.job, args.name, api=os.environ.get("SISO_GH_HUB_API") or API)
        if setup.record().get("installation"):
            raise ValueError(f"{setup.file} already has an installed App. Nothing to do")
        same = [app["name"] for app in apps if str(app.get("owner") or app["name"]).lower() == args.owner.lower()]
        if same and not args.job:
            raise ValueError(SECOND.format(owner=args.owner, names=", ".join(same), jobs=", ".join(JOBS)))
        if args.show:
            print(f"1. Open {setup.form_url()}\n2. Create GitHub App, then Generate a private key: the browser downloads a .pem file.\n"
                  f"3. Install App (left side), on All repositories.\n4. siso-gh-app-init --owner {args.owner}{' --org' if args.org else ''}"
                  f"{f' --job {json.dumps(args.job)}' if args.job else ''} --app-id <App ID> --key-file <the .pem>, then delete the download.")
            return 0
        if args.app_id or args.key_file:
            if not (args.app_id and args.key_file):
                parser.error("--app-id and --key-file go together")
            if not setup.record().get("issuer"):
                setup.save(issuer=args.app_id, key=setup.keep_key(args.key_file.expanduser().read_text()))
            check(setup)
        else:
            server = setup.serve(args.port)
            print(f"Open {setup.origin}/ in a browser signed in to GitHub as {args.owner}: Create, then Install on All repositories.", flush=True)
            if not args.no_open:
                webbrowser.open(f"{setup.origin}/")
            finished = setup.done.wait(args.wait_min * 60)
            time.sleep(0.3)   # the last page is still on its way to the browser
            server.shutdown()
            if not finished:
                raise RuntimeError("nobody finished in time; run it again and it goes on from here")
        print(f"Installed. {setup.file} is what siso-gh-hub reads at its next start: siso-gh-hub stop")
        return 0
    except KeyboardInterrupt:
        return 130
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"siso-gh-app-init: {redact(error)}", file=sys.stderr)
        return 2
