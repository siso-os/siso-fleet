#!/usr/bin/env python3
"""Which machine has room for a heavy job (a test suite, a build, a browser), right now.

  room.py            one line per machine, then where to run heavy work: the Mini, never the laptop
  room.py --json     the same as JSON

Room means all three: free disk at or over the floor (the Mini's is siso-ci's 25 GiB floor, so a job this
says yes to is not refused by siso-ci), load under 75% of the cores, and 2 GiB of memory available.
The machines lane owns this (factory/lanes/machines.md). One ssh call to the Mini, 20 s at most.
"""
import json, os, re, shutil, subprocess, sys

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import fleet_overlay  # noqa: E402

MINI = os.environ.get("ROOM_MINI_HOST", fleet_overlay.load("room").get("host", "mac-mini"))
FLOOR_GIB = {"laptop": 20.0, "mini": 25.0}
LOAD_SHARE = 0.75
MEM_GIB = 2.0
AGENTS = r"(^|/)(claude|codex)( |$)"

# Runs on the Mini (macOS). Prints key=value lines; no secrets, no logs.
MAC_PROBE = r"""
df -k /System/Volumes/Data | awk 'NR==2{print "free_gib=" $4/1048576}'
echo "cores=$(sysctl -n hw.ncpu)"
sysctl -n vm.loadavg | awk '{print "load1=" $2}'
ps=$(sysctl -n hw.pagesize)
vm_stat | awk -v ps=$ps '/Pages (free|inactive|speculative|purgeable)/{gsub("\\.","",$NF); s+=$NF} END{print "mem_gib=" s*ps/1073741824}'
echo "agents=$(ps -Ao args= | grep -E -c '""" + AGENTS + r"""')"
echo "tests=$(ps -Ao args= | grep -E -c '(node|pnpm|vitest|playwright).*(test|spec)' )"
"""


def local():
    free = shutil.disk_usage(os.path.expanduser("~")).free / 2**30
    load1 = os.getloadavg()[0]
    mem = 0.0
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                mem = int(line.split()[1]) / 2**20
    args = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True).stdout.splitlines()
    return {
        "free_gib": free, "cores": os.cpu_count(), "load1": load1, "mem_gib": mem,
        "agents": sum(1 for a in args if re.search(AGENTS, a)),
        "tests": sum(1 for a in args if re.search(r"(node|pnpm|vitest|playwright).*(test|spec)", a)),
    }


def mini():
    env = dict(os.environ, GIT_PAGER="cat", PAGER="cat", LESS="-FRX")
    try:
        # Preserves stdin: MAC_PROBE is streamed into `bash -s`.
        out = subprocess.run(
            ["timeout", "20", "ssh", "-T", "-o", "ConnectTimeout=8", "-o", "BatchMode=yes", MINI,
             "export GIT_PAGER=cat PAGER=cat LESS=-FRX; bash -s"],
            input=MAC_PROBE, capture_output=True, text=True, timeout=25, env=env).stdout
    except subprocess.TimeoutExpired:
        return None
    vals = dict(l.split("=", 1) for l in out.split() if "=" in l)
    if "free_gib" not in vals:
        return None
    return {k: float(v) if k not in ("cores", "agents", "tests") else int(float(v)) for k, v in vals.items()}


def verdict(name, m):
    if m is None:
        return False, "unreachable"
    why = []
    if m["free_gib"] < FLOOR_GIB[name]:
        why.append(f"disk under {FLOOR_GIB[name]:.0f} GiB")
    if m["load1"] >= LOAD_SHARE * m["cores"]:
        why.append(f"load over {LOAD_SHARE * m['cores']:.0f}")
    if m["mem_gib"] < MEM_GIB:
        why.append(f"memory under {MEM_GIB:.0f} GiB")
    return not why, "; ".join(why)


def main():
    rows = {"laptop": local(), "mini": mini()}
    result = {}
    for name, m in rows.items():
        ok, why = verdict(name, m)
        result[name] = dict(m or {}, room=ok, why=why)
    # Heavy work runs on the Mini, never the laptop. bin/mini-test queues for the VM and waits for room.
    # If the Mini is unreachable, heavy work waits.
    best = "mini" if rows["mini"] is not None else "none"
    if "--json" in sys.argv:
        print(json.dumps(dict(result, heavy_work_goes_to=best), indent=1))
        return
    for name, r in result.items():
        if "free_gib" not in r:
            print(f"{name:6}  unreachable                                                   room: no")
            continue
        print(f"{name:6}  disk {r['free_gib']:5.1f} GiB free  load {r['load1']:5.1f}/{r['cores']}  "
              f"mem {r['mem_gib']:4.1f} GiB  agents {r['agents']:2}  tests {r['tests']:2}  "
              f"room: {'yes' if r['room'] else 'no (' + r['why'] + ')'}")
    print(f"heavy work goes to: {best}" + (" (bin/mini-test: it queues and waits for room; never the laptop)"
                                            if best == "mini" else " (the Mini is unreachable: wait; never the laptop)"))


if __name__ == "__main__":
    main()
