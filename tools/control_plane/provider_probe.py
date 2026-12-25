"""provider_probe: can a T3 provider instance serve a model right now? Secret-free, loopback-only, cached.

Why: a launch with sisoHubClaude + claude-opus-5-5 failed after launch with Bifrost's "no keys found for
provider: anthropic and model: X". The instance's T3 env points at the seat hub (127.0.0.1:8318/claude), but its
Claude home settings.json sets env.ANTHROPIC_BASE_URL=http://127.0.0.1:8081, which wins. 8081 is the
claude-model-catalog shim in front of Bifrost, and its tokenless GET /v1/models did not list the model.

Probe ladder, by the instance's effective ANTHROPIC_BASE_URL (home settings.json env over the T3 instance env):
  seat hub (loopback .../claude or .../claude/seat/<seat>)  GET <origin>/health: the seat(s) exist, are enabled,
                                                            hold a credential, and are not cooling down
  any other loopback gateway                                GET <base>/v1/models: the model is listed
  direct upstream (none, or a non-loopback URL)             nothing secret-free can prove readiness
then the latest completed/failed T3 run for this provider + model (T3's orchestration_v2_projection_runs,
read-only, status columns only) as supporting evidence.

Verdicts: ok, block (affirmative evidence only: disabled instance, a gateway catalog that does not list the
model, a hub seat with no credential), unverified (anything else; the caller WARNs and names the owner step).

Privacy wall: reads only driver, enabled, config.homePath and *_BASE_URL values; never a value whose name
contains TOKEN, KEY, SECRET, AUTH, PASSWORD or COOKIE, or that is marked sensitive. Sends no credential, never
contacts a non-loopback host, never prints a response body. Never reads transcripts or message text.
"""
from __future__ import annotations

import glob
import ipaddress
import json
import os
import re
import sqlite3
import tempfile
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit, urlunsplit

CACHE_TTL_S = 300
HTTP_TIMEOUT_S = 2.5
RUN_LOOKBACK_DAYS = 7
SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|AUTH|PASSWORD|COOKIE|CREDENTIAL", re.I)
HUB_PATH = re.compile(r"^/claude(?:/seat/([A-Za-z0-9._-]+))?/?$")
ANTHROPIC_MODEL = re.compile(r"^claude-(opus|sonnet|haiku|fable)-")
DIRECT_HOSTS = frozenset({"api.anthropic.com"})
MAX_TEXT = 200


def userdata_dir() -> str:
    return os.environ.get("SISO_T3_USERDATA") or os.path.expanduser("~/.t3/userdata")


def cache_dir() -> str:
    return os.environ.get("SISO_ROUTE_CACHE_DIR") or os.path.expanduser("~/.cache/siso-route")


def _short(text, limit: int = MAX_TEXT) -> str:
    s = "".join(ch if ch.isprintable() else " " for ch in str(text)).strip()
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _read_json(path: str):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def safe_url(url) -> str | None:
    """A base URL without userinfo, query or fragment; None when it is not an http(s) URL."""
    if not isinstance(url, str) or not url.strip():
        return None
    try:
        p = urlsplit(url.strip())
        port = p.port
    except ValueError:
        return None
    if p.scheme not in ("http", "https") or not p.hostname:
        return None
    host = p.hostname if ":" not in p.hostname else f"[{p.hostname}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((p.scheme, netloc, p.path.rstrip("/"), "", ""))


def _base_urls(pairs) -> dict:
    out = {}
    for name, value, sensitive in pairs:
        if not isinstance(name, str) or not name.endswith("_BASE_URL") or SECRET_NAME.search(name) or sensitive:
            continue
        url = safe_url(value)
        if url:
            out[name] = url
    return out


def instance_routing(provider_id: str, userdata: str | None = None) -> dict:
    """Secret-free routing facts for one provider instance from T3 settings and its Claude home settings."""
    settings = _read_json(os.path.join(userdata or userdata_dir(), "settings.json"))
    insts = settings.get("providerInstances") if isinstance(settings, dict) else None
    inst = insts.get(provider_id) if isinstance(insts, dict) else None
    if not isinstance(inst, dict):
        return {"exists": False if isinstance(insts, dict) else None, "driver": None, "enabled": None,
                "base_url": None, "base_url_source": None}
    env = inst.get("environment") if isinstance(inst.get("environment"), list) else []
    inst_urls = _base_urls((e.get("name"), e.get("value"), e.get("sensitive"))
                           for e in env if isinstance(e, dict))
    home = (inst.get("config") or {}).get("homePath") if isinstance(inst.get("config"), dict) else None
    home_urls = {}
    if isinstance(home, str) and home.strip():
        hs = _read_json(os.path.join(os.path.expanduser(home), "settings.json"))
        henv = hs.get("env") if isinstance(hs, dict) and isinstance(hs.get("env"), dict) else {}
        home_urls = _base_urls((k, v, False) for k, v in henv.items())
    driver = inst.get("driver") if isinstance(inst.get("driver"), str) else None
    key = "ANTHROPIC_BASE_URL"
    # Claude Code applies its settings.json env over the process env, so the home value wins.
    if key in home_urls:
        url, src = home_urls[key], "home settings.json env"
    elif key in inst_urls:
        url, src = inst_urls[key], "T3 instance environment"
    else:
        url, src = None, None
    return {"exists": True, "driver": driver, "enabled": inst.get("enabled") if isinstance(inst.get("enabled"), bool)
            else None, "base_url": url, "base_url_source": src}


def _loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def classify(base_url: str | None) -> tuple[str, str | None]:
    """(kind, seat): kind is direct, seat_hub, gateway or offbox."""
    if not base_url:
        return "direct", None
    p = urlsplit(base_url)
    if p.hostname in DIRECT_HOSTS:
        return "direct", None
    if not _loopback(p.hostname):
        return "offbox", None
    m = HUB_PATH.match(p.path or "/")
    if m:
        return "seat_hub", m.group(1)
    return "gateway", None


def http_get(url: str, timeout: float = HTTP_TIMEOUT_S) -> tuple[int, bytes]:
    """Plain GET with no credentials, no proxies and a hard timeout. Raises OSError when unreachable."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"accept": "application/json", "user-agent": "siso-route-preflight"})
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.status, r.read(1_000_000)
    except urllib.error.HTTPError as e:
        return e.code, b""
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        raise OSError(type(e).__name__) from e


def _get_json(fetch, url):
    try:
        status, body = fetch(url, HTTP_TIMEOUT_S)
    except OSError as e:
        return None, f"unreachable ({_short(e, 60) or 'error'})"
    if status != 200:
        return status, f"HTTP {status}"
    try:
        return status, json.loads(body.decode("utf-8", "replace"))
    except ValueError:
        return status, "not JSON"


def _probe_hub(base_url: str, seat: str | None, fetch) -> dict:
    p = urlsplit(base_url)
    url = urlunsplit((p.scheme, p.netloc, "/health", "", ""))
    status, doc = _get_json(fetch, url)
    out = {"probe": "seat-hub GET /health", "endpoint": url}
    seats = doc.get("claudeSeats") if isinstance(doc, dict) else None
    if not isinstance(seats, list):
        why = doc if isinstance(doc, str) else "no claudeSeats in reply"
        return {**out, "verdict": "unverified", "reason": f"seat hub {why}"}
    rows = [s for s in seats if isinstance(s, dict)]
    if seat is not None:
        rows = [s for s in rows if s.get("name") == seat]
        if not rows:
            return {**out, "verdict": "block", "reason": f"seat hub has no Claude seat named {seat!r}"}
    usable = [s for s in rows if s.get("enabled") is True and s.get("hasCred") is True]
    label = f"seat {seat!r}" if seat else f"{len(rows)} Claude seat(s)"
    if not usable:
        return {**out, "verdict": "block", "reason": f"seat hub reports no enabled seat with a credential ({label})"}
    ready = [s for s in usable if not (isinstance(s.get("coolingSec"), (int, float)) and s["coolingSec"] > 0)]
    if not ready:
        secs = min(int(s["coolingSec"]) for s in usable)
        return {**out, "verdict": "unverified", "reason": f"seat hub {label} cooling down ({secs}s left)"}
    return {**out, "verdict": "ok", "reason": f"seat hub ready ({len(ready)}/{len(rows)} seat(s) with a credential)"}


def _probe_gateway(base_url: str, model: str, fetch) -> dict:
    url = base_url.rstrip("/") + "/v1/models"
    status, doc = _get_json(fetch, url)
    out = {"probe": "gateway GET /v1/models", "endpoint": url}
    if status in (401, 403):
        return {**out, "verdict": "unverified", "reason": f"gateway model catalog needs a client token (HTTP {status})"}
    data = doc.get("data") if isinstance(doc, dict) else None
    if not isinstance(data, list):
        why = doc if isinstance(doc, str) else "reply has no data list"
        return {**out, "verdict": "unverified", "reason": f"gateway model catalog {why}"}
    ids = {d.get("id") for d in data if isinstance(d, dict) and isinstance(d.get("id"), str)}
    bare = {i[:-4] if i.endswith("[1m]") else i for i in ids}
    if model in ids or model in bare:
        return {**out, "verdict": "ok", "reason": f"gateway lists {model} ({len(ids)} model(s))"}
    return {**out, "verdict": "block",
            "reason": f"gateway at {base_url} does not list {model} ({len(ids)} model(s) listed); a launch fails "
                      "with no keys found for this model"}


def last_run(provider_id: str, model: str, userdata: str | None = None, now: float | None = None) -> dict | None:
    """Latest completed/failed T3 run for provider + model in the lookback window (status columns only)."""
    # state.sqlite, or statev<N>.sqlite after a schema change: the newest one
    data = userdata or userdata_dir()
    path = max(glob.glob("statev[0-9].sqlite", root_dir=data), default="state.sqlite")
    path = os.path.join(data, path)
    if not os.path.exists(path):
        return None
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime((now or time.time()) - RUN_LOOKBACK_DAYS * 86400))
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1)
        try:
            row = con.execute(
                "SELECT status, COALESCE(completed_at, requested_at) FROM orchestration_v2_projection_runs "
                "WHERE provider_instance_id = ? AND requested_at >= ? AND status IN ('completed', 'failed') "
                "AND json_extract(payload_json, '$.modelSelection.model') = ? ORDER BY requested_at DESC LIMIT 1",
                (provider_id, since, model)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    return {"status": str(row[0]), "at": _short(row[1], 40)}


def _owner_step(kind: str, provider_id: str, model: str, routing: dict) -> str:
    if kind == "direct":
        return (f"no secret-free readiness probe for {provider_id} (direct upstream); it needs a tokenless "
                f"readiness endpoint that reports whether {model} is servable, or one successful T3 run "
                f"of {provider_id} + {model} within {RUN_LOOKBACK_DAYS} days")
    if kind == "offbox":
        return (f"{provider_id} uses a non-loopback gateway; expose a tokenless GET /v1/models on a loopback "
                "address so preflight can read its catalog")
    if kind == "remote_env":
        return f"run `siso-route preflight` on the target machine to probe {provider_id} there"
    return f"check {routing.get('base_url') or provider_id} by hand; its readiness probe did not answer"


def probe_uncached(provider_id: str, model: str, *, userdata: str | None = None, fetch=None,
                   runs=None, now: float | None = None) -> dict:
    fetch = fetch or http_get
    runs = runs or last_run
    routing = instance_routing(provider_id, userdata)
    base = {"provider": provider_id, "model": model, "base_url": routing["base_url"],
            "base_url_source": routing["base_url_source"], "probe": "none", "endpoint": None, "owner_step": None}
    if routing["exists"] is False:
        return {**base, "verdict": "unverified", "reason": f"{provider_id} is not in this machine's T3 settings",
                "owner_step": f"pass --capabilities from the target machine, or check the id {provider_id!r}"}
    if routing["enabled"] is False:
        return {**base, "verdict": "block", "reason": f"{provider_id} is disabled in T3 settings"}
    if routing["driver"] not in (None, "claudeAgent"):
        kind = "unprobed"
    else:
        kind, seat = classify(routing["base_url"])
    res = None
    if kind == "seat_hub":
        res = _probe_hub(routing["base_url"], seat, fetch)
        if res["verdict"] == "ok" and not ANTHROPIC_MODEL.match(model):
            res = {**res, "verdict": "unverified", "reason": res["reason"] + f"; hub upstream may not serve {model}"}
    elif kind == "gateway":
        res = _probe_gateway(routing["base_url"], model, fetch)
    run = runs(provider_id, model, userdata, now)
    if run:
        base["last_run"] = run
    if res and res["verdict"] in ("ok", "block"):
        return {**base, **res}
    if run and run["status"] == "completed":
        why = f"last T3 run of {provider_id} + {model} completed at {run['at']}"
        if res:
            why = f"{res['reason']}; {why}"
        return {**base, **(res or {}), "probe": (res or {}).get("probe", "t3 runs"), "verdict": "ok", "reason": why}
    reason = res["reason"] if res else {
        "direct": f"{provider_id} talks to its upstream directly; no secret-free readiness probe",
        "offbox": f"{provider_id} uses a non-loopback gateway; not probed",
        "unprobed": f"no secret-free readiness probe for driver {routing['driver']!r}",
    }.get(kind, "not probed")
    if run and run["status"] == "failed":
        reason += f"; last T3 run of {provider_id} + {model} failed at {run['at']}"
    return {**base, **(res or {}), "verdict": "unverified", "reason": reason,
            "owner_step": _owner_step(kind if not res else "unanswered", provider_id, model, routing)}


def _cache_path() -> str:
    return os.path.join(cache_dir(), "provider-probe.json")


def _cache_load() -> dict:
    doc = _read_json(_cache_path())
    return doc if isinstance(doc, dict) else {}


def _cache_store(key: str, result: dict, now: float) -> None:
    try:
        d = cache_dir()
        os.makedirs(d, mode=0o700, exist_ok=True)
        doc = {k: v for k, v in _cache_load().items()
               if isinstance(v, dict) and now - float(v.get("at", 0)) < CACHE_TTL_S}
        doc[key] = {"at": now, "result": result}
        fd, tmp = tempfile.mkstemp(dir=d, prefix=".provider-probe.")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, sort_keys=True)
        os.replace(tmp, _cache_path())
    except (OSError, TypeError, ValueError):
        pass  # a cache that cannot be written only costs a re-probe


def probe(provider_id: str, model: str, *, env_id: str, userdata: str | None = None, fetch=None, runs=None,
          now: float | None = None, use_cache: bool = True) -> dict:
    """Cached (CACHE_TTL_S) probe of provider + model on the local environment env_id."""
    now = time.time() if now is None else now
    key = f"{env_id}|{provider_id}|{model}"
    if use_cache:
        hit = _cache_load().get(key)
        if isinstance(hit, dict) and isinstance(hit.get("result"), dict) and 0 <= now - float(hit.get("at", 0)) < CACHE_TTL_S:
            return {**hit["result"], "cached": True, "age_s": int(now - float(hit["at"]))}
    res = probe_uncached(provider_id, model, userdata=userdata, fetch=fetch, runs=runs, now=now)
    if use_cache:
        _cache_store(key, res, now)
    return {**res, "cached": False}


def remote_unverified(provider_id: str, model: str, machine: str) -> dict:
    return {"provider": provider_id, "model": model, "verdict": "unverified", "probe": "none", "endpoint": None,
            "reason": f"{provider_id} runs on {machine}; this machine cannot probe it",
            "owner_step": _owner_step("remote_env", provider_id, model, {}), "cached": False}


def local_candidates(driver_of: str, userdata: str | None = None) -> list[str]:
    """Enabled provider instances on this machine with the same driver as driver_of (a provider id)."""
    settings = _read_json(os.path.join(userdata or userdata_dir(), "settings.json"))
    insts = settings.get("providerInstances") if isinstance(settings, dict) else None
    if not isinstance(insts, dict):
        return []
    want = (insts.get(driver_of) or {}).get("driver") if isinstance(insts.get(driver_of), dict) else None
    return [k for k, v in insts.items() if isinstance(v, dict) and v.get("enabled") is True
            and want is not None and v.get("driver") == want]
