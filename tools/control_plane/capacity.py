"""Machine capacity gate (extracted from the retired bets.py, 15 Dec 2026): may this machine take a heavy run now?

assess_capacity() reads disk, memory, load, IO pressure and active leases and returns a decision (ALLOW / DEFER) with
the state behind it. Used by siso-leverage-ingest. _find_tool resolves a sibling SISO tool."""
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess

DISK_RESERVE_GIB = 30.0
GUEST_IO_AVG300_LIMIT = 20.0
HOST_IO_AVG300_LIMIT = 20.0


def _bin_dir():
    return Path(__file__).resolve().parents[2] / "bin"


def _find_tool(name, override=None):
    if override:
        return str(override)
    local = _bin_dir() / name
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    found = shutil.which(name)
    return found


_PSI_AVG = re.compile(r"\b(avg10|avg60|avg300)=([0-9]+(?:\.[0-9]+)?)")


def parse_psi_io(text):
    """Parse Linux /proc/pressure/io content into {'some': {...}, 'full': {...}}."""
    out = {}
    for line in str(text or "").splitlines():
        parts = line.strip().split()
        if not parts or parts[0] not in ("some", "full"):
            continue
        vals = {k: float(v) for k, v in _PSI_AVG.findall(line)}
        if vals:
            out[parts[0]] = vals
    return out


def _read_guest_psi(path):
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"unreadable guest PSI {path}: {type(e).__name__}"
    parsed = parse_psi_io(text)
    some = parsed.get("some") or {}
    if "avg300" not in some:
        return None, f"malformed guest PSI {path}: missing some avg300"
    return some["avg300"], None


def assess_capacity(
    room_snapshot=None,
    disk_free_gib=None,
    disk_path="/",
    disk_reserve_gib=DISK_RESERVE_GIB,
    host_cpu_pct=None,
    host_io_avg300=None,
    guest_io_avg300=None,
    guest_cpu_pct=None,
    guest_psi_path=None,
    runner_occupied=None,
    active_runners=None,
    room_cmd=None,
    probe_room=True,
    timeout_s=5.0,
):
    """Fail-closed machine & guest capacity gate.

    Strictly distinguishes:
      - host vs guest I/O pressure (low host CPU + high guest I/O avg300 -> blocked/DEFER, never idle)
      - unknown vs idle (missing/failed capacity probe -> unknown/DEFER, never idle)
      - blocked vs finished (deferred work returns state='blocked' + explicit resume_condition)
    """
    blockers = []
    probe_errors = []
    conditions = []

    # 1. Room status probe (siso-room status --json)
    room = None
    if room_snapshot is False:
        probe_errors.append("room_probe_unreadable")
    elif isinstance(room_snapshot, dict):
        room = dict(room_snapshot)
    elif room_snapshot is None and probe_room:
        cmd = _find_tool("siso-room", room_cmd)
        if not cmd:
            probe_errors.append("siso_room_missing")
        else:
            try:
                r = subprocess.run(
                    [cmd, "status", "--json"],
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                )
                parsed = json.loads(r.stdout) if r.stdout.strip() else None
                if isinstance(parsed, dict) and parsed.get("verdict"):
                    room = parsed
                else:
                    probe_errors.append(f"siso_room_invalid_exit_{r.returncode}")
            except (OSError, ValueError, subprocess.TimeoutExpired) as e:
                probe_errors.append(f"siso_room_probe_failed:{type(e).__name__}")
    elif room_snapshot is None and not probe_room:
        probe_errors.append("room_probe_missing")
    else:
        probe_errors.append("room_probe_invalid_type")

    room_verdict = None
    room_reasons = []
    room_running = None
    room_limit = None
    room_ram_mib = None
    room_disk_mib = None
    room_host = None

    if room is not None:
        room_verdict = str(room.get("verdict") or "").strip().lower()
        room_reasons = [str(x) for x in (room.get("reasons") or []) if str(x).strip()]
        room_running = room.get("running")
        room_limit = room.get("limit")
        room_ram_mib = room.get("ram_mib")
        room_disk_mib = room.get("disk_mib")
        room_host = room.get("host")
        if not room_verdict or room_verdict == "unknown":
            probe_errors.append("siso_room_verdict_unknown")
        elif room_verdict not in ("available", "ready", "reserved", "ok"):
            blockers.append(
                "siso_room_wait" + (f": {', '.join(room_reasons)}" if room_reasons else "")
            )
            conditions.append({
                "metric": "siso_room.verdict",
                "op": "==",
                "target": "available",
                "current": room_verdict,
                "reasons": room_reasons,
            })
        elif room_reasons:
            blockers.append(f"siso_room_reasons: {', '.join(room_reasons)}")
            conditions.append({
                "metric": "siso_room.reasons",
                "op": "==",
                "target": [],
                "current": room_reasons,
            })
        if (
            isinstance(room_running, int)
            and isinstance(room_limit, int)
            and room_limit > 0
            and room_running >= room_limit
        ):
            blockers.append(f"room_slots_full:{room_running}/{room_limit}")
            conditions.append({
                "metric": "siso_room.running",
                "op": "<",
                "target": room_limit,
                "current": room_running,
            })

    # 2. Boot disk free GiB (reserve 30 GiB)
    if disk_free_gib is None and probe_room:
        try:
            usage = shutil.disk_usage(disk_path)
            disk_free_gib = round(usage.free / (2**30), 2)
        except OSError:
            probe_errors.append("disk_probe_unreadable")
    if disk_free_gib is None:
        probe_errors.append("disk_free_gib_unknown")
    else:
        try:
            disk_val = float(disk_free_gib)
            if not math.isfinite(disk_val) or disk_val < 0:
                probe_errors.append("disk_free_gib_invalid")
                disk_free_gib = None
            else:
                disk_free_gib = round(disk_val, 2)
                if disk_free_gib < float(disk_reserve_gib):
                    blockers.append(
                        f"boot_disk_below_reserve:{disk_free_gib}GiB<{disk_reserve_gib}GiB"
                    )
                    conditions.append({
                        "metric": "disk_free_gib",
                        "op": ">=",
                        "target": float(disk_reserve_gib),
                        "current": disk_free_gib,
                    })
        except (TypeError, ValueError):
            probe_errors.append("disk_free_gib_invalid")
            disk_free_gib = None

    # 3. Optional guest PSI (/proc/pressure/io) & host vs guest I/O separation
    psi_source = None
    eff_psi_path = guest_psi_path or os.environ.get("SISO_GUEST_PSI_IO")
    if guest_io_avg300 is None and eff_psi_path:
        psi_val, psi_err = _read_guest_psi(eff_psi_path)
        if psi_err:
            probe_errors.append(psi_err)
        else:
            guest_io_avg300 = psi_val
            psi_source = str(eff_psi_path)
    elif guest_io_avg300 is not None:
        psi_source = "injected"

    guest_io_saturated = False
    if guest_io_avg300 is not None:
        try:
            g_io = float(guest_io_avg300)
            if not math.isfinite(g_io) or g_io < 0:
                probe_errors.append("guest_io_avg300_invalid")
                guest_io_avg300 = None
            else:
                guest_io_avg300 = round(g_io, 2)
                if guest_io_avg300 >= GUEST_IO_AVG300_LIMIT:
                    guest_io_saturated = True
                    blockers.append(
                        f"guest_io_saturated:avg300={guest_io_avg300:.2f}%>={GUEST_IO_AVG300_LIMIT:.1f}%"
                    )
                    conditions.append({
                        "metric": "guest.io_avg300",
                        "op": "<",
                        "target": GUEST_IO_AVG300_LIMIT,
                        "current": guest_io_avg300,
                    })
        except (TypeError, ValueError):
            probe_errors.append("guest_io_avg300_invalid")
            guest_io_avg300 = None

    host_io_saturated = False
    if host_io_avg300 is not None:
        try:
            h_io = float(host_io_avg300)
            if not math.isfinite(h_io) or h_io < 0:
                probe_errors.append("host_io_avg300_invalid")
                host_io_avg300 = None
            else:
                host_io_avg300 = round(h_io, 2)
                if host_io_avg300 >= HOST_IO_AVG300_LIMIT:
                    host_io_saturated = True
                    blockers.append(
                        f"host_io_saturated:avg300={host_io_avg300:.2f}%>={HOST_IO_AVG300_LIMIT:.1f}%"
                    )
                    conditions.append({
                        "metric": "host.io_avg300",
                        "op": "<",
                        "target": HOST_IO_AVG300_LIMIT,
                        "current": host_io_avg300,
                    })
        except (TypeError, ValueError):
            probe_errors.append("host_io_avg300_invalid")
            host_io_avg300 = None

    # 4. Active runner occupancy
    runner_count = 0
    runner_names = []
    if isinstance(active_runners, (list, tuple)):
        runner_names = [str(x) for x in active_runners if str(x).strip()]
        runner_count = len(runner_names)
    elif isinstance(active_runners, int) and active_runners >= 0:
        runner_count = active_runners
    if room and isinstance(room.get("active_runners"), int) and room["active_runners"] > runner_count:
        runner_count = room["active_runners"]
    is_runner_occupied = bool(runner_occupied) or runner_count > 0 or bool(room and room.get("runner_occupied"))
    if is_runner_occupied:
        blockers.append(f"runner_occupied:{runner_count or 1}")
        conditions.append({
            "metric": "runners.occupied",
            "op": "==",
            "target": False,
            "current": True,
            "active_runners": runner_count or 1,
        })

    # 5. Final state classification (strictly fail-closed: unknown != idle, blocked != finished)
    if blockers:
        state = "blocked"
        decision = "DEFER"
    elif probe_errors:
        state = "unknown"
        decision = "DEFER"
        conditions.append({
            "metric": "capacity_probe",
            "op": "==",
            "target": "readable",
            "current": "unknown",
            "errors": probe_errors,
        })
    else:
        state = "idle"
        decision = "ALLOW"

    resume_condition = None
    if decision == "DEFER":
        parts = []
        for c in conditions:
            parts.append(f"{c['metric']} {c['op']} {c['target']} (now {c['current']})")
        resume_condition = {
            "all_of": conditions,
            "summary": " AND ".join(parts) if parts else "capacity probes readable and under pressure limits",
        }

    host_pressure = bool(
        host_io_saturated
        or any("load" in r.lower() or "cpu" in r.lower() for r in room_reasons)
    )
    guest_pressure = bool(guest_io_saturated)

    return {
        "state": state,
        "decision": decision,
        "allow": decision == "ALLOW",
        "blockers": blockers,
        "probe_errors": probe_errors,
        "resume_condition": resume_condition,
        "host": {
            "name": room_host or socket.gethostname(),
            "cpu_pct": round(float(host_cpu_pct), 2) if host_cpu_pct is not None else None,
            "io_avg300": host_io_avg300,
            "pressure": host_pressure,
            "room_verdict": room_verdict or "unknown",
            "room_reasons": room_reasons,
            "running": room_running,
            "limit": room_limit,
            "ram_mib": room_ram_mib,
            "disk_mib": room_disk_mib,
            "disk_free_gib": disk_free_gib,
            "disk_reserve_gib": float(disk_reserve_gib),
        },
        "guest": {
            "io_avg300": guest_io_avg300,
            "cpu_pct": round(float(guest_cpu_pct), 2) if guest_cpu_pct is not None else None,
            "pressure": guest_pressure,
            "psi_source": psi_source,
        },
        "runners": {
            "occupied": is_runner_occupied,
            "active_count": runner_count,
            "active_names": runner_names,
        },
    }
