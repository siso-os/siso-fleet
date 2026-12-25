# siso-room-fast

The `agents`, `status` and `burst` commands of [`bin/siso-room`](../../bin/siso-room) as one Rust program. It gives the
same JSON, text and exit codes, and uses the same state files and kernel locks, so either program can run beside the
other. `check` and `run` stay with `siso-room`.

`bin/siso-room` runs it for these three commands, and `bin/siso-room.py` for the rest.

```
cargo build --release
target/release/siso-room-fast agents [--json] [--admit]
target/release/siso-room-fast status [--json]
target/release/siso-room-fast burst [--slots N] [--timeout SECONDS] -- COMMAND
```

## Measured

Mac mini M4, macOS (Darwin 24.5.0), 25 Dec 2026, load 14 to 17 on 10 processors. Ten pairs, each Python then Rust, from
[`bench-receipt.json`](bench-receipt.json). With ten runs, p95 is the slowest.

| Command | Python p50 / p95 | Rust p50 / p95 | Faster at p50 / p95 | Largest process, Python / Rust |
|---|---|---|---|---|
| `agents --json` | 191.54 / 318.66 ms | 7.95 / 9.75 ms | 24.1x / 32.7x | 34.0 / 4.4 MiB |
| `status --json` | 193.45 / 318.92 ms | 4.37 / 7.98 ms | 44.3x / 40.0x | 33.9 / 2.2 MiB |

The goal was under 5 ms. `status` meets it at p50. `agents` does not: starting an empty program (`/usr/bin/true`) took
2.26 ms of it, and most of the rest is reading the name and memory of every process, some 820 here.

`python3 bench.py --out bench-receipt.json` measures again. All ten pairs of both commands had the same keys, order,
types and exit code, and differed only in readings that move between two calls. `reserve_mib` also differed because the
installed `siso-room` did not have pull request #809 yet.

## Where each answer comes from

`bin/siso-room` asks `siso-disk` for disk, memory and claims, so this program carries that part too
(`disk_os/capacity.py`, `claims.py`, `pressure.py`). A change to either has to be made here as well;
`tests/program/parity.py` finds the ones it covers.

| Reading | macOS | Linux |
|---|---|---|
| Free disk | `statvfs` | `statvfs` |
| Memory | `host_statistics64`, `sysctlbyname` | `/proc/meminfo`, cgroup v2 limits, `/proc/pressure/memory` |
| Load | `getloadavg` | `getloadavg`, and the desktop's cgroup pressure files as in `bin/agent-room` |
| Processes | `libproc`, `KERN_PROCARGS2` | `/proc/<pid>/stat` and `statm` |

The rules for a new agent's RAM are those of #809: 192 to 384 MiB at 1.15 times the 90th-percentile worker on the Mini,
256 to 1536 MiB at 1.25 times elsewhere.

## Differences from Python

- **Other accounts' memory (macOS).** `ps` runs as root and can read it; this program cannot. It asks `ps` once when a
  provider runs under another account, or a worker has a child under one. For `ps`, `sudo`, `su`, `login` and `top` it
  counts the process and leaves out its few MiB.
- **siso-disk itself is not called.** A missing `siso-disk`, or an invalid siso-disk policy file, stops Python and not
  this program.
- **A burst as a machine's first command.** Python makes `room-v1` readable by others, and every later admission then
  refuses it as `state-unsafe`. Here it is private from the start.
- **Ctrl-C during a burst.** The slot stays taken until the command has ended.
- **Options** have to be written in full. `argparse` also takes `--js` for `--json`.

## Tests

`cargo test --release` runs 34 tests on macOS and 32 on Linux. They cover the cases of `test_agent_admission.py` and
`test_siso_room.py` that concern these three commands, and the claim and memory rules of siso-disk.
`tests/program/parity.py` puts 9,038 made-up inputs through the real `bin/siso-room` and siso-disk code and compares
every answer; the 4,000 for siso-disk are left out where it is not installed. `SISO_ROOM_PY=<path>` compares with another
copy of `siso-room`.

Not checked: a live run on the Omarchy laptop. The Linux readings were tested on made-up folders and on a Google box
that has no T3 desktop.
