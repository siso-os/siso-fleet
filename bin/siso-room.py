#!/usr/bin/env python3
"""Coordinate foreground SISO jobs across local agents. No daemon, queue or T3 writes."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import runpy
import socket
import stat
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

MIB = 1 << 20
GIB = 1 << 30
MINI_SYSTEM_RESERVE_GIB = 4  # APFS headroom for macOS, VM and swap growth
# Fleet floor tiers (same table as mini-disk-floor; pinned by test_resource_os_v3.py). Free GiB
# relative to a host hold line H. Mini H=30: >=40 healthy, 35-40 watch, 30-35 constrained, 20-30 hold, <20
# emergency; new disk-spending work resumes above H+5. Here the tier is ADVISORY: admission keeps
# the measured budgets and the 4 GiB Mini reserve from #234; mini-disk-floor acts on the tier.
HOLD_GIB = {"mini": 30, "laptop": 20}
TIER_MARGINS_GIB = (("healthy", 10), ("watch", 5), ("constrained", 0), ("hold", -10))
RESUME_MARGIN_GIB = 5
# Stable machine-readable codes for human reasons, so callers never parse prose.
REASON_CODES = {
    "disk floor": "disk-floor", "SISO Disk deferred": "disk-deferred", "high load": "cpu-load",
    "sustained load": "cpu-load-sustained", "heavy work requires the Mini": "heavy-needs-mini",
    "already running": "duplicate-job", "insufficient RAM budget": "ram-budget",
    "insufficient disk budget": "disk-budget", "provider CPU budget": "cpu-limit", "provider RAM budget": "ram-budget",
    "provider disk budget": "disk-budget", "low disk": "disk-floor", "desktop CPU stalls": "cpu-psi",
    "memory stalls": "memory-psi",
}
AGENT_DISK_MIB = 256
# Post-CI Mac mini (our CI -> GitHub, a client's CI -> GCP box): agents are mostly network-bound
# thinking harnesses (~75-200 MiB) while siso-disk already holds a 10% kernel RAM reserve below ram_mib.
MINI_AGENT_RESERVE_FLOOR_MIB = 192
MINI_AGENT_RESERVE_CAP_MIB = 384
START_WINDOW = 15
START_JOURNAL = "agent-starts-v2"
BURST_TRANSIENT_PROCS = {
    "postgres", "postmaster", "pg_ctl", "initdb", "chromium", "chrome", "chrome-headless-shell",
    "google chrome for testing", "chrome for testing", "ffmpeg", "tsc", "tsgo", "tsgolint",
    "oxlint", "biome", "live-types", "tsx", "esbuild", "cargo", "rustc", "vitest", "jest",
    "pytest", "gcc", "clang", "clang++", "cc1", "ld", "lld", "swiftc", "gitleaks", "restic",
    "zstd", "tar", "git", "rg", "ugrep",
}
AGENT_NON_BLOCKING_REASONS = {"high load", "desktop CPU stalls"}
BIN = Path(__file__).resolve().parent
STATE = Path.home() / ".local/state/siso/room-v1"
DISK = Path.home() / ".local/bin/siso-disk"


def count(n):
    if type(n) is not int or n < 0:
        raise ValueError("invalid capacity counter")
    return n


class Diagnostic(ValueError):
    """A probe failed in a known way. `reason` is a stable code; never a command line or path."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def diagnose(exc):
    """Map a probe failure to one structured reason instead of an opaque unknown."""
    if isinstance(exc, Diagnostic):
        return exc.reason
    if isinstance(exc, subprocess.TimeoutExpired):
        return "probe-timeout"
    if isinstance(exc, FileNotFoundError):
        return "probe-missing"
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        return "disk-probe-unavailable"
    if isinstance(exc, KeyError):
        return "telemetry-incomplete"
    if isinstance(exc, ValueError) and str(exc) in ("unexpected reservation data", "invalid live reservation",
                                                    "invalid launch history"):
        return "claims-unreadable"
    if isinstance(exc, ValueError) and str(exc) in ("unsafe state file", "unsafe state directory"):
        return "state-unsafe"
    return "probe-error"


def probe_env():
    # launchd and non-login shells drop /usr/sbin, where macOS keeps sysctl, vm_stat and memory_pressure.
    env = dict(os.environ)
    parts = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    for extra in ("/usr/bin", "/bin", "/usr/sbin", "/sbin"):
        if extra not in parts:
            parts.append(extra)
    env["PATH"] = os.pathsep.join(parts)
    return env


def floor_tier(margin_bytes):
    """Tier for free bytes above a host hold line (negative below it)."""
    for name, gib in TIER_MARGINS_GIB:
        if margin_bytes >= gib * GIB:
            return name
    return "emergency"


def host_tier(host, space_mib):
    # space is measured above the admission floor: the 4 GiB reserve on the Mini, the Disk OS floor on Linux.
    if host != "laptop":
        return floor_tier(space_mib * MIB + (MINI_SYSTEM_RESERVE_GIB - HOLD_GIB["mini"]) * GIB)
    return floor_tier(space_mib * MIB)


def workers():
    """The Macs that are not the Mini: `workers` in factory/overlay/bin-siso-room.json. A Mac whose own name starts with one
    of these is that host. rust/siso-room-fast/src/host.rs reads the same file, because bin/siso-room runs it directly."""
    return fleet_overlay.load("siso-room").get("workers", ["worker"])


def host_name(environ=None, platform=None):
    """Which SISO host this is: SISO_HOST when set, else the machine's own name. A Mac that workers() names is that worker,
    the Mac mini "mini", the Omarchy laptop (Linux) "laptop". 17 Dec 2026 (trim call 4a): every darwin machine read as
    "mini", so the worker reported itself as the Mini and route checks rejected its readings. An unrecognised Mac stays
    "mini", the old answer; HOLD_GIB keeps its "mini" and "laptop" lines and host_tier treats every non-laptop like the Mini."""
    environ = os.environ if environ is None else environ
    forced = (environ.get("SISO_HOST") or "").strip().lower()
    if forced:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", forced):
            raise ValueError("SISO_HOST must be a short lowercase name such as worker, mini or laptop")
        return forced
    if (platform or sys.platform) != "darwin":
        return "laptop"
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                              timeout=5).stdout or ""
    except (OSError, subprocess.SubprocessError):
        name = ""
    name = (name.strip() or socket.gethostname()).lower()
    return next((worker for worker in workers() if name.startswith(worker)), "mini")


def codes(reasons):
    return list(dict.fromkeys(REASON_CODES.get(r, r) for r in reasons))


def disk_args(mode):
    profile = {"linux": "linux-workstation", "darwin": "mac-server"}[sys.platform]
    args = [str(DISK), mode, "--path", str(Path.home()), "--profile", profile]
    if sys.platform == "darwin":
        args.extend(("--floor", str(MINI_SYSTEM_RESERVE_GIB)))
    else:
        args.extend(("--floor", str(HOLD_GIB["laptop"])))
    return args


def capacity(active):
    # SISO Disk is authoritative. Its run subcommand rechecks and claims atomically before exec.
    # The room reads disk, RAM and claims only (processors come from the load average), so skip SISO Disk's one-second
    # processor sample. An older siso-disk without --no-cpu refuses the flag; ask it again the old way.
    argv = [*disk_args("capacity"), "--json"]
    p = subprocess.run([*argv, "--no-cpu"], capture_output=True, timeout=5, env=probe_env())
    if p.returncode == 2 and b"--no-cpu" in p.stderr:
        p = subprocess.run(argv, capture_output=True, timeout=5, env=probe_env())
    data = json.loads(p.stdout)["data"]
    if (p.returncode, data["decision"]) not in ((0, "ready"), (3, "defer")):
        found = set(data.get("reasons") or ())
        for code, reason in (("claims-unavailable", "claims-unreadable"), ("ram-unknown", "ram-probe-unavailable"),
                             ("disk-unknown", "disk-probe-unavailable")):
            if code in found:
                raise Diagnostic(reason)
        raise Diagnostic("disk-verdict-unrecognised")
    # A pre-claims version must never silently fall back to an unguarded launch.
    count(data["active_jobs"])
    free = count(data["free_bytes"])
    floor = count(data["floor_bytes"])
    # Our slots can exist briefly before exec reaches SISO Disk. Don't add overlapping claims twice.
    reserved = max(count(data["claimed_ram_bytes"]), sum(r["ram"] for r in active) * MIB)
    used = max(count(data["claimed_disk_bytes"]), sum(r["disk"] for r in active) * MIB)
    reasons = []
    if sys.platform == "darwin":
        host = host_name()
        budget = count(data["ram_avail_bytes"]) - count(data["ram_reserve_bytes"])
        load, cores = os.getloadavg()[0], os.cpu_count()
        if not cores or not math.isfinite(load) or load < 0:
            raise ValueError("missing CPU sample")
        if load >= cores:
            reasons.append("high load")
    else:
        host = host_name()
        floor = max(floor, 20 * 1024 * MIB)
        # Reuse the Omarchy cgroup and pressure policy without scanning processes or reading messages.
        room = runpy.run_path(str(BIN / "agent-room"))
        sample = room["capacity"]()
        if any(not math.isfinite(sample[k]) or sample[k] < 0
               for k in ("desktop_cpu_pct", "memory_stall_pct", "load1")):
            raise ValueError("missing pressure reading")
        reasons.extend(room["reasons"](sample, 1))
        budget = count(sample["budget_mib"]) * MIB
    space = free - used - floor
    if space < 0:
        reasons.append("disk floor")
    elif data["decision"] == "defer":
        reasons.extend(data.get("reasons") or ["SISO Disk deferred"])
    memory = min(budget - reserved, count(data["ram_budget_bytes"]))
    return host, max(0, memory // MIB), max(0, space // MIB), reasons


def private_file(path, create=True):
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags | (os.O_CREAT if create else 0), 0o600)
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        os.close(fd)
        raise ValueError("unsafe state file")
    return os.fdopen(fd, "r+b")


def active_job(slot):
    if os.fstat(slot.fileno()).st_size > 512:
        raise ValueError("unexpected reservation data")
    record = json.loads(slot.read(512))
    if (not re.fullmatch("[0-9a-f]{64}", record["digest"])
            or not count(record["ram"]) or not count(record["disk"])):
        raise ValueError("invalid live reservation")
    return record


@contextlib.contextmanager
def admission(root, probe, job=None, ram=0, disk=0, heavy=False, reserve=False, launching=False):
    """Hold a slot until its foreground process exits. Never infer liveness from a PID or timeout."""
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("unsafe state directory")
    if reserve and (not job or min(ram, disk) < 1):
        raise ValueError("missing estimate")
    digest = hashlib.sha256(job.encode()).hexdigest() if job else None
    with contextlib.ExitStack() as lease:
        held = None
        with private_file(root / "admission") as mutex, contextlib.ExitStack() as scan:
            fcntl.flock(mutex, fcntl.LOCK_EX)
            active, free = [], None
            slots = sorted(int(p.name) for p in root.iterdir() if re.fullmatch("0|[1-9][0-9]*", p.name))
            for index in slots:
                slot = scan.enter_context(private_file(root / str(index)))
                try:
                    fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    active.append(active_job(slot))
                else:
                    free = free or slot
            host, available, space, reasons = probe(active)
            if not launching:
                stamp = int(time.time())
                with private_file(root / START_JOURNAL) as journal:
                    starts = pending_starts(journal, stamp) + legacy_starts(root, stamp)
                available = max(0, available - sum(peak for _, peak in starts))
                space = max(0, space - len(starts) * AGENT_DISK_MIB)
            reasons = list(reasons)
            if heavy and host == "laptop":
                reasons.append(" or ".join(["heavy work requires the Mini", *workers()]))
            if any(r["digest"] == digest for r in active):
                reasons.append("already running")
            if available < max(1, ram):
                reasons.append("insufficient RAM budget")
            if space < disk and "disk floor" not in reasons:
                reasons.append("insufficient disk budget")
            if reserve and not reasons:
                if free is None:
                    free = scan.enter_context(private_file(root / str(max(slots, default=-1) + 1)))
                    fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)
                slot = free
                if os.fstat(slot.fileno()).st_size:
                    active_job(slot)  # leave foreign or damaged state intact
                slot.seek(0)
                slot.truncate()
                slot.write(json.dumps(dict(digest=digest, ram=ram, disk=disk)).encode())
                slot.flush()
                # A duplicate descriptor preserves the kernel lock when scan closes its copy.
                held = fcntl.fcntl(slot.fileno(), fcntl.F_DUPFD_CLOEXEC, 3)
                lease.callback(os.close, held)
            verdict = "wait" if reasons else ("reserved" if reserve else "available")
            result = dict(host=host, running=len(active), ram_mib=available, disk_mib=space,
                          floor_tier=host_tier(host, space), reasons=reasons, codes=codes(reasons), verdict=verdict)
            if launching:
                yield result, held
                return
        yield result, held


# Read executable names only. No command lines, prompts, account data or process IDs leave the probe.
def worker_pressure(text):
    procs = {}
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) != 4:
            raise ValueError("invalid process sample")
        pid, parent, rss = (count(int(v)) for v in parts[:3])
        procs[pid] = (parent, rss, os.path.basename(parts[3]).lower())
    if not procs:
        raise ValueError("empty process sample")
    providers = {"claude", "codex", "gemini", "antigravity", "agy", "opencode", "claude-code"}
    families = {}
    harness_families = {}
    for pid, (_, rss, proc_name) in procs.items():
        worker, seen = None, set()
        cur = pid
        while cur in procs and cur not in seen:
            seen.add(cur)
            prev, _, name = procs[cur]
            if name in providers:
                worker = cur
            cur = prev
        if worker is not None:
            totals = families.setdefault(worker, [0, 0])
            totals[0] += 1
            totals[1] += rss
            # Separate persistent harness RSS from transient test/build/DB burst children so
            # one worker running a 2 GiB test suite doesn't inflate reserve estimates for new agents.
            h_rss = harness_families.setdefault(worker, 0)
            if pid == worker or proc_name not in BURST_TRANSIENT_PROCS:
                harness_families[worker] = h_rss + rss
    sizes = sorted(math.ceil(rss / 1024) for _, rss in families.values())
    h_sizes = sorted(math.ceil(rss / 1024) for rss in harness_families.values())
    return dict(workers=len(families), processes=len(procs),
                family_processes=sum(v[0] for v in families.values()),
                family_rss_mib=sum(sizes),
                p90_family_mib=sizes[math.ceil(.9*len(sizes))-1] if sizes else 0,
                p90_harness_mib=h_sizes[math.ceil(.9*len(h_sizes))-1] if h_sizes else 0)


def provider_sample():
    raw = subprocess.run(["/bin/ps", "-A", "-o", "pid=,ppid=,rss=,comm="], check=True,
                         capture_output=True, text=True, timeout=3, env=probe_env())
    observed = worker_pressure(raw.stdout)
    load, five, _ = os.getloadavg()
    cores = count(os.cpu_count())
    if not cores or any(not math.isfinite(n) or n < 0 for n in (load, five)):
        raise ValueError("missing CPU sample")
    return dict(observed, load1=round(load, 2), load5=round(five, 2), cores=cores)


def pending_starts(journal, stamp):
    if os.fstat(journal.fileno()).st_size > 64 * 1024:
        raise ValueError("invalid launch history")
    old = json.loads(journal.read() or b"[]")
    if not isinstance(old, list):
        raise ValueError("invalid launch history")
    starts = []
    for row in old:
        # Version 1 kept only timestamps. Charge 1 GiB for any such start still in flight.
        when, peak = (row, 1024) if type(row) is int else row
        if count(when) > stamp or not count(peak):
            raise ValueError("invalid launch history")
        if stamp - when < START_WINDOW:
            starts.append((when, peak))
    return starts


def legacy_starts(root, stamp):
    try:
        with private_file(root / "agent-starts", create=False) as journal:
            fcntl.flock(journal, fcntl.LOCK_SH)
            return pending_starts(journal, stamp)
    except FileNotFoundError:
        return []


def agent_decision(room, sample, starts):
    """Agents wait on the network about 95% of the time; builds and tests are what fill the processors, and those have
    their own gate (`siso-room burst`). So the Mini refuses a new agent for real memory or disk pressure, never because
    it is busy. The laptop and the worker also refuse at twice their processors for five minutes: the owner works on one
    and other work runs on the other."""
    cores = count(sample["cores"])
    p90_base = count(sample.get("p90_harness_mib", sample["p90_family_mib"]))
    if room["host"] == "mini":
        estimate = max(MINI_AGENT_RESERVE_FLOOR_MIB, min(MINI_AGENT_RESERVE_CAP_MIB, math.ceil(1.15 * p90_base)))
    else:
        estimate = max(256, min(1536, math.ceil(1.25 * p90_base)))
    recent = len(starts)
    # Transient 1-minute CPU bursts from tests/builds must NOT block new thinking agents.
    reasons = [r for r in room["reasons"] if r not in AGENT_NON_BLOCKING_REASONS]
    if room["host"] != "mini" and sample["load5"] >= cores * 2:
        reasons.append("sustained load")
    by_memory = (room["ram_mib"] - sum(peak for _, peak in starts)) // estimate
    by_storage = room["disk_mib"] // AGENT_DISK_MIB - recent
    by_cpu = max(2, cores * 2) - recent  # only spreads out starts within START_WINDOW seconds
    for count_fit, resource in ((by_cpu, "CPU"), (by_memory, "RAM"), (by_storage, "disk")):
        if count_fit <= 0:
            reasons.append(f"provider {resource} budget")
    slots = min(by_memory, by_storage, by_cpu)
    return dict(schema="siso.agent-capacity/1", host=room["host"], registered_jobs=room["running"],
                ram_mib=room["ram_mib"], disk_above_floor_mib=room["disk_mib"], **sample,
                reserve_mib=estimate, recent_starts=recent, slots=0 if reasons else slots,
                floor_tier=room.get("floor_tier"), verdict="wait" if reasons else "available",
                reasons=list(dict.fromkeys(reasons)), codes=codes(reasons))


def agent_capacity(root, admit=False, now=None, probe=None, sample=None):
    probe, sample = probe or capacity, sample or provider_sample
    # The same host mutex protects the startup journal and foreground peak claims.
    with admission(root, probe, launching=True) as (room, _), private_file(root / START_JOURNAL) as journal:
        stamp = int(time.time()) if now is None else now
        starts = pending_starts(journal, stamp)
        result = agent_decision(room, sample(), starts + legacy_starts(root, stamp))
        if admit and result["slots"] > 0:
            journal.seek(0)
            journal.write(json.dumps([*starts, (stamp, result["reserve_mib"])]).encode())
            journal.truncate()
            journal.flush()
            os.fsync(journal.fileno())
            result["verdict"] = "reserved"
            result["slots"] -= 1
        return result


def agent_summary(d):
    why = ", ".join(d["reasons"]) if d["reasons"] else f'{d["slots"]} more starts'
    return (f'{d["host"]} {d["verdict"]} · {d["workers"]} provider workers, '
            f'{d["family_processes"]} family processes, {d["registered_jobs"]} registered jobs · '
            f'load {d["load1"]}/{d["cores"]} · {d["ram_mib"]} MiB RAM, '
            f'{d["disk_above_floor_mib"]} MiB above disk floor · {why}')



def acquire_burst_slot(root, max_slots, timeout_s):
    """Acquire one kernel-backed flock compute-burst slot, waiting up to timeout_s.
    Lock is automatically released by the kernel on exit or SIGKILL."""
    burst_dir = root / "burst-slots"
    burst_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        for i in range(max_slots):
            slot_path = burst_dir / f"slot-{i}.lock"
            fh = private_file(slot_path, create=True)
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return i, fh
            except BlockingIOError:
                fh.close()
        if time.monotonic() >= deadline:
            return None, None
        time.sleep(0.05)


def main():
    cli = argparse.ArgumentParser(prog="siso-room", description=__doc__)
    cli.add_argument("mode", choices=("status", "check", "run", "agents", "burst"))
    cli.add_argument("--json", action="store_true", help="status, check, or agents only")
    cli.add_argument("--admit", action="store_true", help="reserve one provider start for 15 seconds")
    cli.add_argument("--job", help="stable public job name and input revision")
    cli.add_argument("--ram-mib", type=int)
    cli.add_argument("--disk-mib", type=int, default=0)
    cli.add_argument("--heavy", action="store_true", help="Mini only")
    cli.add_argument("--slots", type=int, default=0, help="burst mode: max concurrent compute slots")
    cli.add_argument("--timeout", type=float, default=300.0, help="burst mode: seconds to wait for a slot")
    args, sep, command = sys.argv[1:], False, []
    if "--" in args:
        pos = args.index("--")
        args, sep, command = args[:pos], True, args[pos + 1:]
    opt = cli.parse_args(args)
    if opt.admit and opt.mode != "agents":
        cli.error("--admit is for agents only")
    if opt.mode == "burst":
        if not sep or not command or opt.json:
            cli.error("burst takes -- COMMAND and does not support --json")
        cores = os.cpu_count() or 4
        fallback_slots = max(2, min(6, cores // 2)) if host_name() == "mini" else max(1, min(4, cores // 4))
        default_slots = int(os.environ.get("SISO_BURST_SLOTS") or fallback_slots)
        max_slots = opt.slots if opt.slots > 0 else default_slots
        slot_id, fh = acquire_burst_slot(STATE, max_slots, opt.timeout)
        if fh is None:
            print(f"siso-room burst: all {max_slots} compute slots busy after {opt.timeout:.0f}s", file=sys.stderr)
            return 75
        try:
            # The child already holds a slot: a nested quiet-pass must not take a second one. Without this marker it
            # did, and with every slot busy it blocked on the slot its own ancestor held (18 Dec: a 17 min hang).
            proc = subprocess.run(command, env=dict(os.environ, SISO_IN_BURST_SLOT="1", SISO_BURST_SLOT=str(slot_id)))
            return proc.returncode
        finally:
            fh.close()
    if opt.mode == "agents":
        if sep or opt.heavy or opt.job is not None or opt.ram_mib is not None or opt.disk_mib:
            cli.error("agents uses measured capacity, with no shell command")
        try:
            data = agent_capacity(STATE, opt.admit)
            print(json.dumps(data) if opt.json else agent_summary(data))
            return 75 if opt.admit and data["verdict"] == "wait" else 0
        except (OSError, ValueError, TypeError, KeyError, OverflowError, StopIteration, subprocess.SubprocessError) as exc:
            why = diagnose(exc)
            print(json.dumps({"verdict": "unknown", "reason": why, "codes": [why]}) if opt.json
                  else f"Unknown agent capacity ({why}). Defer new starts.")
            return 2
    run = opt.mode == "run"
    if run != sep or (run and (not command or opt.json)):
        cli.error("only run takes -- COMMAND and run does not support --json")
    if opt.mode == "status":
        if opt.job or opt.ram_mib is not None or opt.disk_mib or opt.heavy:
            cli.error("use check for job estimates")
    elif (not opt.ram_mib or opt.ram_mib < 1 or opt.disk_mib < 1
          or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", opt.job or "")):
        cli.error("provide --job NAME, positive --ram-mib and --disk-mib")
    try:
        with admission(STATE, capacity, opt.job, opt.ram_mib or 0, opt.disk_mib, opt.heavy, run) as (r, fd):
            if opt.json:
                print(json.dumps(r))
            else:
                print(f"{r['host']} · {r['verdict']} · {r['running']} jobs already running · "
                      f"{r['ram_mib']} MiB RAM and {r['disk_mib']} MiB disk before request",
                      *r["reasons"], sep=" · ", flush=True, file=sys.stderr if run else sys.stdout)
            if opt.mode == "status":
                return 0
            if r["reasons"]:
                return 75
            if run:
                # Preserve our identity slot across both execs. SISO Disk holds the resource claim.
                os.set_inheritable(fd, True)
                argv = [*disk_args("run"), "--ram-gib", str(opt.ram_mib / 1024),
                        "--disk-gib", str(opt.disk_mib / 1024), "--", *command]
                os.execv(argv[0], argv)
            return 0
    except (OSError, ValueError, TypeError, OverflowError, KeyError, StopIteration, subprocess.SubprocessError) as exc:
        why = diagnose(exc)
        if opt.json:
            print(json.dumps({"verdict": "unknown", "reason": why, "codes": [why]}))
        else:
            print(f"Unknown capacity ({why}). Check local tools.", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
