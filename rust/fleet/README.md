# The fleet's Rust tools: what they saved, and why they stay apart

Measured on the Mac mini, 25 Dec 2026, with `measure.py`, through the commands agents type. Middle time, then peak memory of one
call. Python and Rust ran within 20 seconds of each other at load 3.5 to 3.7, so a quieter machine is not what made it faster.

| Call | Python | Rust |
|---|---:|---:|
| `siso-room status` | 137 ms, 30 MiB | 8 ms, 2 MiB |
| `siso-room agents` | 243 ms, 31 MiB | 11 ms, 3 MiB |
| `agent-history find` | 1,721 ms, 291 MiB | 261 ms, 31 MiB |
| `siso-codegraph find` | 104 ms, 101 MiB | 53 ms, 19 MiB |
| `siso-codegraph callers` | 100 ms, 99 MiB | 56 ms, 14 MiB |
| Code graph MCP server after one call | 96 MiB | 19 MiB |

Receipts: `receipts/after.json`, `receipts/python-same-load.json`, and `receipts/before.json` from that morning at load 20, when a
history search took 6.1 s. The server's memory is `ps` RSS, read by hand; agents share one server through the gateway.

## One program instead of three? No

- **It saves almost nothing.** Room and history exit after each call and hold no memory. Only the code graph server stays up, at
  19 MiB, so there is nothing to merge it with. The bar was 100 MiB.
- **It removes no wait.** Room answers in 8 to 11 ms already.
- **It adds a shared failure.** Today a crash in one cannot stop the others.

Look again only if a second one becomes a server that stays up.
