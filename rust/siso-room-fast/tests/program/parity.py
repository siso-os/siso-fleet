"""Print random inputs with the answers that bin/siso-room gives, one JSON object per line, for parity.rs."""
import contextlib
import json
import os
from pathlib import Path
import random
import runpy
import subprocess
import sys
import tempfile
from unittest.mock import patch

room = runpy.run_path(sys.argv[1])
seed = random.Random(20261225)
MIB, GIB = 1 << 20, 1 << 30
# Until pull request #809 lands, bin/siso-room has neither the Mini's own reserve nor the longer list of children.
CURRENT = "MINI_AGENT_RESERVE_CAP_MIB" in room


def emit(kind, given, answer):
    print(json.dumps(dict(kind=kind, given=given, answer=answer)))


def outcome(call):
    try:
        return call()
    except Exception as exc:  # the same net that main() casts, as one code
        return room["diagnose"](exc)


NAMES = ["claude", "/opt/bin/Claude", "codex", "agy", "opencode", "claude-code", "node", "-zsh", "/bin/sh",
         "postgres: walwriter ", "(git)", "<defunct>", "2.1.90", "claude helper", *sorted(room["BURST_TRANSIENT_PROCS"])]


def processes():
    rows = []
    for pid in seed.sample(range(1, 400), seed.randint(1, 60)):
        parent = seed.choice([0, 1, pid, *[r[0] for r in rows]] if seed.random() < .9 else range(400))
        rows.append((pid, parent, seed.choice([0, 1, 1023, 1024, 1025, seed.randrange(3_000_000)]), seed.choice(NAMES)))
    seed.shuffle(rows)
    return "\n".join("%5d %5d %6d %s" % r for r in rows)


for _ in range(1500):
    text = processes()
    emit("workers", text, room["worker_pressure"](text))

REASONS = ["high load", "desktop CPU stalls", "memory stalls", "disk floor", "low disk", "ram-floor", "active-claims",
           "insufficient RAM budget", "memory-pressure", "memory-low"]
for _ in range(3000):
    host = seed.choice(["mini", "laptop", "worker", "box-7"] if CURRENT else ["laptop", "worker", "box-7"])
    state = dict(host=host, running=seed.randrange(5), ram_mib=seed.choice([0, 191, 256, 939, seed.randrange(20000)]),
                 disk_mib=seed.choice([0, 1, 255, 256, 10240, 20480, 26624, 31744, 36864, seed.randrange(60000)]),
                 reasons=seed.sample(REASONS, seed.choice([0, 0, 0, 1, 2, 3])))
    state["floor_tier"] = room["host_tier"](host, state["disk_mib"])
    p90 = seed.choice([0, 1, 160, 166, 167, 205, 333, 334, 800, 1229, seed.randrange(4000)])
    cores = seed.choice([1, 8, 10])
    sample = dict(workers=seed.randrange(50), processes=seed.randrange(1, 2000), family_processes=seed.randrange(400),
                  family_rss_mib=seed.randrange(9000), p90_family_mib=p90 + seed.randrange(900), p90_harness_mib=p90,
                  load1=round(seed.uniform(0, 200), 2), load5=float(round(seed.choice([1, 2 * cores, seed.uniform(0, 60)]), 2)),
                  cores=cores)
    starts = [(100, seed.choice([1, 192, 256, 1024, 1536])) for _ in range(seed.choice([0, 0, 1, 3, 25]))]
    answer = room["agent_decision"](state, sample, starts)
    emit("decision", [state, sample, starts], [json.dumps(answer), room["agent_summary"](answer)])

ROWS = [90, 100, 101, 85, 86, 0, -1, True, None, 1.5, "ab", "a", [100, 256], [86, 300], [85, 300], [101, 1], [100, 0],
        [100, -1], [100], [100, 1, 2], [100.0, 256], [True, 5], ["a", "b"], {}, {"a": 1, "b": 2}, [], [99, None]]
JOURNALS = [b"", b" ", b"bad", b"{}", b"[]", b"null", b"7", b'"ab"', b"[1,", b"\xff\xfe", b"[" + b" " * 65536 + b"]"]
JOBS = [dict(digest="a" * 64, ram=512, disk=256), dict(digest="A" * 64, ram=1, disk=1), dict(digest="a" * 63, ram=1, disk=1),
        dict(digest=None, ram=1, disk=1), dict(ram=1, disk=1), dict(digest="b" * 64, disk=1), dict(digest="b" * 64, ram=1),
        dict(digest="b" * 64, ram=0, disk=1), dict(digest="b" * 64, ram=1, disk=0), dict(digest="b" * 64, ram=-1, disk=1),
        dict(digest="b" * 64, ram=True, disk=1), dict(digest="b" * 64, ram=1.0, disk=1), [], 3, None, "x",
        dict(digest="c" * 64 + "\n", ram=1, disk=1)]
with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "file"

    def through_file(raw, read):
        path.write_bytes(raw)
        with path.open("rb") as file:
            return outcome(lambda: read(file))

    rows = [json.dumps(seed.choices(ROWS, k=k)).encode() for k in (1, 1, 2, 3) for _ in range(120)]
    for raw in [*JOURNALS, *[json.dumps([r]).encode() for r in ROWS], *rows]:
        emit("journal", list(raw), through_file(raw, lambda f: room["pending_starts"](f, 100)))
    for raw in [b"", b"other data", b"x" * 513, *[json.dumps(j).encode() for j in JOBS]]:
        emit("job", list(raw), through_file(raw, room["active_job"]))

try:
    sys.path.insert(0, str(Path.home() / ".local/share/siso-disk"))
    from disk_os.capacity import Workload, decide
    from disk_os.claims import Claims
    from disk_os.fleet import STATES, pressure_state
    from disk_os.pressure import _percent
except ImportError:
    emit("disk-absent", None, None)
    sys.exit()


def near(*around):
    return seed.choice([*around, seed.randrange(64 * GIB)])


for _ in range(4000):
    total = seed.choice([16 * GIB, 16 * GIB + 7, 0, None] if seed.random() < .1 else [16 * GIB, 8 * GIB + 3])
    most = total or GIB
    mem = dict(mem_total_bytes=total, mem_avail_bytes=seed.choice([None, 0, most // 10, most // 5, most // 2, most, most + 1]),
               memorystatus_level=seed.choice([None, 0, 19, 20, 60, 90]), pressure_level=seed.choice([None, 1, 1, 1, 2, 4]))
    mem["avail_pct"] = _percent(mem["mem_avail_bytes"], total)  # collect_memory always adds it
    claims = Claims(0, 0, 0, 0, 0)
    if seed.random() < .5:
        claims = Claims(seed.choice([1, 2, 128]), seed.randint(1, 9), near(MIB, GIB), near(MIB, GIB), near(0, 0, 8 * GIB))
    free = seed.choice([None, near(4 * GIB, 5 * GIB, 6 * GIB)] if seed.random() < .1 else [near(4 * GIB, 5 * GIB, 9 * GIB)])
    previous = seed.choice([None, 0, 1, 2, 3, 4])
    report = decide(Workload(1, 0, 0, 4 * GIB), free, mem, claims)
    if free is not None and previous is not None:
        # The step that live() adds on the disk that the guard watches.
        report["state"] = pressure_state(free, report["floor_bytes"], STATES[previous])
        if report["state"] == "hold" and report["jobs_fit"]:
            report.update(decision="defer", jobs_fit=0)
            report["reasons"].append("disk-recovery")
    jobs = [dict(ram=seed.randrange(1, 4000), disk=seed.randrange(1, 4000)) for _ in range(seed.choice([0, 0, 1, 3]))]
    load = seed.choice([0.0, 7.99, 8.0, 50.0])
    done = subprocess.CompletedProcess([], 0 if report["decision"] == "ready" else 3, json.dumps(dict(data=report)).encode(), b"")
    with patch.object(sys, "platform", "darwin"), patch("os.getloadavg", return_value=(load, 1, 1)), \
            patch("os.cpu_count", return_value=8), patch("subprocess.run", return_value=done), \
            patch.dict(os.environ, SISO_HOST="mini"), contextlib.suppress(StopIteration):
        answer = outcome(lambda: room["capacity"](jobs))
    emit("disk", dict(free=free, mem=mem, claims=[claims.batches, claims.jobs, claims.disk, claims.ram, claims.floor],
                      previous=previous, jobs=[[j["ram"], j["disk"]] for j in jobs], load=load), answer)
