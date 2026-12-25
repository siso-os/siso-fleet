#!/usr/bin/env python3
"""Time bin/siso-room and siso-room-fast on this machine, turn about, and compare their answers.

  python3 bench.py [--runs 10] [--python siso-room] [--out bench-receipt.json]

Each pair runs back to back, so both see the same load. One run of each before that is not timed. With 10 runs, p95 is the slowest one (nearest rank).
rss_mib is the largest single process of a command, its children included (ru_maxrss)."""
import argparse
import datetime
import json
import math
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
FAST = HERE / "target/release/siso-room-fast"
# Readings of a moving machine. Everything else has to be equal in every pair.
MOVING = {"ram_mib", "disk_mib", "disk_above_floor_mib", "workers", "processes", "family_processes", "family_rss_mib",
          "p90_family_mib", "p90_harness_mib", "load1", "load5", "reserve_mib", "slots"}


def once(argv):
    begin = time.perf_counter()
    p = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    raw = p.stdout.read()
    _, status, usage = os.wait4(p.pid, 0)
    ms = (time.perf_counter() - begin) * 1000
    p.returncode = os.waitstatus_to_exitcode(status)
    p.stdout.close()
    return dict(ms=ms, rss=usage.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10), code=p.returncode, raw=raw)


def rank(values, share):
    return sorted(values)[math.ceil(share * len(values)) - 1]


def summary(runs):
    ms = [r["ms"] for r in runs]
    return dict(p50_ms=round(rank(ms, .5), 2), p95_ms=round(rank(ms, .95), 2), min_ms=round(min(ms), 2),
                rss_mib=round(max(r["rss"] for r in runs), 1), ms=[round(v, 2) for v in ms])


def compare(old, new):
    """Same keys in the same order with the same types; and which values differed."""
    a, b = json.loads(old["raw"]), json.loads(new["raw"])
    shape = [(k, type(v).__name__) for k, v in a.items()] == [(k, type(v).__name__) for k, v in b.items()]
    return shape and old["code"] == new["code"], [k for k in a if a[k] != b.get(k)]


cli = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
cli.add_argument("--runs", type=int, default=10)
cli.add_argument("--python", default=str(HERE.parent.parent / "bin/siso-room.py"))
cli.add_argument("--out", type=Path)
opt = cli.parse_args()
python = shutil.which(opt.python) or cli.error("no such program: " + opt.python)
text = Path(python).read_text()
receipt = dict(schema="siso-room-fast.bench/1", at=datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
               machine=f"{platform.system()} {platform.release()} {platform.machine()}, {os.cpu_count()} processors",
               runs=opt.runs, load_before=[round(v, 2) for v in os.getloadavg()],
               python_has_mini_reserve="MINI_AGENT_RESERVE_CAP_MIB" in text, binary_bytes=FAST.stat().st_size, commands={})
receipt["empty_process"] = summary([once(["/usr/bin/true"]) for _ in range(opt.runs)])
for mode in ("agents", "status"):
    for argv in ([python, mode, "--json"], [str(FAST), mode, "--json"]):
        once(argv)  # untimed: macOS scans a new program the first time it runs
    pairs = [(once([python, mode, "--json"]), once([str(FAST), mode, "--json"])) for _ in range(opt.runs)]
    old, new = summary([p[0] for p in pairs]), summary([p[1] for p in pairs])
    checks = [compare(*p) for p in pairs]
    differ = {k: sum(k in c[1] for c in checks) for c in checks for k in c[1]}
    receipt["commands"][mode] = dict(
        python=old, rust=new, speedup_p50=round(old["p50_ms"] / new["p50_ms"], 1),
        speedup_p95=round(old["p95_ms"] / new["p95_ms"], 1), same_keys_types_and_exit=sum(c[0] for c in checks),
        pairs_where_a_moving_reading_differed={k: n for k, n in differ.items() if k in MOVING},
        pairs_where_anything_else_differed={k: n for k, n in differ.items() if k not in MOVING})
receipt["load_after"] = [round(v, 2) for v in os.getloadavg()]
if opt.out:
    opt.out.write_text(json.dumps(receipt, indent=2) + "\n")
print(json.dumps(receipt, indent=2))
