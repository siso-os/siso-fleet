#!/usr/bin/env python3
"""siso-gh-hub against a GitHub made here: it counts what each token pays, so "free" and "once" are read off its books. No live call."""
import base64
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from gh_hub import app_init, batch, cli, keys  # noqa: E402
from gh_hub.hub import Hub, Upstream  # noqa: E402
from gh_hub.pace import Pace  # noqa: E402
from gh_hub.server import Server  # noqa: E402
from gh_hub.store import Entry, Store  # noqa: E402
from gh_hub.tokens import Token, app_records, app_token, fingerprint, login_token, redact  # noqa: E402

BIN = Path(__file__).resolve().parents[2] / "bin"
# Made at run time, so no scanner takes them for real ones and nothing token-shaped is in git.
LOGIN = "gh" + "o_" + "L" * 36
APP_A, APP_B = "gh" + "s_" + "A" * 36, "gh" + "s_" + "B" * 36
OTHER = "gh" + "p_" + "C" * 36
PR = "/repos/acme/shop/pulls/7"
CHECKS = 3


class GitHub:
    """Quota, ETags, GraphQL, App tokens and the App form, as far as the hub uses them."""

    def __init__(self):
        self.asked, self.used, self.left = [], {}, {}     # every request; what each token paid; what it has left
        self.bodies, self.sees, self.rules = {}, {}, []   # path -> body; token -> paths it may see; (test, answer) tried first
        self.gate = None
        self.public_key = None
        self.lock = threading.Lock()
        fake = self

        class Page(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def serve(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                token = (self.headers.get("authorization") or "").partition(" ")[2]
                with fake.lock:
                    fake.asked.append((self.command, self.path, token, body, dict(self.headers.items())))
                if fake.gate:
                    fake.gate.wait(20)
                status, headers, data = fake.answer(self.command, self.path, token, body, self.headers)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                if status != 304:
                    self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = serve

            def log_message(self, *_):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def answer(self, method, target, token, body, headers):
        path = urlsplit(target).path
        for test, reply in self.rules:
            if test(method, path, token):
                return reply
        if path.startswith("/app"):
            return self.as_app(method, path, token)
        resource = "graphql" if path == "/graphql" else "core"
        with self.lock:
            left = self.left.setdefault((token, resource), 5000)
            if left <= 0:
                return 403, self.rate(token, resource), b'{"message":"API rate limit exceeded"}'
        if path == "/graphql":
            data = json.dumps(self.graphql(json.loads(body))).encode()
        elif path not in self.bodies or path not in self.sees.get(token, self.bodies):
            return 404, self.pay(token, resource), b'{"message":"Not Found"}'
        else:
            data = self.bodies[path]
            etag = '"%s"' % hashlib.sha256(token.encode() + data).hexdigest()[:20]
            if headers.get("if-none-match") == etag:   # what the live API did on 25 Dec 2026: 30 of these moved `used` by 1, less than idle
                return 304, {**self.rate(token, resource), "etag": etag}, b""
            return 200, {**self.pay(token, resource), "etag": etag, "content-type": "application/json"}, data
        return 200, {**self.pay(token, resource), "content-type": "application/json"}, data

    def pay(self, token, resource):
        with self.lock:
            self.left[token, resource] -= 1
            self.used[token] = self.used.get(token, 0) + 1
        return self.rate(token, resource)

    def rate(self, token, resource):
        return {"x-ratelimit-limit": "5000", "x-ratelimit-remaining": str(self.left[token, resource]), "x-ratelimit-reset": str(int(time.time()) // 3600 * 3600 + 3600),
                "x-ratelimit-resource": resource}

    @staticmethod
    def graphql(ask):
        data = {"rateLimit": {"cost": 1, "remaining": 4999}}
        for alias, inner in re.findall(r"(r\d+): repository\([^)]*\) \{(.*)\}", ask["query"]):
            data[alias] = {place: None if number == "404" else {
                "number": int(number), "title": f"PR {number}", "url": f"https://github.com/acme/shop/pull/{number}", "state": "OPEN", "isDraft": False, "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN", "headRefName": "b", "headRefOid": f"{int(number):040x}", "baseRefName": "main", "reviewDecision": "APPROVED",
                "autoMergeRequest": {"mergeMethod": "SQUASH"}, "latestReviews": {"nodes": [{"state": "APPROVED", "author": {"login": "ann"}}]},
                "commits": {"nodes": [{"commit": {"oid": "x", "statusCheckRollup": {"state": "FAILURE" if number == "9" else "SUCCESS", "contexts": {
                    "totalCount": 150 if number == "9" else 1, "nodes": [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS", "detailsUrl": "u"}]}}}}]},
            } for place, number in re.findall(r"(p\d+): pullRequest\(number: (\d+)\)", inner)}
        return {"data": data}

    def as_app(self, method, path, jwt):
        if path.startswith("/app-manifests/"):
            return 201, {}, json.dumps({"id": 5, "client_id": "Iv1.x", "slug": "acme-agent-reads", "pem": self.pem, "client_secret": "cs-never-kept", "webhook_secret": "wh-never-kept"}).encode()
        text, _, signature = jwt.rpartition(".")
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "s").write_bytes(base64.urlsafe_b64decode(signature + "=="))
            (Path(folder) / "p").write_text(self.public_key)
            good = subprocess.run(["openssl", "dgst", "-sha256", "-verify", f"{folder}/p", "-signature", f"{folder}/s"], input=text.encode(), capture_output=True).returncode == 0
        claims = json.loads(base64.urlsafe_b64decode(text.split(".")[1] + "=="))
        if not good or not claims["iat"] < time.time() < claims["exp"] <= claims["iat"] + 600:
            return 401, {}, b"{}"
        if method == "POST":
            return 201, {}, json.dumps({"token": APP_A, "expires_at": "2099-01-01T00:00:00Z"}).encode()
        if path == "/app":
            return 200, {}, json.dumps({"html_url": "https://github.com/apps/acme-agent-reads"}).encode()
        one = {"id": 77, "account": {"login": "Acme"}, "repository_selection": "all", "html_url": "https://github.com/settings/installations/77", "permissions": dict.fromkeys(app_init.GENERAL, "read")}
        return 200, {}, json.dumps(one if path.endswith("/77") else [one]).encode()

    def paths(self):
        return [target for _, target, *_ in self.asked]


def app(name, secret, owner="acme"):
    return Token(name, "app", fingerprint("app", name), owner=owner, secret=secret)


class Case(unittest.TestCase):
    def setUp(self):
        self.github = GitHub()
        self.addCleanup(self.github.close)
        self.github.bodies = {PR: b'{"number":7,"state":"open"}', "/repos/acme/shop": b'{"id":1}', "/user": b'{"login":"me"}'}
        self.folder = Path(tempfile.mkdtemp(prefix="ghh-", dir="/tmp"))   # a Unix socket's path may hold 104 letters
        self.addCleanup(shutil.rmtree, self.folder, True)

    def hub(self, *apps, login=LOGIN, folder="etags"):
        hub = Hub(Store(self.folder / folder), login_token(login) if login else None, apps, "hub_key", self.github.url)
        self.addCleanup(hub.upstream.close)
        return hub

    def ask(self, hub, target=PR, method="GET", token="hub_key", body=b"", **headers):
        return hub.handle(method, target, {"Authorization": f"Bearer {token}", **headers}, body)

    def set_left(self, hub, **left):
        """GitHub's own books, and what the hub has read off them so far."""
        for token in hub.pool.tokens():
            if token.name in left:
                for resource in ("core", "graphql"):
                    self.github.left[token.secret, resource] = left[token.name]
                    token.budget(resource).remaining = left[token.name]


class Etag(Case):
    def test_an_unchanged_answer_is_free_and_whole(self):
        hub = self.hub()
        first = self.ask(hub)
        self.assertEqual((200, "paid", 1), (first.status, first.how, self.github.used[LOGIN]))
        for _ in range(50):
            again = self.ask(hub)
            self.assertEqual((200, first.body, "free"), (again.status, again.body, again.how))
        self.assertEqual(1, self.github.used[LOGIN], "50 more reads, and GitHub charged for none")
        self.assertEqual(4999, self.github.left[LOGIN, "core"])
        self.assertEqual("application/json", again.headers["content-type"])
        self.assertEqual(51.0, hub.status()["times_less"])

    def test_it_outlives_the_program(self):
        body = self.ask(self.hub()).body
        again = self.ask(self.hub())
        self.assertEqual((body, "free", 1), (again.body, again.how, self.github.used[LOGIN]))

    def test_a_change_is_seen_at_once(self):
        hub = self.hub()
        self.ask(hub)
        self.github.bodies[PR] = b'{"number":7,"state":"closed"}'
        self.assertEqual(b'{"number":7,"state":"closed"}', self.ask(hub).body)
        self.assertEqual("free", self.ask(hub).how)

    def test_a_client_with_the_same_etag_gets_304(self):
        hub = self.hub()
        etag = self.ask(hub).headers["etag"]
        self.assertEqual((304, b""), (lambda a: (a.status, a.body))(self.ask(hub, **{"If-None-Match": etag})))

    def test_callers_never_share_an_answer(self):
        hub = self.hub()
        self.github.sees[OTHER] = []
        self.assertEqual(200, self.ask(hub).status)
        self.assertEqual(404, self.ask(hub, token=OTHER).status, "a token that may not see it must not get the cached body")
        self.assertEqual(200, self.ask(hub, **{"Accept": "application/vnd.github.diff"}).status)
        self.assertEqual(2, self.github.used[LOGIN], "another Accept is another answer")

    def test_a_key_names_one_request_only(self):
        base = ("GET", "/repos/a/b", "x=1&y=2", "s", "v")
        same = [("get", "/repos/a/b", "y=2&x=1", "s", "v")]
        other = [("POST", *base[1:]), ("GET", "/repos/a/c", *base[2:]), (*base[:2], "x=2&y=1", "s", "v"), (*base[:3], "t", "v"), (*base[:4], "w"),
                 ("GET", "/repos/a/b", "", "sv", ""), ("GET", "/repos/a/b", "", "s", "v")]
        self.assertEqual({keys.cache_key(*base)}, {keys.cache_key(*one) for one in same})
        self.assertEqual(8, len({keys.cache_key(*one) for one in [base, *other]}))
        self.assertNotEqual(keys.cache_key("GET", "/x", "a=1&a=2", "s"), keys.cache_key("GET", "/x", "a=2&a=1", "s"), "repeats keep their order")

    def test_damaged_files_are_dropped(self):
        store = Store(self.folder / "etags")
        heads = [dict(zip(keys.FIELDS, ("GET", f"/{n}", "", "s", "")), etag=f'"{n}"') for n in range(4)]
        names = [keys.cache_key(*(head[field] for field in keys.FIELDS)) for head in heads]
        for name, head in zip(names, heads):
            store.put(name, Entry(head, {}, b"body"))
        store.file(names[0]).write_bytes(store.file(names[0]).read_bytes() + b"x")      # cut or grown
        os.replace(store.file(names[1]), store.file("0" * 64) if store.file("0" * 64).parent.mkdir(exist_ok=True) is None else "")   # another's name
        self.assertIsNone(Store(self.folder / "etags").get(names[0]))
        self.assertEqual((3, 2), (lambda r: (r["checked"], r["dropped"]))(store.verify()))
        self.assertEqual(2, len(store.files()))
        for file in [*store.files(), store.folder]:
            self.assertEqual(0, stat.S_IMODE(file.stat().st_mode) & 0o077, file)
        store.disk_bytes = 0
        self.assertEqual(2, store.trim())


class Forever(Case):
    TREE, COMMIT = f"/repos/acme/shop/git/trees/{'a' * 40}", f"/repos/acme/shop/commits/{'a' * 40}"

    def setUp(self):
        super().setUp()
        self.github.bodies.update({path: b'{"sha":"a"}' for path in (self.TREE, self.TREE + "/x", self.COMMIT, self.COMMIT + "/check-runs", "/repos/acme/shop/git/trees/main")})

    def test_a_tree_is_asked_for_once(self):
        hub = self.hub()
        got = [self.ask(hub, self.TREE) for _ in range(3)] + [self.ask(self.hub(), self.TREE)]
        self.assertEqual((["paid", "kept", "kept", "kept"], 1), ([one.how for one in got], len(self.github.asked)))
        self.assertEqual({(200, b'{"sha":"a"}')}, {(one.status, one.body) for one in got})

    def test_whatever_can_change_is_still_asked(self):
        hub = self.hub()
        for path in (self.COMMIT, self.COMMIT + "/check-runs", "/repos/acme/shop/git/trees/main", PR):
            self.assertEqual(["paid", "free"], [self.ask(hub, path).how for _ in range(2)], path)
        self.assertEqual("paid", self.ask(hub, self.TREE).how)
        self.assertEqual("paid", self.ask(hub, self.TREE + "?recursive=1").how, "another question")
        self.assertEqual(["paid", "free"], [self.ask(hub, self.TREE, token=OTHER).how for _ in range(2)], "GitHub decides each time what a stranger may see")


class Joining(Case):
    def held(self):
        self.github.gate = threading.Event()
        self.addCleanup(self.github.gate.set)

    def until(self, true):
        end = time.monotonic() + 15
        while not true():
            self.assertLess(time.monotonic(), end, "waited 15 s")
            time.sleep(0.005)

    def test_twenty_at_once_are_one_call(self):
        hub = self.hub()
        server = Server(hub, sock=self.folder / "s").start()
        self.addCleanup(server.stop)
        self.held()

        def one(_):
            line = http.client.HTTPConnection("127.0.0.1", server.port, timeout=30)
            self.addCleanup(line.close)
            line.request("GET", PR, headers={"Authorization": "Bearer hub_key"})
            got = line.getresponse()
            return got.status, got.read(), got.headers["x-siso-hub"]

        with ThreadPoolExecutor(20) as agents:
            answers = [agents.submit(one, n) for n in range(20)]
            self.until(lambda: hub.flights.joined == 19)
            self.github.gate.set()
            got = [answer.result() for answer in answers]
        self.assertEqual([PR], self.github.paths(), "GitHub saw exactly one request")
        self.assertEqual({(200, self.github.bodies[PR])}, {one[:2] for one in got})
        self.assertEqual((1, 19), ([one[2] for one in got].count("paid"), [one[2] for one in got].count("joined")))
        self.assertEqual(1, self.github.used[LOGIN])

    def test_nobody_joins_a_question_from_before_a_write(self):
        hub = self.hub()
        self.held()
        with ThreadPoolExecutor(3) as agents:
            before = agents.submit(self.ask, hub)
            self.until(lambda: len(self.github.asked) == 1)
            write = agents.submit(self.ask, hub, PR + "/merge", "PUT", LOGIN)
            self.until(lambda: len(self.github.asked) == 2)
            after = agents.submit(self.ask, hub)
            self.until(lambda: len(self.github.asked) == 3)
            self.github.gate.set()
            self.assertEqual(["paid", "passed", "paid"], [one.result().how for one in (before, write, after)])
        self.assertEqual(0, hub.flights.joined)

    def test_a_failure_reaches_everyone_and_is_not_kept(self):
        hub = self.hub()
        hub.upstream = Upstream("http://127.0.0.1:9")
        self.assertEqual(502, self.ask(hub).status)
        hub.upstream = Upstream(self.github.url)
        self.addCleanup(hub.upstream.close)
        self.assertEqual(200, self.ask(hub).status)

    def test_a_change_is_never_joined_or_repeated(self):
        for text in ("mutation { x }", "query q { a } mutation m { b }", "subscription { x }", "# hi\nmutation { x }", 7):
            self.assertIsNone(__import__("gh_hub.hub", fromlist=["x"]).read_only(json.dumps({"query": text}).encode()), text)
        hub, body = self.hub(), json.dumps({"query": "mutation { merge }"}).encode()
        self.assertEqual(["passed", "passed"], [self.ask(hub, "/graphql", "POST", LOGIN, body).how for _ in range(2)])
        self.assertEqual(2, len(self.github.asked))


class Batch(Case):
    REFS = [f"acme/shop#{n}" for n in range(1, 11)]

    def test_ten_pull_requests_are_one_request(self):
        got = batch.run(self.hub(), "hub", self.REFS)
        self.assertEqual(["/graphql"], self.github.paths())
        self.assertEqual((1, 1), (got["requests"], got["points"]))
        self.assertEqual(self.REFS, [pr["ref"] for pr in got["prs"]])
        first, ninth = got["prs"][0], got["prs"][8]
        self.assertEqual(("OPEN", f"{1:040x}", "MERGEABLE", "SQUASH", "SUCCESS", True), tuple(first[k] for k in ("state", "head_sha", "mergeable", "auto_merge", "rollup", "checks_complete")))
        self.assertEqual(([{"by": "ann", "state": "APPROVED"}], [{"name": "test", "state": "SUCCESS", "url": "u"}]), (first["reviews"], first["checks"]))
        self.assertEqual(("FAILURE", 150, False), (ninth["rollup"], ninth["checks_total"], ninth["checks_complete"]), "a failure past the first page still shows")

    def test_more_than_25_missing_ones_and_apps(self):
        hub = self.hub(app("a", APP_A))
        got = batch.run(hub, "hub", [f"acme/shop#{n}" for n in range(1, 27)] + ["else/where#1", "https://github.com/else/where/pull/404", "acme/shop#1"])
        self.assertEqual((3, 29), (len(self.github.asked), len(got["prs"])))
        self.assertEqual([APP_A, APP_A, LOGIN], [token for _, _, token, *_ in self.github.asked], "an App pays for its owner, the login for the rest")
        self.assertIn("no such pull request", got["prs"][27]["error"])

    def test_only_names_reach_the_question(self):
        for bad in ('a/b#1") { x }', 'a"/b#1', "a/b", "a/b#0", "a/b#x", "../b#1", ""):
            self.assertRaises(ValueError, batch.parse, bad)


class Governor(Case):
    def test_a_low_app_hands_over_to_a_fresh_one(self):
        hub = self.hub(app("low", APP_A), app("fresh", APP_B))
        self.set_left(hub, low=50, fresh=4900)
        self.assertEqual(200, self.ask(hub).status)
        self.assertEqual({APP_B: 1}, self.github.used)

    def test_a_low_app_is_spared_even_when_it_knows_the_answer(self):
        hub = self.hub(app("low", APP_A), app("fresh", APP_B))
        self.set_left(hub, low=4900, fresh=100)
        self.ask(hub)
        self.set_left(hub, low=50, fresh=100)
        self.ask(hub)
        self.assertEqual({APP_A: 1, APP_B: 1}, self.github.used)

    def test_an_app_that_runs_dry_is_replaced_in_the_same_call(self):
        hub = self.hub(app("dry", APP_A), app("fresh", APP_B))
        self.set_left(hub, dry=0, fresh=4900)
        hub.pool.apps[0].budgets.clear()   # the hub does not know yet
        hub.pool.apps[0].budget("core").remaining = 5001
        self.assertEqual((200, "paid"), (lambda a: (a.status, a.how))(self.ask(hub)))
        self.assertEqual([APP_A, APP_B], [token for _, _, token, *_ in self.github.asked])

    def test_the_app_that_knows_the_answer_is_asked_again(self):
        hub = self.hub(app("a", APP_A), app("b", APP_B))
        self.ask(hub)
        for _ in range(5):
            self.assertEqual("free", self.ask(hub).how)
        self.assertEqual(1, sum(self.github.used.values()))

    def test_the_last_calls_of_the_login_are_for_writes(self):
        hub = self.hub()
        self.set_left(hub, login=199)
        answer = self.ask(hub)
        self.assertEqual((429, "hub", []), (answer.status, answer.how, self.github.asked))
        self.assertIn(b"kept for merges", answer.body)
        self.github.bodies[PR + "/merge"] = b"{}"
        self.assertEqual((200, "passed"), (lambda a: (a.status, a.how))(self.ask(hub, PR + "/merge", "PUT", LOGIN)))

    def test_what_the_app_may_not_see_the_login_answers(self):
        hub = self.hub(app("a", APP_A))
        self.github.sees[APP_A] = []
        self.assertEqual((200, {APP_A: 1, LOGIN: 1}), (self.ask(hub).status, self.github.used))
        self.set_left(hub, login=10)
        self.assertEqual(429, self.ask(hub, PR + "?x=1").status, "never the App's 404 as if the pull request did not exist")

    def test_answers_about_the_asker_come_from_the_login(self):
        hub = self.hub(app("a", APP_A))
        for path in ("/user", "/repos/acme/shop", PR + "/reviews"):
            self.ask(hub, path)
        query = {"query": "query($owner:String!){repository(owner:$owner,name:\"shop\"){viewerPermission}}", "variables": {"owner": "acme"}}
        self.ask(hub, "/graphql", "POST", body=json.dumps(query).encode())
        self.assertEqual({LOGIN}, {token for _, _, token, *_ in self.github.asked})
        query["query"] = "query($owner:String!){repository(owner:$owner,name:\"shop\"){id}}"
        self.ask(hub, "/graphql", "POST", body=json.dumps(query).encode())
        self.assertEqual(APP_A, self.github.asked[-1][2])

    def test_too_fast_means_everyone_waits_and_no_token_is_swapped(self):
        hub = self.hub(app("a", APP_A), app("b", APP_B))
        self.github.rules = [(lambda *_: True, (403, {"retry-after": "30"}, b'{"message":"You have exceeded a secondary rate limit"}'))]
        self.assertEqual(403, self.ask(hub).status)
        self.assertEqual(1, len(self.github.asked))
        answer = self.ask(hub)
        self.assertEqual((429, 1), (answer.status, len(self.github.asked)), "the next read does not leave the machine")
        self.assertIn(int(answer.headers["retry-after"]), range(25, 31))

    def test_quiet_lasts_as_long_as_github_says_and_holds_writes_too(self):
        pool, now = self.hub().pool, time.time()
        for headers, seconds in (({"retry-after": "7"}, 7), ({"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(now) + 900)}, 900), ({}, 240), ({"retry-after": "soon"}, 480)):
            pool.quiet_until = 0.0
            pool.slow_down(headers)
            self.assertAlmostEqual(seconds, pool.quiet_until - now, delta=3)
        pool.slow_down({})
        self.assertEqual(4, pool.strikes, "calls that were under way are not another strike")

        hub = self.hub()
        self.github.rules = [(lambda method, *_: method == "POST", (403, {"retry-after": "30"}, b'{"message":"You have exceeded a secondary rate limit"}'))]
        self.assertEqual(403, self.ask(hub, PR + "/comments", "POST", LOGIN, b"{}").status)
        self.assertEqual([429, 429], [self.ask(hub, PR).status, self.ask(hub, PR + "/comments", "POST", LOGIN, b"{}").status])
        self.assertEqual(1, len(self.github.asked), "nothing left the machine after that")

    def test_an_app_pays_only_for_what_it_may_read(self):
        ci, code = app("ci", APP_A), app("code", APP_B)
        ci.reads, code.reads = frozenset({"checks", "actions"}), frozenset({"contents", "pull_requests"})
        hub = self.hub(ci, code)
        for path, payer in ((PR, APP_B), ("/repos/acme/shop/commits/a/b/check-runs", APP_A), ("/repos/acme/shop/actions/runs", APP_A), ("/repos/acme/shop/commits/x", APP_B),
                            ("/repos/acme/shop/contents/actions/x", APP_B), ("/repos/acme/shop/issues/1", LOGIN), ("/repos/acme/shop/actions/runners", LOGIN)):
            self.github.bodies[path] = b"{}"
            self.ask(hub, path)
            self.assertEqual((path, payer), (path, self.github.asked[-1][2]))
        self.ask(hub, "/graphql", "POST", body=b'{"query":"query{x}","variables":{"owner":"acme"}}')
        self.assertEqual(LOGIN, self.github.asked[-1][2], "a GraphQL question may need any of them")

    def test_a_new_hour_fills_the_budget(self):
        token = login_token(LOGIN)
        token.saw({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "3", "x-ratelimit-reset": str(int(time.time()) + 100)})
        token.saw({"x-ratelimit-limit": "5000", "x-ratelimit-remaining": "9", "x-ratelimit-reset": str(int(time.time()) + 100)})
        self.assertEqual(3, token.budget("core").remaining, "an older answer that arrives late does not raise it")
        token.budgets["core"].reset = time.time() - 1
        self.assertEqual(5000, token.budget("core").remaining)
        token.saw({"x-ratelimit-limit": "30", "x-ratelimit-remaining": "28", "x-ratelimit-reset": str(int(time.time()) + 60), "x-ratelimit-resource": "search"})
        self.assertTrue(token.budget("search").above(200), "search allows 30 a minute; the reserve shrinks with it")


class Speed(Case):
    def pace(self):
        now, naps = [1000.0], []
        return Pace(lambda: now[0], lambda seconds: (naps.append(seconds), now.__setitem__(0, now[0] + seconds))), now, naps

    def test_reads_leave_half_of_the_minute_to_writes(self):
        for api, half in (("rest", 450), ("graphql", 1000)):
            pace, now, naps = self.pace()
            for _ in range(half):
                self.assertEqual(0, pace.enter(api))
            now[0] += 20
            self.assertEqual((0, []), (pace.enter(api, write=True), naps), "a write goes at once")
            self.assertEqual((0, [40]), (pace.enter(api), naps), "a read waits until the first ones are a minute old")

    def test_writes_by_the_minute_and_the_hour(self):
        pace, now, naps = self.pace()
        for _ in range(500):
            self.assertEqual(0, pace.enter("rest", write=True))
        self.assertEqual([60] * 6, naps, "80 a minute")
        self.assertEqual(3600 - 360, pace.enter("rest", write=True), "the 501st in an hour is told when to come back")

    def test_a_hub_at_its_pace_says_so_and_sends_nothing(self):
        hub = self.hub()
        hub.pace.enter = lambda *_, **__: 90.0
        for answer in (self.ask(hub), self.ask(hub, PR + "/comments", "POST", LOGIN, b"{}")):
            self.assertEqual((429, True), (answer.status, 88 <= int(answer.headers["retry-after"]) <= 91))
        self.assertEqual([], self.github.asked)


class Doors(Case):
    def test_only_this_machine_can_knock(self):
        hub = self.hub()
        for bind in ("0.0.0.0", "::", "192.168.1.5", ".".join(map(str, (100, 64, 0, 1))), "example.com", ""):
            with self.assertRaisesRegex(ValueError, "refusing to listen"):
                Server(hub, bind=bind)
        server = Server(hub)
        self.addCleanup(server.stop)
        self.assertEqual("127.0.0.1", server.doors[0].server_address[0])
        opened = Server(hub, bind="0.0.0.0", allow_non_loopback=True)
        self.addCleanup(opened.stop)
        self.assertEqual("0.0.0.0", opened.doors[0].server_address[0])
        self.assertRaises(ValueError, Upstream, "http://api.example.com")

    def test_a_stranger_gets_nothing_and_the_key_only_reads(self):
        hub = self.hub()
        self.assertEqual(401, hub.handle("GET", PR, {}).status)
        self.assertEqual(403, self.ask(hub, PR + "/merge", "PUT").status)
        self.assertEqual([], self.github.asked)
        server = Server(hub, sock=self.folder / "s").start()
        self.addCleanup(server.stop)
        self.assertEqual(0o600, stat.S_IMODE((self.folder / "s").stat().st_mode))
        for path, want in (("/_hub/status", 401), ("/_hub/health", 200)):
            line = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
            line.request("GET", path)
            self.assertEqual(want, line.getresponse().status)
            line.close()


class Secrets(Case):
    HIDDEN = (LOGIN, APP_A, APP_B, OTHER)

    def leaks(self, text):
        return [secret[:4] for secret in self.HIDDEN if secret in text] + (["pem"] if "PRIVATE KEY" in text else [])

    def test_no_token_is_printed_logged_or_stored(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            hub = self.hub(app("a", APP_A), app("b", APP_B))
            for token in ("hub_key", LOGIN, OTHER):
                self.ask(hub, token=token)
            self.set_left(hub, a=0, b=0, login=0)
            print(self.ask(hub, PR + "?z=1").body, hub.status(), hub.pool.tokens(), self.ask(hub).headers)
            hub.upstream.send = lambda *_, **__: (_ for _ in ()).throw(OSError(f"broke with {LOGIN} and {APP_A}"))
            self.set_left(hub, login=4000)
            broke = self.ask(hub, PR + "?y=1")
            print(broke.body)
        self.assertEqual((502, True), (broke.status, b"<secret>" in broke.body))
        stored = "".join(file.read_bytes().decode() for file in hub.store.files())
        self.assertTrue(stored)
        self.assertEqual([], self.leaks(out.getvalue() + err.getvalue() + stored))
        self.assertEqual(["gho_", "pem"], self.leaks(f"{LOGIN} -----BEGIN " + "PRIVATE KEY-----"), "the check itself can find one")
        self.assertEqual("x <secret> y <secret>", redact(f"x {OTHER} y " + "-----BEGIN RSA {0}-----\nabc\n-----END RSA {0}-----".format("PRIVATE KEY")))


class Apps(Case):
    @classmethod
    def setUpClass(cls):
        made = subprocess.run(["openssl", "genrsa", "2048"], capture_output=True, text=True, check=True)
        cls.pem = made.stdout
        cls.public = subprocess.run(["openssl", "rsa", "-pubout"], input=made.stdout, capture_output=True, text=True, check=True).stdout

    def setUp(self):
        super().setUp()
        self.github.pem, self.github.public_key = self.pem, self.public

    def test_two_clicks_make_an_app_the_hub_can_use(self):
        folder = self.folder / "config/siso/gh-apps"
        setup = app_init.Setup("acme", folder=folder, api=self.github.url)
        server = setup.serve()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(setup.upstream.close)

        def visit(path, host=None):
            line = http.client.HTTPConnection("127.0.0.1", server.server_address[1], timeout=20)
            line.request("GET", path, headers={"Host": host} if host else {})
            got = line.getresponse()
            with contextlib.closing(line):
                return got.status, got.headers.get("location"), got.read().decode()

        self.assertEqual(403, visit("/", "evil.example")[0])
        status, _, page = visit("/")
        self.assertIn(f'action="https://github.com/settings/apps/new?state={setup.state}"', page)
        manifest = json.loads(__import__("html").unescape(re.search(r'name="manifest" value="([^"]*)"', page)[1]))
        self.assertEqual({"read"}, set(manifest["default_permissions"].values()))
        for job in app_init.JOBS:
            less = app_init.Setup("acme", job=job, folder=folder).manifest()["default_permissions"]
            self.assertEqual(({"read"}, True), (set(less.values()), set(less) < set(manifest["default_permissions"])), job)
        self.assertFalse(manifest["public"])
        self.assertEqual(400, visit("/created?code=abc&state=forged")[0])
        self.assertFalse(folder.exists())
        self.assertEqual((302, "https://github.com/apps/acme-agent-reads/installations/new"), visit(f"/created?code=abc&state={setup.state}")[:2])
        self.assertEqual(200, visit("/installed")[0])
        self.assertTrue(setup.done.is_set())
        self.assertEqual({"acme.json", "acme.pem"}, {file.name for file in folder.iterdir()})
        for file in (folder, *folder.iterdir()):
            self.assertEqual(0, stat.S_IMODE(file.stat().st_mode) & 0o077, file)
        self.assertNotIn("never-kept", (folder / "acme.json").read_text())

        records = app_records(self.folder / "config")
        self.assertEqual(app_init.GENERAL, app_token(records[0]).reads, "what GitHub granted, not what was asked for")
        hub = self.hub(*(app_token(record) for record in records), login=None)
        self.assertEqual([], hub.find_owners())
        self.assertEqual(200, self.ask(hub).status)
        self.assertEqual({APP_A: 1}, self.github.used)
        minted = [path for path in self.github.paths() if path.endswith("access_tokens")]
        self.ask(hub, PR + "?a=1")
        self.assertEqual(1, len(minted), "one token lasts the hour")
        hub.pool.apps[0].expires = time.time() + 60
        self.ask(hub, PR + "?a=2")
        self.assertEqual(2, len([path for path in self.github.paths() if path.endswith("access_tokens")]))
        (folder / "acme.pem").chmod(0o644)
        hub = self.hub(app_token({**records[0], "owner": ""}), folder="second")
        self.assertRegex(hub.find_owners()[0], "chmod 600")

    def test_apps_the_older_setup_made_are_used_too(self):
        config = self.folder / "config"
        (config / "siso-stack/policy.d").mkdir(parents=True)
        key = self.folder / "k.pem"
        key.write_text(self.pem)
        key.chmod(0o600)
        (config / "siso-stack/policy.d/house.json").write_text(json.dumps({"house": "x", "githubApp": {"clientId": "Iv1.x", "installationId": "77", "privateKeyPath": str(key)}}))
        (config / "siso-stack/policy.d/none.json").write_text("{}")
        hub = self.hub(*(app_token(record) for record in app_records(config)))
        self.assertEqual([], hub.find_owners())
        self.assertEqual(["acme"], [token.owner for token in hub.pool.apps], "GitHub says whose it is")
        self.ask(hub)
        self.assertEqual({APP_A: 1}, self.github.used)

    def test_a_second_app_needs_a_job_and_no_key_is_shown(self):
        env = {**os.environ, "XDG_CONFIG_HOME": str(self.folder / "config"), "SISO_GH_HUB_API": self.github.url}
        key = self.folder / "download.pem"
        key.write_text(self.pem)

        def run(*args):
            done = subprocess.run([sys.executable, str(BIN / "siso-gh-app-init"), "--owner", "acme", *args], capture_output=True, text=True, env=env, timeout=30)
            self.assertNotIn("PRIVATE KEY", done.stdout + done.stderr)
            return done

        self.assertIn("https://github.com/settings/apps/new?name=acme-agent-reads", run("--print").stdout)
        self.assertEqual(0, run("--app-id", "5", "--key-file", str(key)).returncode)
        self.assertIn("already has an installed App", run("--print").stderr)
        refused = run("--name", "acme-two", "--app-id", "6", "--key-file", str(key))
        self.assertEqual((2, True), (refused.returncode, "already has" in refused.stderr))
        self.assertIn("apps/new?name=acme-nightly-ci", run("--job", "nightly CI", "--print").stdout)


class Command(Case):
    GH = '''#!/bin/sh
[ "$1 $2" = "auth token" ] && { echo "$FAKE_LOGIN"; exit; }
echo "$@"; [ -n "$GH_CONFIG_DIR" ] && grep unix "$GH_CONFIG_DIR/config.yml"; echo "token ${GH_TOKEN:-none}"
'''

    def setUp(self):
        super().setUp()
        (self.folder / "gh").write_text(self.GH)
        (self.folder / "gh").chmod(0o755)
        self.state = self.folder / "state"
        self.env = {**{k: v for k, v in os.environ.items() if k not in (*cli.OWN_LOGIN, "GH_CONFIG_DIR", "GH_HOST")}, "FAKE_LOGIN": LOGIN, "PATH": f"{self.folder}:{os.environ['PATH']}",
                    "SISO_GH_HUB_DIR": str(self.state), "SISO_GH_HUB_API": self.github.url, "XDG_CONFIG_HOME": str(self.folder / "config")}
        self.addCleanup(self.run_, "stop")

    def run_(self, *args, **env):
        return subprocess.run([sys.executable, str(BIN / "siso-gh-hub"), *args], capture_output=True, text=True, env={**self.env, **env}, timeout=40)

    def test_from_the_shell(self):
        with ThreadPoolExecutor(4) as agents:
            got = list(agents.map(lambda _: self.run_("get", PR.lstrip("/")), range(4)))
        self.assertEqual({(0, '{"number":7,"state":"open"}\n')}, {(one.returncode, one.stdout) for one in got}, got[0].stderr)
        self.assertEqual(1, self.github.used[LOGIN], "four at once started one hub")
        batched = self.run_("batch-prs", "--table", "acme/shop#1", "acme/shop#404")
        self.assertEqual((1, True), (batched.returncode, "acme/shop#1  open" in batched.stdout), batched.stderr)
        self.assertEqual(2, self.run_("batch-prs", "nonsense").returncode)
        self.assertRegex(self.run_("status").stdout, r"login .* core 49\d\d/5000")

        gh = str(self.folder / "gh")
        read = self.run_("exec", gh, "pr", "view", "7").stdout
        self.assertIn(f"http_unix_socket: {self.state}/hub.sock", read)
        self.assertIn(f"token {(self.state / 'hub.key').read_text()}", read)
        self.assertEqual("pr merge 7\ntoken none\n", self.run_("exec", gh, "pr", "merge", "7").stdout)
        self.assertEqual(f"pr view 7\ntoken {OTHER}\n", self.run_("exec", gh, "pr", "view", "7", GH_TOKEN=OTHER).stdout, "a caller's own token stays its own")
        said = "".join(one.stdout + one.stderr for one in (*got, batched)) + (self.state / "hub.log").read_text()
        self.assertEqual([], [secret for secret in Secrets.HIDDEN if secret in said])
        self.assertEqual(0, self.run_("stop").returncode)
        self.assertEqual(1, self.run_("status").returncode)

    def test_which_gh_calls_go_through(self):
        for line in ("pr view 7", "pr checks 7 -R a/b", "run list -w ci.yml", "api repos/a/b/pulls/7 --jq .state", "api -X GET repos/a/b/issues -f state=all", "api repos/a/b/pulls --paginate",
                     "api graphql -f query=query{viewer{login}}", "api -H Accept:x repos/a/b"):
            self.assertTrue(cli.through_hub(line.split()), line)
        for line in ("pr merge 7", "pr view 7 --web", "pr view -w", "pr checks 7 --watch", "run view 5 --log", "run view 5 --log-failed", "api repos/a/b/issues -f title=x", "api -X POST repos/a/b/x",
                     "api -XDELETE repos/a/b", "api --method=PATCH repos/a/b", "api repos/a/b/issues --input -", "api repos/a/b/actions/runs/5/logs", "api repos/a/b/zipball/main", "auth token",
                     "api graphql -f query=mutation{x}", "api graphql -F query=@q.gql", "api -iX DELETE repos/a/b", "api -H Authorization:x repos/a/b", "api", "", "pr", "repo clone a/b", "secret set X"):
            self.assertFalse(cli.through_hub(line.split()), line)


class Blood(unittest.TestCase):
    """blood/ghkey.blood holds the same three lines. Python and Blood both have to make these keys out of them."""
    LINES = "".join(json.dumps(dict(zip((*keys.FIELDS, "etag"), one))) + "\n" for one in (
        ("get", "/repos/a/b", "y=2&x=1&&x=0", "scope", "accept=application/json", '"e1"'), ("GET", "/repos/é/b", "", "", "", 'W/"e2"'), ("POST", "/graphql", "q", "s", "v", "")))
    WANT = ("ecc39d1578c40499c347c0c438ba7650d6ca10151f671ce3bb16fbbae9dec334\t\"e1\"\n", "8aa549408a94650e28a59f27bacd0bf9cf834c8a4ac7f7ed8d7506c90f492fc9\tW/\"e2\"\n", "143f7d5b01678ec16883f61054ced4c04cf905b075837dd3e4a7839872ed979f\t\n")

    def test_python(self):
        self.assertEqual("".join(self.WANT), keys.index_lines(self.LINES))

    def test_blood(self):
        helper, blood = keys.blood_helper(), shutil.which("blood")
        if not helper and not blood:
            self.skipTest("no Blood on this machine; Python does the work")
        with tempfile.TemporaryDirectory() as folder:
            if not helper:
                helper = f"{folder}/siso-ghkey"
                subprocess.run([blood, "--db", f"{folder}/db", "build", "ghkey_cli.main", "-o", helper], cwd=Path(__file__).parent / "blood", check=True, timeout=300)
            many = "".join(json.dumps({"method": "GET", "path": f"/r/{n}", "query": f"b={n}&a=é&b=1", "scope": "s" * (n % 40), "variant": "\t\"\\", "etag": f'W/"{n}"'}) + "\n" for n in range(2000))
            for text in (self.LINES, many):
                self.assertEqual(keys.index_lines(text), subprocess.run([helper], input=text.encode(), capture_output=True, check=True).stdout.decode())

    def test_a_helper_that_fails_is_ignored(self):
        old = os.environ.get("SISO_GH_HUB_BLOOD")
        self.addCleanup(lambda: os.environ.pop("SISO_GH_HUB_BLOOD") if old is None else os.environ.update(SISO_GH_HUB_BLOOD=old))
        os.environ["SISO_GH_HUB_BLOOD"] = shutil.which("false")
        self.assertEqual(("".join(self.WANT), "python"), keys.index(self.LINES))


if __name__ == "__main__":
    unittest.main()
