"""Tests for siso-lease-plane: throwaway 127.0.0.1 servers and temp DBs only.

Never touches live servers, live config, or the real ~/.local/state/siso-control/leases.sqlite.
Every test isolates HOME to a temp dir, guards sqlite3.connect against the real default DB path,
and asserts in tearDown that the real default DB was neither opened nor modified.
"""

import http.server
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import leases as L
from control_plane import mcp as MCP

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

CLI = str(ROOT / "bin" / "siso-lease-plane")
TOK = "test-lease-tok-do-not-use-live"
REAL_HOME = os.path.expanduser("~")
REAL_STATE_DIR = os.path.realpath(os.path.join(REAL_HOME, ".local", "state", "siso-control"))
REAL_DEFAULT_DB = os.path.join(REAL_STATE_DIR, "leases.sqlite")
REAL_CLIENT_CFG = os.path.realpath(os.path.join(REAL_HOME, ".config", "siso-control", "lease-client.json"))
EXPECTED_COLUMNS = [
    "id",
    "owner",
    "machine",
    "repo",
    "paths",
    "goal",
    "branch",
    "pr",
    "kind",
    "created_at",
    "heartbeat_at",
    "expires_at",
]
_ORIG_SQLITE_CONNECT = sqlite3.connect
_OLD_LEASES_CACHE = None
PRIVATE = (ROOT / "factory").is_dir()   # a public copy has no factory/


def _stat_sig(path):
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _load_origin_main_leases():
    global _OLD_LEASES_CACHE
    if _OLD_LEASES_CACHE is not None:
        return _OLD_LEASES_CACHE
    has_main = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "-q", "--verify", "origin/main"], capture_output=True).returncode == 0
    ref = "origin/main" if PRIVATE or has_main else "HEAD"   # a public copy that was never pushed has only its one commit
    src = subprocess.run(
        ["git", "-C", str(ROOT), "show", f"{ref}:tools/control_plane/leases.py"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    tmp = tempfile.mkdtemp(prefix="old-leases-mod-")
    path = os.path.join(tmp, "old_leases.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(src)
    spec = importlib.util.spec_from_file_location("origin_main_leases", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _OLD_LEASES_CACHE = mod
    return mod


def _start_server(srv):
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    t.start()
    return f"http://127.0.0.1:{srv.server_address[1]}"


def _stop_server(srv):
    srv.shutdown()
    srv.server_close()


class LeasePlaneTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="siso-lease-test-")
        self.real_sig_before = (
            _stat_sig(REAL_DEFAULT_DB),
            _stat_sig(REAL_DEFAULT_DB + "-wal"),
            _stat_sig(REAL_DEFAULT_DB + "-shm"),
            _stat_sig(REAL_CLIENT_CFG),
        )
        self.opened_real = []
        self._saved_env = os.environ.copy()
        for k in list(os.environ):
            if k.startswith(("SISO_LEASE", "SISO_CONTROL")):
                del os.environ[k]
        os.environ["HOME"] = self.tmp
        # default_db_path() prefers a mounted vault disk, which is the real shared database
        vault = mock.patch.object(L, "VAULT", os.path.join(self.tmp, "vault"))
        vault.start()
        self.addCleanup(vault.stop)

        def guarded_connect(database, *args, **kwargs):
            raw = os.fspath(database)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            if raw != ":memory:" and not raw.startswith("file::memory:"):
                clean = raw[5:].split("?", 1)[0] if raw.startswith("file:") else raw
                resolved = os.path.realpath(os.path.abspath(clean))
                if resolved == REAL_DEFAULT_DB or resolved.startswith(REAL_STATE_DIR + os.sep):
                    self.opened_real.append(resolved)
                    raise AssertionError(f"test attempted to open real default lease DB: {resolved}")
            return _ORIG_SQLITE_CONNECT(database, *args, **kwargs)

        sqlite3.connect = guarded_connect

    def tearDown(self):
        sqlite3.connect = _ORIG_SQLITE_CONNECT
        os.environ.clear()
        os.environ.update(self._saved_env)
        shutil.rmtree(self.tmp, ignore_errors=True)
        real_sig_after = (
            _stat_sig(REAL_DEFAULT_DB),
            _stat_sig(REAL_DEFAULT_DB + "-wal"),
            _stat_sig(REAL_DEFAULT_DB + "-shm"),
            _stat_sig(REAL_CLIENT_CFG),
        )
        self.assertEqual(self.opened_real, [], "real default lease DB was opened")
        self.assertEqual(real_sig_after, self.real_sig_before, "real default lease DB or config changed")

    def db(self, name="leases.sqlite"):
        return os.path.join(self.tmp, name)

    def serve(self, store=None, token=TOK, mod=L):
        store = store or mod.LeaseStore(self.db())
        srv = mod.make_server(store, "127.0.0.1", 0, token=token)
        url = _start_server(srv)
        self.addCleanup(_stop_server, srv)
        return store, srv, url

    def run_cli(self, *args, env=None, start=inproc.run):
        e = {
            k: v
            for k, v in self._saved_env.items()
            if not k.startswith("SISO_LEASE") and not k.startswith("SISO_CONTROL")
        }
        e["HOME"] = self.tmp
        if env:
            e.update(env)
        kw = {"capture_output": True, "timeout": 20} if start is subprocess.run else {}
        p = start([sys.executable, CLI, *args], text=True, env=e, **kw)
        return p.returncode, p.stdout, p.stderr

    def write_client_cfg(self, url, token=TOK):
        cfg_dir = os.path.join(self.tmp, ".config", "siso-control")
        os.makedirs(cfg_dir, exist_ok=True)
        tok_path = os.path.join(cfg_dir, "token")
        with open(tok_path, "w", encoding="utf-8") as f:
            f.write(token + "\n")
        cfg_path = os.path.join(cfg_dir, "lease-client.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump({"url": url, "token_file": tok_path}, f)
        return cfg_path, tok_path

    def test_01_mini_same_default_path_claims_survive(self):
        O = _load_origin_main_leases()
        shared_db = L.default_db_path()
        self.assertTrue(shared_db.startswith(self.tmp))
        old_store = O.LeaseStore(shared_db)
        for i in range(8):
            old_store.claim(
                owner=f"agent-{i}",
                machine="mini",
                repo="siso",
                paths=[f"dir{i}/file.py"],
                goal=f"zz{i}qq unique{i}",
                ttl_min=60,
            )
        self.assertEqual(old_store.list()["count"], 8)

        new_store, _, url = self.serve(L.LeaseStore(shared_db))
        with new_store._conn() as c:
            cols = [r[1] for r in c.execute("PRAGMA table_info(leases)")]
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(cols, EXPECTED_COLUMNS)
        self.assertNotIn("pending_releases", tables)

        self.write_client_cfg(url)
        client = L.get_store()
        self.assertIsInstance(client, L.RemoteStore)
        self.assertEqual(client.list()["count"], 8)
        self.assertEqual(
            client.check(repo="siso", paths=["dir0/file.py"], owner="peer")["status"], "conflict"
        )
        claimed = client.claim(owner="mini-agent", repo="siso", paths=["dir99/"], goal="extra")
        self.assertEqual(claimed["status"], "ok")
        self.assertEqual(client.heartbeat(claimed["lease"]["id"])["status"], "ok")
        self.assertEqual(client.release(claimed["lease"]["id"])["status"], "ok")
        self.assertEqual(client.list()["count"], 8)

        rc, out, err = self.run_cli("--json", "list", start=subprocess.run)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["count"], 8)

    def test_02_cross_version_old_and_new_both_directions(self):
        O = _load_origin_main_leases()
        # Old client -> new server
        new_db = self.db("new-srv.sqlite")
        _, _, new_url = self.serve(L.LeaseStore(new_db))
        old_client = O.RemoteStore(new_url, TOK)
        r1 = old_client.dispatch(
            "claim",
            {
                "owner": "old-cli",
                "machine": "worker",
                "repo": "siso",
                "paths": ["a.py"],
                "goal": "work",
                "ttl_min": 10,
            },
        )
        self.assertEqual(r1["status"], "ok")
        r_conf = old_client.dispatch(
            "claim",
            {
                "owner": "other-old",
                "machine": "worker",
                "repo": "siso",
                "paths": ["a.py"],
                "goal": "clash",
                "ttl_min": 10,
            },
        )
        self.assertEqual(r_conf["status"], "conflict")
        self.assertEqual(old_client.dispatch("list", {})["count"], 1)
        self.assertEqual(old_client.dispatch("heartbeat", {"id": r1["lease"]["id"]})["status"], "ok")
        self.assertEqual(old_client.dispatch("release", {"id": r1["lease"]["id"]})["status"], "ok")

        # New client -> old server (client sends id; old server ignores it cleanly)
        old_db = self.db("old-srv.sqlite")
        _, _, old_url = self.serve(O.LeaseStore(old_db), mod=O)
        new_client = L.RemoteStore(old_url, TOK)
        r2 = new_client.claim(owner="new-cli", machine="laptop", repo="siso", paths=["b.py"], goal="work")
        self.assertEqual(r2["status"], "ok")
        self.assertEqual(
            new_client.claim(owner="peer", machine="mini", repo="siso", paths=["b.py"], goal="x")["status"],
            "conflict",
        )
        self.assertEqual(new_client.heartbeat(r2["lease"]["id"])["status"], "ok")
        self.assertEqual(new_client.list()["count"], 1)
        self.assertEqual(new_client.release(r2["lease"]["id"])["status"], "ok")

        # Undo safety: old LeaseStore opens a DB created and written by new LeaseStore
        reopened = O.LeaseStore(new_db)
        self.assertEqual(reopened.list()["count"], 0)
        self.assertEqual(
            reopened.claim("undo-agent", "mini", "siso", ["c.py"], "revert check")["status"],
            "ok",
        )

    def test_03_server_down_retries_once_and_never_lies(self):
        # First verify exact retry count (2 attempts) against a 503 server
        hits = []

        class Failing503(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _fail(self):
                hits.append(self.path)
                body = json.dumps({"error": "upstream restarting"}).encode()
                self.send_response(503)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = _fail
            do_POST = _fail

        srv503 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Failing503)
        url503 = _start_server(srv503)
        self.addCleanup(_stop_server, srv503)

        c503 = L.RemoteStore(url503, TOK, timeout=0.5)
        with self.assertRaises(L.LeaseError) as ctx:
            c503.claim(owner="a", repo="siso", paths=["x.py"], goal="g")
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(str(ctx.exception), L.UNREACHABLE_MSG)
        self.assertEqual(len(hits), 2)

        # Next claim on a real server, then stop it completely and check every op
        _store, srv, url = self.serve()
        client = L.RemoteStore(url, TOK, timeout=0.5)
        lid = client.claim(owner="alice", repo="siso", paths=["x.py"], goal="work")["lease"]["id"]
        _stop_server(srv)

        for label, fn in (
            ("claim", lambda: client.claim(owner="alice", repo="siso", paths=["y.py"], goal="work")),
            ("check", lambda: client.check(repo="siso", paths=["x.py"], owner="bob")),
            ("heartbeat", lambda: client.heartbeat(lid)),
            ("release", lambda: client.release(lid)),
            ("list", lambda: client.list()),
            ("health", lambda: client.health()),
        ):
            with self.subTest(op=label):
                with self.assertRaises(L.LeaseError) as cm:
                    fn()
                self.assertEqual(cm.exception.status, 503)
                self.assertEqual(str(cm.exception), L.UNREACHABLE_MSG)
                self.assertNotIn("expired", str(cm.exception).lower())
                self.assertNotIn("not found", str(cm.exception).lower())

        self.assertFalse(os.path.exists(L.default_db_path()))
        rc, _, err = self.run_cli(
            "--json",
            "heartbeat",
            "--id",
            lid,
            env={"SISO_LEASE_URL": url, "SISO_CONTROL_TOKEN": TOK, "SISO_LEASE_TIMEOUT_S": "0.3"},
            start=subprocess.run,
        )
        self.assertEqual(rc, 3)
        self.assertEqual(json.loads(err)["error"], L.UNREACHABLE_MSG)

    def test_04_slow_8s_server_times_out_and_retries_once(self):
        hits = []
        done = threading.Event()

        class Slow8s(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                hits.append(time.monotonic())
                done.wait(8.0)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow8s)
        srv.daemon_threads = True
        url = _start_server(srv)
        self.addCleanup(done.set)
        self.addCleanup(_stop_server, srv)

        self.assertEqual(L.RemoteStore(url, TOK).timeout, 2.5)  # what every real caller gets
        client = L.RemoteStore(url, TOK, timeout=0.2)  # the same two tries, without five seconds of waiting
        with self.assertRaises(L.LeaseError) as ctx:
            client.claim(owner="slow-test", repo="siso", paths=["s.py"], goal="slow")
        self.assertEqual(ctx.exception.status, 503)
        self.assertEqual(str(ctx.exception), L.UNREACHABLE_MSG)
        self.assertEqual(len(hits), 2)  # it gave up on both tries: the server answers neither before 8 s

    def test_05_server_killed_between_commit_and_reply(self):
        store = L.LeaseStore(self.db("drop.sqlite"))
        base = L.make_handler(store, TOK)
        drops = {"n": 0}

        class DropOnce(base):
            def do_POST(self):
                if self.path == "/claim" and drops["n"] == 0:
                    drops["n"] += 1
                    n = int(self.headers.get("Content-Length") or 0)
                    payload = json.loads(self.rfile.read(n) or b"{}")
                    store.dispatch("claim", payload)
                    self.connection.close()
                    return
                super().do_POST()

        class Srv(http.server.ThreadingHTTPServer):
            allow_reuse_address = True
            daemon_threads = True

        srv = Srv(("127.0.0.1", 0), DropOnce)
        url = _start_server(srv)
        self.addCleanup(_stop_server, srv)

        client = L.RemoteStore(url, TOK, timeout=2.0)
        res = client.claim(owner="alice", machine="laptop", repo="siso", paths=["drop.py"], goal="retry")
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res.get("idempotent"))
        self.assertEqual(drops["n"], 1)
        self.assertEqual(store.list()["count"], 1)

    def test_06_retried_claim_idempotent_and_hijack_blocked(self):
        store, _, url = self.serve()
        client = L.RemoteStore(url, TOK)
        r1 = client.claim(owner="a", repo="siso", paths=["x.py"], goal="work", lease_id="ls-fixed-1")
        r2 = client.claim(owner="a", repo="siso", paths=["x.py"], goal="work", lease_id="ls-fixed-1")
        self.assertEqual(r1["lease"]["id"], "ls-fixed-1")
        self.assertEqual(r2["lease"]["id"], "ls-fixed-1")
        self.assertTrue(r2.get("idempotent"))
        self.assertEqual(store.list()["count"], 1)

        # Same (owner, repo, paths, goal) without explicit id also reuses the single row
        r3 = client.claim(owner="a", repo="siso", paths=["x.py"], goal="work")
        self.assertEqual(r3["lease"]["id"], "ls-fixed-1")
        self.assertEqual(store.list()["count"], 1)

        # Different owner cannot hijack an active lease_id
        with self.assertRaises(L.LeaseError) as ctx:
            client.claim(
                owner="mallory", repo="siso", paths=["other.py"], goal="steal", lease_id="ls-fixed-1"
            )
        self.assertEqual(ctx.exception.status, 409)

    def test_07_two_machines_claim_same_file_at_once(self):
        store, _, url = self.serve()
        barrier = threading.Barrier(2)
        results = {}

        def worker(owner, machine):
            c = L.RemoteStore(url, TOK)
            barrier.wait()
            results[owner] = c.claim(
                owner=owner, machine=machine, repo="acme-app", paths=["src/app.ts"], goal="edit"
            )

        threads = [
            threading.Thread(target=worker, args=("agent-laptop", "laptop")),
            threading.Thread(target=worker, args=("agent-worker", "worker")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        statuses = sorted(r["status"] for r in results.values())
        self.assertEqual(statuses, ["conflict", "ok"])
        self.assertEqual(store.list()["count"], 1)

    def test_08_thirty_clients_claim_at_once(self):
        store, _, url = self.serve()
        # 30 contending on the same file -> 1 ok, 29 conflict
        b1 = threading.Barrier(30)
        res1, errs1 = [], []
        lock = threading.Lock()

        def contend(i):
            c = L.RemoteStore(url, TOK, timeout=5.0)
            b1.wait()
            try:
                r = c.claim(
                    owner=f"c-{i}", machine="worker", repo="siso", paths=["shared.py"], goal=f"work-{i}"
                )
                with lock:
                    res1.append(r["status"])
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs1.append(e)

        ts = [threading.Thread(target=contend, args=(i,)) for i in range(30)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(errs1, [])
        self.assertEqual(res1.count("ok"), 1)
        self.assertEqual(res1.count("conflict"), 29)

        # 30 claiming disjoint files -> 30 ok
        b2 = threading.Barrier(30)
        res2, errs2 = [], []

        def disjoint(i):
            c = L.RemoteStore(url, TOK, timeout=5.0)
            b2.wait()
            try:
                r = c.claim(
                    owner=f"d-{i}",
                    machine="mini",
                    repo="siso",
                    paths=[f"pkg{i}/f.py"],
                    goal=f"zz{i}qq unique{i}",
                )
                with lock:
                    res2.append(r["status"])
            except Exception as e:  # noqa: BLE001
                with lock:
                    errs2.append(e)

        ts2 = [threading.Thread(target=disjoint, args=(i,)) for i in range(30)]
        for t in ts2:
            t.start()
        for t in ts2:
            t.join()
        self.assertEqual(errs2, [])
        self.assertEqual(res2.count("ok"), 30)
        self.assertEqual(store.list()["count"], 31)

    def test_09_expired_claim_frees_file(self):
        _, _, url = self.serve()
        c = L.RemoteStore(url, TOK)
        r1 = c.claim(owner="a", repo="siso", paths=["exp.py"], goal="short", ttl_min=0.005)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(c.claim(owner="b", repo="siso", paths=["exp.py"], goal="wait")["status"], "conflict")
        time.sleep(0.45)
        r2 = c.claim(owner="b", repo="siso", paths=["exp.py"], goal="after")
        self.assertEqual(r2["status"], "ok")
        self.assertGreaterEqual(r2["reaped"], 1)

    def test_10_wrong_token_rejected_without_retry(self):
        store = L.LeaseStore(self.db("auth.sqlite"))
        base = L.make_handler(store, TOK)
        attempts = []

        class Counting(base):
            def do_GET(self):
                attempts.append(self.path)
                super().do_GET()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Counting)
        url = _start_server(srv)
        self.addCleanup(_stop_server, srv)

        bad = L.RemoteStore(url, "wrong-token")
        with self.assertRaises(L.LeaseError) as ctx:
            bad.list()
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(len(attempts), 1)

        rc, _, err = self.run_cli(
            "--json",
            "list",
            env={"SISO_LEASE_URL": url, "SISO_CONTROL_TOKEN": "wrong-token"},
        )
        self.assertEqual(rc, 3)
        self.assertIn("unauthorized", err)

    def test_11_busy_locked_db_returns_503_not_400(self):
        dbp = self.db("busy.sqlite")
        store = L.LeaseStore(dbp, busy_timeout_s=0.05)
        _, _, url = self.serve(store)

        # Hold an exclusive SQLite lock from an external connection
        locker = sqlite3.connect(dbp, isolation_level=None)
        self.addCleanup(locker.close)
        locker.execute("BEGIN EXCLUSIVE")
        try:
            req = urllib.request.Request(
                url + "/claim",
                data=json.dumps({"owner": "a", "repo": "siso", "paths": ["f.py"], "goal": "g"}).encode(),
                method="POST",
                headers={"Content-Type": "application/json", "Authorization": "Bearer " + TOK},
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req, timeout=2.0)
            self.assertEqual(http_err.exception.code, 503)
            body = json.loads(http_err.exception.read())
            self.assertIn("busy", body["error"].lower())

            # Client retries once on 503 and stops with UNREACHABLE_MSG
            client = L.RemoteStore(url, TOK, timeout=2.0)
            with self.assertRaises(L.LeaseError) as client_err:
                client.claim(owner="a", repo="siso", paths=["f.py"], goal="g")
            self.assertEqual(client_err.exception.status, 503)
            self.assertEqual(str(client_err.exception), L.UNREACHABLE_MSG)
        finally:
            locker.execute("ROLLBACK")

        # Once unlocked, the same client succeeds
        ok = L.RemoteStore(url, TOK).claim(owner="a", repo="siso", paths=["f.py"], goal="g")
        self.assertEqual(ok["status"], "ok")

    def test_12_unconnected_machine_errors_no_silent_private_db(self):
        with self.assertRaises(L.LeaseError) as ctx:
            L.get_store()
        self.assertEqual(ctx.exception.status, 503)
        msg = str(ctx.exception).lower()
        self.assertIn("not connected", msg)
        self.assertIn("lease-client.json", msg)
        self.assertFalse(os.path.exists(L.default_db_path()))

        rc, _, err = self.run_cli("list")
        self.assertEqual(rc, 3)
        self.assertIn("not connected", err.lower())
        self.assertFalse(os.path.exists(L.default_db_path()))

        # Explicit --db or SISO_LEASE_DB still works for tests/local debugging
        explicit = self.db("explicit.sqlite")
        rc, out, err = self.run_cli("--db", explicit, "--json", "list")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["scope"], L.SCOPE_LOCAL)

    def test_13_overlaps_bind_security_mcp_and_plist_untouched(self):
        _, _, url = self.serve()
        c = L.RemoteStore(url, TOK)
        r1 = c.claim(owner="a", repo="siso", paths=["tools/*"], goal="refactor parser")
        r2 = c.claim(owner="b", repo="siso", paths=["tools/a.py"], goal="other", force=True)
        self.assertEqual(r1["status"], "ok")
        self.assertEqual(r2["status"], "ok")
        self.assertTrue(r2["forced"])

        # Both owners see overlaps on list and heartbeat, with no leaked LOCAL_WARNING
        listed = c.list()
        self.assertEqual(len(listed["overlaps"]), 1)
        self.assertNotIn(L.LOCAL_WARNING, listed.get("warning", ""))
        hb = c.heartbeat(r1["lease"]["id"])
        self.assertEqual(len(hb["conflicts"]), 1)
        self.assertNotIn(L.LOCAL_WARNING, hb.get("warning", ""))

        # Bind security
        with self.assertRaises(L.LeaseError):
            L.make_server(L.LeaseStore(self.db("sec.sqlite")), "0.0.0.0", 0, token=TOK)
        with self.assertRaises(L.LeaseError):
            L.make_server(L.LeaseStore(self.db("sec2.sqlite")), str(L.TAILSCALE_V4[1]), 0, token=None)

        # MCP round-trip over shared remote server + optional work_id/thread_id persistence
        claim_resp = MCP.handle(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "lease_claim",
                    "arguments": {
                        "repo": "siso-v4-link",
                        "paths": "tools/work_link.py",
                        "goal": "Link lease to Task OS work",
                        "owner": "worker-v4",
                        "work_id": "T-548",
                        "thread_id": "thread-v4-1",
                    },
                },
            },
            store=c,
        )
        self.assertFalse(claim_resp["result"]["isError"])
        claim_payload = json.loads(claim_resp["result"]["content"][0]["text"])
        self.assertEqual(claim_payload["lease"]["work_id"], "T-548")
        self.assertEqual(claim_payload["lease"]["thread_id"], "thread-v4-1")

        resp = MCP.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "lease_check",
                    "arguments": {"repo": "siso", "paths": "tools/a.py", "owner": "c"},
                },
            },
            store=c,
        )
        self.assertFalse(resp["result"]["isError"])
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["status"], "conflict")

        # Mini plist must remain untouched relative to origin/main (a public copy has no plist)
        if not PRIVATE:
            return
        diff = subprocess.run(
            ["git", "-C", str(ROOT), "diff", "origin/main", "--", "files/mini/com.siso.lease-plane.plist"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(diff, "")


if __name__ == "__main__":
    unittest.main()
