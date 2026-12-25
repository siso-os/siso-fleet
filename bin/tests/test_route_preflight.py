"""Offline tests for `siso-route preflight` and control_plane.provider_probe.

Every probe talks to fakes: an injected fetch, or a throwaway HTTP server on 127.0.0.1 for the CLI path. T3
settings, Claude home settings, the run history (T3's database) and the probe cache live in a temp dir.
Covers: probe ok, no keys (catalog without the model), home settings overriding the T3 base URL, seat hub
states, capability constraints, unreachable + cache, the isolation rule table, alternatives, and a secret canary
that must never reach stdout, stderr or the cache.
"""
import argparse
import http.server
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import launch_preflight as LP  # noqa: E402
from control_plane import provider_probe as PP  # noqa: E402

CLI = ROOT / "bin" / "siso-route"
CANARY = "CANARY-SECRET-sk-" + "ant-oat01-" + "do-not-leak"
LOCAL = "00000000-0000-0000-0000-000000000001"
REMOTE = "00000000-0000-0000-0000-000000000002"
ROSTER = [{"name": "laptop", "env": LOCAL, "ssh": None}, {"name": "worker", "env": REMOTE, "ssh": "worker-host"}]
MODEL = "claude-opus-5-5"


def t3_db(userdata):
    """T3's run history in `userdata`: the file the probe itself looks for, so its name is written in one place."""
    asked = []
    with mock.patch.object(PP.os.path, "exists", lambda path: asked.append(path)):
        PP.last_run("any", MODEL, userdata)
    return asked[0]


def make_userdata(tmp, gateway="http://127.0.0.1:8081", hub="http://127.0.0.1:8318", runs=()):
    """T3 userdata with five Claude instances: gateway-routed, hub pool, hub seat, direct and disabled."""
    homes = {}
    for name, env in (("gw", {"ANTHROPIC_BASE_URL": gateway, "ANTHROPIC_API_KEY": CANARY}),
                      ("direct", {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}),
                      ("plain", {})):
        home = os.path.join(tmp, f"home-{name}")
        os.makedirs(home)
        with open(os.path.join(home, "settings.json"), "w") as f:
            json.dump({"env": env}, f)
        homes[name] = home
    secret_env = [{"name": "ANTHROPIC_AUTH_TOKEN", "value": CANARY, "sensitive": True},
                  {"name": "CLAUDE_CODE_OAUTH_TOKEN", "value": CANARY}]
    settings = {"providerInstances": {
        # T3 points it at the hub, but its home settings.json sends it to the gateway (today's sisoHubClaude).
        "hubViaGateway": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": homes["gw"]},
                          "environment": [{"name": "ANTHROPIC_BASE_URL", "value": hub + "/claude"}] + secret_env},
        "hubPool": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": homes["plain"]},
                    "environment": [{"name": "ANTHROPIC_BASE_URL", "value": hub + "/claude"}] + secret_env},
        "hubSeat": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": homes["plain"]},
                    "environment": [{"name": "ANTHROPIC_BASE_URL", "value": hub + "/claude/seat/s2"}] + secret_env},
        "direct": {"driver": "claudeAgent", "enabled": True, "config": {"homePath": homes["direct"]}},
        "off": {"driver": "claudeAgent", "enabled": False, "config": {"homePath": homes["plain"]}},
        "codexy": {"driver": "codex", "enabled": True,
                   "environment": [{"name": "SISO_HUB_KEY", "value": CANARY, "sensitive": True}]},
    }}
    ud = os.path.join(tmp, "userdata")
    os.makedirs(ud)
    with open(os.path.join(ud, "settings.json"), "w") as f:
        json.dump(settings, f)
    with open(os.path.join(ud, "environment-id"), "w") as f:
        f.write(LOCAL + "\n")
    con = sqlite3.connect(t3_db(ud))
    con.execute("CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, "
                "ordinal INTEGER, provider TEXT, provider_thread_id TEXT, status TEXT, requested_at TEXT, "
                "completed_at TEXT, payload_json TEXT, provider_instance_id TEXT)")
    for i, (pid, model, status, at) in enumerate(runs):
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (f"r{i}", "t", i, "claudeAgent", None, status, at, at,
                     json.dumps({"modelSelection": {"model": model}, "text": CANARY}), pid))
    con.commit()
    con.close()
    return ud


def hub_health(*seats):
    return {"ok": True, "claudeSeats": [dict(name=n, enabled=e, hasCred=c, source="file", coolingSec=cool)
                                        for n, e, c, cool in seats], "codexSeats": []}


class FakeFetch:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, url, timeout):
        self.calls.append(url)
        assert timeout <= 3, "probes must use a short timeout"
        hit = self.routes.get(url)
        if hit is None or isinstance(hit, Exception):
            raise OSError("ConnectionRefusedError")
        status, body = hit
        return status, json.dumps(body).encode()


GW_WITHOUT = {"http://127.0.0.1:8081/v1/models": (200, {"data": [{"id": "claude-gpt-5-6-sol-high[1m]"}]})}
GW_WITH = {"http://127.0.0.1:8081/v1/models": (200, {"data": [{"id": MODEL}]})}
HUB_OK = {"http://127.0.0.1:8318/health": (200, hub_health(("s1", True, True, 0), ("s2", True, True, 0)))}
NOW_RUN = "2026-12-18T03:00:00Z"
NOW_TS = 1797562800.0 + 3600  # 2026-12-18T04:00:00Z


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "cache")
        env = mock.patch.dict(os.environ, SISO_ROUTE_CACHE_DIR=self.cache)
        env.start()
        self.addCleanup(env.stop)

    def userdata(self, **kw):
        return make_userdata(self.tmp.name, **kw)

    def run_route(self, ud, fetch, *argv):
        ns = argparse.ArgumentParser()
        LP.route_arguments(ns.add_subparsers(dest="cmd"))
        a = ns.parse_args(["preflight", *argv])
        out = io.StringIO()
        rc = LP.route_main(a, stdout=out, roster=ROSTER, userdata=ud, fetch=fetch)
        return rc, out.getvalue()


class ProbeTests(Base):
    def test_gateway_lists_model_is_ok(self):
        r = PP.probe_uncached("hubViaGateway", MODEL, userdata=self.userdata(), fetch=FakeFetch(GW_WITH))
        self.assertEqual(r["verdict"], "ok")
        self.assertEqual(r["probe"], "gateway GET /v1/models")

    def test_home_settings_override_t3_base_url_and_no_keys_blocks(self):
        fetch = FakeFetch(GW_WITHOUT)
        r = PP.probe_uncached("hubViaGateway", MODEL, userdata=self.userdata(), fetch=fetch)
        self.assertEqual(r["base_url"], "http://127.0.0.1:8081")
        self.assertEqual(r["base_url_source"], "home settings.json env")
        self.assertEqual(r["verdict"], "block")
        self.assertIn("does not list claude-opus-5-5", r["reason"])
        self.assertEqual(fetch.calls, ["http://127.0.0.1:8081/v1/models"])

    def test_one_m_suffix_counts_as_listed(self):
        fetch = FakeFetch({"http://127.0.0.1:8081/v1/models": (200, {"data": [{"id": MODEL + "[1m]"}]})})
        self.assertEqual(PP.probe_uncached("hubViaGateway", MODEL, userdata=self.userdata(), fetch=fetch)["verdict"], "ok")

    def test_gateway_needing_token_is_unverified_not_blocked(self):
        fetch = FakeFetch({"http://127.0.0.1:8081/v1/models": (401, {})})
        r = PP.probe_uncached("hubViaGateway", MODEL, userdata=self.userdata(), fetch=fetch)
        self.assertEqual(r["verdict"], "unverified")
        self.assertIn("client token", r["reason"])
        self.assertTrue(r["owner_step"])

    def test_unreachable_gateway_is_unverified(self):
        r = PP.probe_uncached("hubViaGateway", MODEL, userdata=self.userdata(), fetch=FakeFetch({}))
        self.assertEqual(r["verdict"], "unverified")
        self.assertIn("unreachable", r["reason"])

    def test_hub_pool_ready(self):
        r = PP.probe_uncached("hubPool", MODEL, userdata=self.userdata(), fetch=FakeFetch(HUB_OK))
        self.assertEqual((r["verdict"], r["probe"]), ("ok", "seat-hub GET /health"))

    def test_hub_seat_without_credential_blocks(self):
        fetch = FakeFetch({"http://127.0.0.1:8318/health": (200, hub_health(("s1", True, True, 0), ("s2", True, False, 0)))})
        r = PP.probe_uncached("hubSeat", MODEL, userdata=self.userdata(), fetch=fetch)
        self.assertEqual(r["verdict"], "block")
        self.assertIn("no enabled seat with a credential", r["reason"])

    def test_hub_missing_seat_blocks_and_cooling_seat_warns(self):
        ud = self.userdata()
        gone = FakeFetch({"http://127.0.0.1:8318/health": (200, hub_health(("s1", True, True, 0)))})
        self.assertEqual(PP.probe_uncached("hubSeat", MODEL, userdata=ud, fetch=gone)["verdict"], "block")
        cool = FakeFetch({"http://127.0.0.1:8318/health": (200, hub_health(("s2", True, True, 120)))})
        r = PP.probe_uncached("hubSeat", MODEL, userdata=ud, fetch=cool)
        self.assertEqual(r["verdict"], "unverified")
        self.assertIn("cooling", r["reason"])

    def test_disabled_instance_blocks_without_probing(self):
        fetch = FakeFetch({})
        r = PP.probe_uncached("off", MODEL, userdata=self.userdata(), fetch=fetch)
        self.assertEqual(r["verdict"], "block")
        self.assertEqual(fetch.calls, [])

    def test_direct_uses_run_history(self):
        ud = self.userdata(runs=[("direct", MODEL, "failed", "2026-12-17T01:00:00Z"),
                                 ("direct", MODEL, "completed", NOW_RUN)])
        fetch = FakeFetch({})
        r = PP.probe_uncached("direct", MODEL, userdata=ud, fetch=fetch, now=NOW_TS)
        self.assertEqual((r["verdict"], r["probe"]), ("ok", "t3 runs"))
        self.assertEqual(fetch.calls, [], "a direct upstream is never contacted")

    def test_direct_last_run_failed_or_absent_is_unverified_with_owner_step(self):
        ud = self.userdata(runs=[("direct", MODEL, "completed", "2026-12-17T01:00:00Z"),
                                 ("direct", MODEL, "failed", NOW_RUN)])
        r = PP.probe_uncached("direct", MODEL, userdata=ud, fetch=FakeFetch({}), now=NOW_TS)
        self.assertEqual(r["verdict"], "unverified")
        self.assertIn("failed at", r["reason"])
        self.assertIn("tokenless readiness endpoint", r["owner_step"])
        r = PP.probe_uncached("direct", "claude-sonnet-5-5", userdata=ud, fetch=FakeFetch({}), now=NOW_TS)
        self.assertEqual(r["verdict"], "unverified")

    def test_non_loopback_gateway_is_never_contacted(self):
        ud = make_userdata(self.tmp.name, gateway="http://gateway.example.com:8081")
        fetch = FakeFetch({})
        r = PP.probe_uncached("hubViaGateway", MODEL, userdata=ud, fetch=fetch)
        self.assertEqual((r["verdict"], fetch.calls), ("unverified", []))

    def test_other_drivers_are_unverified(self):
        r = PP.probe_uncached("codexy", "gpt-6.3-astra", userdata=self.userdata(), fetch=FakeFetch({}))
        self.assertEqual(r["verdict"], "unverified")

    def test_sensitive_or_secret_named_base_url_is_never_read(self):
        ud = self.userdata()
        path = os.path.join(ud, "settings.json")
        with open(path) as f:
            doc = json.load(f)
        doc["providerInstances"]["sens"] = {"driver": "claudeAgent", "enabled": True, "environment": [
            {"name": "ANTHROPIC_BASE_URL", "value": f"http://127.0.0.1:9/{CANARY}", "sensitive": True}]}
        doc["providerInstances"]["named"] = {"driver": "claudeAgent", "enabled": True, "environment": [
            {"name": "ANTHROPIC_AUTH_BASE_URL", "value": f"http://127.0.0.1:9/{CANARY}"}]}
        with open(path, "w") as f:
            json.dump(doc, f)
        for pid in ("sens", "named"):
            r = PP.probe_uncached(pid, MODEL, userdata=ud, fetch=FakeFetch({}))
            self.assertIsNone(r["base_url"])
            self.assertNotIn(CANARY, json.dumps(r))

    def test_safe_url_drops_userinfo_and_query(self):
        self.assertEqual(PP.safe_url(f"http://u:{CANARY}@127.0.0.1:8081/x/?k={CANARY}"), "http://127.0.0.1:8081/x")
        self.assertIsNone(PP.safe_url("file:///etc/passwd"))

    def test_cache_hit_skips_probe_and_expires(self):
        ud = self.userdata()
        fetch = FakeFetch({})
        first = PP.probe("hubViaGateway", MODEL, env_id=LOCAL, userdata=ud, fetch=fetch, now=1000.0)
        self.assertEqual((first["verdict"], first["cached"]), ("unverified", False))
        again = PP.probe("hubViaGateway", MODEL, env_id=LOCAL, userdata=ud, fetch=fetch, now=1000.0 + 120)
        self.assertTrue(again["cached"])
        self.assertEqual(len(fetch.calls), 1)
        PP.probe("hubViaGateway", MODEL, env_id=LOCAL, userdata=ud, fetch=fetch, now=1000.0 + PP.CACHE_TTL_S + 1)
        self.assertEqual(len(fetch.calls), 2)
        self.assertEqual(oct(os.stat(os.path.join(self.cache, "provider-probe.json")).st_mode & 0o777), "0o600")

    def test_local_candidates_same_driver_enabled_only(self):
        self.assertEqual(sorted(PP.local_candidates("hubViaGateway", self.userdata())),
                         ["direct", "hubPool", "hubSeat", "hubViaGateway"])


class IsolationRuleTests(unittest.TestCase):
    def test_rule_table(self):
        self.assertEqual(LP.isolation_finding("delegate_task", "worktree", "remote", "worker", REMOTE)[0], "block")
        f = LP.isolation_finding("delegate_task", "worktree", "remote", "worker", REMOTE)[1]
        self.assertEqual(f["code"], "ISOLATION_UNSUPPORTED")
        self.assertIn(f"t3_thread_launch with environmentId {REMOTE}", f["fix"])
        self.assertIn('"baseRef": "origin/main"', f["fix"])
        self.assertIn("delegate_task with isolation omitted", f["fix"])
        self.assertIsNone(LP.isolation_finding("delegate_task", "worktree", "local", "laptop", LOCAL))
        self.assertIsNone(LP.isolation_finding("t3_thread_launch", "worktree", "remote", "worker", REMOTE))
        self.assertIsNone(LP.isolation_finding("delegate_task", "shared", "remote", "worker", REMOTE))
        kind, f = LP.isolation_finding("delegate_task", "worktree", "unknown", "x", REMOTE)
        self.assertEqual((kind, f["code"]), ("warn", "ISOLATION_UNVERIFIED"))

    def test_env_resolution(self):
        self.assertEqual(LP.resolve_env("Worker", ROSTER), (REMOTE, "worker"))
        self.assertEqual(LP.resolve_env(LOCAL, ROSTER), (LOCAL, "laptop"))
        with self.assertRaises(LP.PreflightError):
            LP.resolve_env("nowhere", ROSTER)

    def test_local_env_falls_back_to_roster(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(LP.local_env_id(ROSTER, d), (LOCAL, "fleet.json local machine"))
            self.assertEqual(LP.local_env_id([], d), (None, None))


class RoutePreflightTests(Base):
    def test_no_keys_blocks_and_names_working_alternative(self):
        ud = self.userdata(runs=[("direct", MODEL, "completed", "2099-01-01T00:00:00Z")])
        rc, out = self.run_route(ud, FakeFetch({**GW_WITHOUT, **HUB_OK}), "--env", "laptop", "--provider",
                                 "hubViaGateway", "--model", MODEL, "--isolation", "worktree", "--json")
        res = json.loads(out)
        self.assertEqual((rc, res["verdict"], res["codes"]), (1, "BLOCK", ["PROVIDER_CANNOT_SERVE_MODEL"]))
        alts = [a["provider"] for a in res["alternatives"]]
        self.assertEqual(sorted(alts), ["direct", "hubPool", "hubSeat"])
        self.assertIn("Launch with providerInstanceId", res["findings"][0]["fix"])
        self.assertEqual(res["checks"]["isolation"], "ok")

    def test_failing_alternatives_are_not_offered(self):
        ud = self.userdata()
        bad_hub = {"http://127.0.0.1:8318/health": (200, hub_health(("s1", True, False, 0), ("s2", True, False, 0)))}
        rc, out = self.run_route(ud, FakeFetch({**GW_WITHOUT, **bad_hub}), "--env", LOCAL, "--provider",
                                 "hubViaGateway", "--model", MODEL)
        self.assertEqual(rc, 1)
        self.assertNotIn("alternatives:", out)
        self.assertIn("No other provider instance on laptop lists claude-opus-5-5", out)

    def test_probe_ok_passes(self):
        rc, out = self.run_route(self.userdata(), FakeFetch(GW_WITH), "--env", "laptop", "--provider",
                                 "hubViaGateway", "--model", MODEL, "--isolation", "worktree")
        self.assertEqual(rc, 0, out)
        self.assertTrue(out.startswith("PREFLIGHT PASS "))
        self.assertIn("provider ok: gateway lists", out)

    def test_unreachable_warns_but_passes(self):
        rc, out = self.run_route(self.userdata(), FakeFetch({}), "--env", "laptop", "--provider",
                                 "hubViaGateway", "--model", MODEL)
        self.assertEqual(rc, 0)
        self.assertIn("PREFLIGHT PASS with 1 warning(s)", out)
        self.assertIn("WARN PROVIDER_UNVERIFIED", out)
        self.assertIn("Owner step:", out)

    def test_remote_delegate_worktree_blocks(self):
        fetch, ud = FakeFetch({}), self.userdata()
        rc, out = self.run_route(ud, fetch, "--env", "worker", "--provider", "hubPool", "--model",
                                 MODEL, "--isolation", "worktree", "--via", "delegate_task", "--json")
        res = json.loads(out)
        self.assertEqual((rc, res["codes"]), (1, ["ISOLATION_UNSUPPORTED"]))
        self.assertEqual(res["summary"]["scope"], "remote")
        self.assertEqual([w["code"] for w in res["warnings"]], ["PROVIDER_UNVERIFIED"])
        self.assertEqual(fetch.calls, [], "a remote environment's providers are not probed from here")
        rc, _ = self.run_route(ud, fetch, "--env", "worker", "--provider", "hubPool", "--model",
                               MODEL, "--isolation", "worktree", "--via", "t3_thread_launch")
        self.assertEqual(rc, 0)

    def test_capability_constraint_blocks_with_text(self):
        caps = {"providers": [
            {"providerInstanceId": "claudeAcme", "models": [{"id": MODEL}], "canRunChildTask": True,
             "constraints": ["Provider is not authenticated."]},
            {"providerInstanceId": "claudeAgent", "models": [{"id": MODEL}], "canRunChildTask": True, "constraints": []},
            {"providerInstanceId": "stuck", "models": [{"id": MODEL}], "canRunChildTask": False, "constraints": []},
        ]}
        path = os.path.join(self.tmp.name, "caps.json")
        with open(path, "w") as f:
            json.dump(caps, f)
        ud = self.userdata()
        rc, out = self.run_route(ud, FakeFetch({}), "--env", "worker", "--provider", "claudeAcme",
                                 "--model", MODEL, "--capabilities", path, "--json")
        res = json.loads(out)
        self.assertEqual((rc, res["codes"]), (1, ["PROVIDER_CONSTRAINED"]))
        self.assertIn("Provider is not authenticated.", res["findings"][0]["msg"])
        self.assertEqual([a["provider"] for a in res["alternatives"]], ["claudeAgent"])
        rc, out = self.run_route(ud, FakeFetch({}), "--env", "worker", "--provider", "stuck",
                                 "--model", MODEL, "--capabilities", path, "--json")
        self.assertIn("canRunChildTask is false", json.loads(out)["findings"][0]["msg"])

    def test_capabilities_catalog_and_short_list(self):
        caps = {"providers": [
            {"providerInstanceId": "p", "models": [{"id": "claude-sonnet-5-5"}], "omittedModels": 3, "constraints": []},
            {"providerInstanceId": "q", "models": [{"id": "claude-sonnet-5-5"}], "constraints": []},
        ]}
        path = os.path.join(self.tmp.name, "caps.json")
        with open(path, "w") as f:
            json.dump(caps, f)
        ud = self.userdata()
        rc, out = self.run_route(ud, None, "--env", "worker", "--provider", "p", "--model", MODEL,
                                 "--capabilities", path, "--no-probe", "--json")
        res = json.loads(out)
        self.assertEqual(rc, 0, "a model missing from a short catalog only WARNs")
        self.assertIn("MODEL_UNLISTED", [w["code"] for w in res["warnings"]])
        rc, out = self.run_route(ud, None, "--env", "worker", "--provider", "q", "--model", MODEL,
                                 "--capabilities", path, "--no-probe", "--json")
        self.assertEqual((rc, json.loads(out)["codes"]), (1, ["MODEL_NOT_IN_CATALOG"]))
        rc, out = self.run_route(ud, None, "--env", "worker", "--provider", "zz", "--model", MODEL,
                                 "--capabilities", path, "--no-probe", "--json")
        self.assertEqual(json.loads(out)["codes"], ["PROVIDER_ABSENT"])

    def test_governed_model_policy_still_applies(self):
        rc, out = self.run_route(self.userdata(), None, "--env", "laptop", "--provider", "direct", "--model",
                                 "gpt-5.6-sol", "--no-probe", "--json")
        self.assertEqual(rc, 1)
        self.assertIn("MODEL_DENIED", json.loads(out)["codes"])

    def test_no_probe_warns(self):
        fetch = FakeFetch({})
        rc, out = self.run_route(self.userdata(), fetch, "--env", "laptop", "--provider", "hubViaGateway",
                                 "--model", MODEL, "--no-probe")
        self.assertEqual((rc, fetch.calls), (0, []))
        self.assertIn("--no-probe", out)


class _Gateway(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = {"/v1/models": {"data": [{"id": "claude-minimax-m3[1m]"}]},
                "/health": hub_health(("s1", True, True, 0), ("s2", True, True, 0))}.get(self.path)
        raw = json.dumps(body or {}).encode()
        self.send_response(200 if body else 404)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        self.server.seen.append((self.path, self.headers.get("authorization"), self.headers.get("x-api-key")))

    def log_message(self, *a):
        pass


class CliTests(Base):
    """bin/siso-route preflight end to end against a loopback fake gateway; nothing secret may surface."""

    def setUp(self):
        super().setUp()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Gateway)
        self.srv.seen = []
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.ud = make_userdata(self.tmp.name, gateway=url, hub=url)

    def cli(self, *argv):
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env.update(SISO_T3_USERDATA=self.ud, SISO_ROUTE_CACHE_DIR=self.cache)
        return subprocess.run([sys.executable, str(CLI), "preflight", *argv], capture_output=True, text=True,
                              env=env, cwd=self.tmp.name, timeout=60)

    def test_cli_block_pass_and_no_secret_anywhere(self):
        outputs = []
        for argv, want in (
            (["--provider", "hubViaGateway", "--isolation", "worktree", "--via", "delegate_task"], 1),
            (["--provider", "hubViaGateway", "--json"], 1),
            (["--provider", "hubPool"], 0),
            (["--provider", "hubPool", "--json"], 0),
        ):
            p = self.cli("--env", LOCAL, "--model", MODEL, *argv)
            self.assertEqual(p.returncode, want, p.stdout + p.stderr)
            outputs += [p.stdout, p.stderr]
        self.assertIn("PROVIDER_CANNOT_SERVE_MODEL", outputs[0])
        self.assertIn("hubPool", outputs[0])
        with open(os.path.join(self.cache, "provider-probe.json")) as f:
            outputs.append(f.read())
        for text in outputs:
            self.assertNotIn(CANARY, text)
        self.assertTrue(self.srv.seen)
        self.assertTrue(all(auth is None and key is None for _p, auth, key in self.srv.seen),
                        "probes must not send credentials")

    def test_cli_bad_input_exits_2(self):
        self.assertEqual(self.cli("--env", "nowhere", "--provider", "x", "--model", MODEL).returncode, 2)
        self.assertEqual(self.cli("--env", LOCAL, "--provider", "x").returncode, 2)
        self.assertEqual(self.cli("--env", LOCAL, "--provider", "x", "--model", MODEL,
                                  "--capabilities", os.path.join(self.tmp.name, "missing.json")).returncode, 2)
        bad = os.path.join(self.tmp.name, "bad.json")
        with open(bad, "w") as f:
            f.write('{"providers": 3}')
        self.assertEqual(self.cli("--env", LOCAL, "--provider", "x", "--model", MODEL,
                                  "--capabilities", bad).returncode, 2)


if __name__ == "__main__":
    unittest.main()
