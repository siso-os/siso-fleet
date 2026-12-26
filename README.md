> [!IMPORTANT]
> **Moved to [siso-os/agent-os](https://github.com/siso-os/agent-os)** (MIT).
> This repository has been consolidated into [`fleet/`](https://github.com/siso-os/agent-os/tree/main/fleet).
> Consolidated commit pinned in [`SOURCES.json`](https://github.com/siso-os/agent-os/blob/main/SOURCES.json): [`7c0203bba5`](https://github.com/siso-os/siso-fleet/commit/7c0203bba555dfc4e8b8d25a751d80df1627feee).
> Active development, issues, and pull requests now live in `siso-os/agent-os`; this legacy repository is frozen for archival.

# SISO Fleet

The portable control plane [SISO Labs](https://www.sisolabs.space) uses to run many coding agents on a few machines:
who may edit which files, which agent gets which job, what each agent sees, and how a change is checked before it lands.

## What is here

| Part | Where | What it does |
|---|---|---|
| Test runner | `bin/ci-run` | Runs every suite in the repo side by side. Fails when a test file is neither run nor listed, with a reason, in `bin/ci-inventory.json`. |
| Leases | `bin/siso-lease-plane` | Reserves files before an agent edits them, so two agents never change the same file at once. |
| Routing | `bin/siso-route` | Checks who a job goes to before it starts, and what came back before it is accepted. |
| Code graph | `bin/siso-codegraph`, `tools/codegraph/` | Finds symbols, callers, near-duplicates and the tests a change can break, across repos. Also an MCP server: `bin/siso-codegraph-mcp`. |
| Hooks | `kit/hooks/` | Small Node programs that coding agents run around a tool call, such as holding a merge until its checks pass. |
| Seats | `kit/bin/siso-seats` | Installs, updates and rolls back an agent's settings and hooks as one folder. |
| Rust tools | `rust/` | `siso-room-fast`: is there room for one more job? Coming in v0.2: `siso-codegraphd` (code graph) and `siso-history` (search over saved chats). |
| Native tools | `native/`, `bin/siso-native` | Small C and Rust programs, built on first use and cached. |

## Try it

You need Python 3.14, Node 22, git and [ripgrep](https://github.com/BurntSushi/ripgrep). The Rust tools also need a current
stable Rust. It all runs on Linux; on macOS the Linux-only cases are skipped.

```bash
bin/ci-run --inventory     # every test file, and whether something runs it
bin/ci-run                 # run the suites
bin/siso-lease-plane --db /tmp/leases.db claim --owner me --repo org/app --paths src/login.py
bin/siso-lease-plane --db /tmp/leases.db list
cargo test --manifest-path rust/siso-room-fast/Cargo.toml
```

Every command explains itself with `--help`.

## Your own settings

Private settings, such as your repo list, stay out of this repo in a folder of their own: the overlay.
Point `SISO_OVERLAY` at yours, or set `SISO_OVERLAY=0` to run without one.

## Changing it

This repo is a published copy: a fresh snapshot of the portable files in a larger private repo, without its history.
Add a test for what you change, and run `bin/ci-run` before you open a pull request.

## License

[MIT](LICENSE)
