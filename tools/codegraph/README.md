# siso-codegraph

A cross-repo index of code, symbols, call graph, blast radius and near-duplicates, plus a stdio MCP server. Agents use it to
find code, read just the lines they need, and see who calls what, instead of grepping and reading whole 800-line files across
SISO repos. Pure Python 3 stdlib + sqlite3 (FTS5); no pip dependencies.

```
bin/siso-codegraph index [--repos a,b | name=/path#sub+sub] [--full-scan] [--rediscover] [--prune]
bin/siso-codegraph status
bin/siso-codegraph find <query> [--repo R] [--kind function,class,...] [--limit 20] [--cwd PATH]
bin/siso-codegraph callers <symbol|Class.method> [--repo R] [--limit 30] [--cwd PATH]
bin/siso-codegraph slice <symbol | repo:relpath:line | repo:relpath:symbol | /abs/path:symbol> [--context 2] [--with-callers 5] [--full] [--cwd PATH]
bin/siso-codegraph slice-batch <target> [<target> ... up to 15] [--with-callers 0] [--cwd PATH]
bin/siso-codegraph blast <repo> <relpath> [--depth 2]        # or: blast repo:relpath / blast /abs/path
bin/siso-codegraph dupes [--min-lines 12] [--cross-repo-only] [--limit 25] [--include-tests]
bin/siso-codegraph repos                                     # the resolved default registry
```

Every command takes `--json`. The text output is compact on purpose, to keep agent tokens low. A lookup (`find`,
`callers`, `slice`, `slice-batch`, `blast`) answers at once from the index it has. When that is older than 60 s, it also
starts one low-priority update behind itself, so the next lookup sees newer code. `dead`, `dupes`, `salvage` and
`impact-tests` wait for the update. `--no-refresh` turns both off. For code you are editing now, pass `--cwd`.

`find` takes a name (`openDesk`) or a few words saying what the code does (`qr code payment`). For words, each file counts the ones it has
in its path, names and comments, rare words count for more, and the best function of each file comes back. One word is always a name. Tried
on 23 December 2026 with the one-line summary of each of 100 `siso` modules, cut to five words: the module was in the first ten results 62
times, against 5 when every word had to sit in one function.

## Where the index lives

The DB path is chosen in this order: `--db`, then `$SISO_CODEGRAPH_DB`, then `~/.cache/siso-codegraph/index.sqlite` when it
exists, then `/Volumes/SISO-STORAGE-VAULT/SISO-VAULT/_data/siso-codegraph/index.sqlite` when the vault is mounted and this
process may use it. A machine with neither starts a local one.

- **Why `SISO-VAULT/_data/`:** the vault root has an `everyone deny add_file` ACL, so nothing can be created directly at
  the root.
- **macOS privacy:** it hides the vault from app-spawned shells and launchd (EDGE-CASES 64). The tools detect this without
  writing anything and silently use the local cache; `--verbose` prints why. No ssh workaround (graveyard IDEA-033).
- **USB vault speed:** the vault is a slow USB disk, often busy with Time Machine (we measured about 5 MB/s, with an
  in-place VACUUM taking 377 s). For a DB under `/Volumes/`:
  - The file is kept compact, and a covering `files_scan` index means a cold no-op refresh reads only a few contiguous
    pages: 0.3–0.4 s, with cold queries in single-digit ms.
  - It is never VACUUMed in place.
  - A first build, or `index --compact`, runs in RAM and is written back in one SQLite backup-API copy.
  - At startup the MCP server warms the OS page cache with one sequential read in the background, then serves queries
    from the compact file and writes small changes in place.
  - `SISO_CODEGRAPH_MEMORY=1` makes the server work from a full RAM copy instead. That copy is flushed back every 2
    minutes when dirty and on exit, and each flush rewrites the whole DB.
  - `SISO_CODEGRAPH_MEMORY=0` disables every RAM path.

## Repos (default registry, auto-discovered)

Each repo resolves to its **canonical trunk**, never to a feature worktree while a trunk exists. Candidates are ranked:
on a trunk branch (`main`/`master`, or a detached deploy tree) first, then clean, then newest commit. A dirty `main`
still beats a clean feature lane; a `~/Projects/<repo>` symlink into a feature lane loses to lane `main`. With no
canonical candidate, the `_data/worktrees/<repo>/*` lane on a trunk branch wins, else the newest clean lane.

| name | candidates |
|---|---|
| siso-os (alias `siso-omarchy`) | lane `siso-os/main`, `~/Projects/siso-os`, lane `siso-omarchy/main`, `~/Projects/siso-omarchy`, `~/.local/share/siso-os-live` |
| siso-ecosystem | lane `main`, `~/Projects/siso-ecosystem` (then lanes; never `tf-verify-*` while main exists) |
| siso-world-graph, siso-agent-stack, siso-bedrock, site-modules | lane `main`, `~/Projects/<repo>` |
| siso-token-factory | lane `main`, `~/Projects/siso-token-factory`, SISO_Agents / SISO_Agency checkouts, then the installed release |
| t3code (alias `t3`) | lane `main`, `~/Projects/t3code`, lane `siso-build` |
| client repos | the private overlay names them, their trunk branches and their lanes: `factory/overlay/tools-codegraph.json` |
| siso (alias `siso-live-core`) | lane `siso/live` where the Mini serves from it, else lane `siso/main`, `~/Projects/siso`; all of it |

**Partial checkouts.** A checkout made with `git sparse-checkout` leaves files off the disk. The index still covers their code:
each run copies it from Git into `absent/<repo>` beside the index (`absent.py`), and results name the path in the repo. To
edit such a file, open it in a lane that has it. On 23 Dec 2026 this took siso from 24% of its code to all of it.

**What a search leaves out.** A repo that is retired on the estate map, or whose folder is gone, leaves the index at the next
run. Files marked `linguist-generated` in a repo's `.gitattributes` are not indexed, so the result is the original. The same
code in two places is one result, with `same code:` naming the others.

Measured on the laptop (2026-12-13): 9 repos, 13,764 of 13,773 eligible code files (99.9%; the 9 left out are test
files with credential-shaped fixtures), 17,483 files in all, 111k symbols. A fresh build took 18.0 s and produced a 310 MB DB.

To override it, pass `--repos` (this is remembered for later auto-refreshes), or write `~/.config/siso-codegraph/repos.json`
(also settable through `$SISO_CODEGRAPH_CONFIG`) in the form `{"repos": [{"name": ..., "root": ..., "include": [...]}]}`.

## slice-batch

`slice-batch` (MCP `codegraph_slice_batch`, `targets: [...]`) takes up to 15 targets in one call. It returns numbered
slices and prints targets past the cap as "not sliced". Two targets that resolve to the same lines come back once. The
receipt gives `returned_bytes` (the distinct slices) against `full_files_bytes` (each distinct file counted once, which
is what reading the whole files would cost), plus `saved_bytes` and `saved_pct`. Callers are off by default
(`--with-callers N`).

## --cwd worktree overlay

When `--cwd` (MCP `cwd`) is inside a git worktree of an indexed repo (the same git common dir, or the indexed tree
itself), `find`, `slice`, `slice-batch` and `callers` answer against that checkout:

- **What gets re-parsed:** the worktree's `git status --porcelain` files come first. If the worktree is a different
  checkout, the indexed tree's own dirty files and the branch diff against the indexed HEAD follow. Each is parsed in
  memory under the same walls as the indexer.
- **How queries see it:** the fresh rows go into TEMP tables. TEMP views named `files`, `symbols`, `imports`,
  `import_names`, `refs` and `repos` shadow the main tables for that one connection, and `repos.root` points at the
  worktree.
- **The on-disk index is never written.** The views are dropped when the query ends.
- **Cap:** at most 600 files are parsed eagerly, and the rest are reported as `partial`. A `find`/`callers` result that
  lands in one of those files, and any `slice` of one, re-parses that file on demand, so line numbers stay fresh.
- **Speed:** parses are cached by stat. On the laptop, a lane with 37 changed files costs about 0.6 s the first time
  and 0.2–0.4 s after that. A t3code lane that has drifted 6.5k files from `siso-build` costs about 3.5 s the first time.

## Never indexed

- **Secrets:** `.env*`, `.credentials/`, keys/certs, `*secret*`/`*credential*`/`*password*` files, and any file whose
  content holds a credential-shaped token. Content-gated files are remembered as `skip` and none of their text is stored.
- **Private data:** `personal/`, `clients/` and client/customer data dirs, and `transcripts/`.
- **Vendored and generated code:** `node_modules`, `.git`, `_archive`, `_reference`, `third_party`, `vendor`, `dist`,
  `build`, `.out`/`out`, `.next`, `.repos` (t3code's upstream mirrors: 21k files), `generated/`, `*Generated.ts`,
  `*.gen.ts`, and caches.
- **Recorded test data:** `fixtures/`, `__fixtures__/`, `snapshots/`, `__snapshots__/`, `*.snap`.
- **Client and private paths:** `private/`, and the client folders and frozen trees that
  `factory/overlay/tools-codegraph.json` lists. A private checkout that cannot read that file refuses to index or search;
  `SISO_OVERLAY=0` runs without client names.
- **Junk files:** lockfiles, minified bundles, source maps, binaries, and oversize files.

## How it works

- **Incremental indexing:** each file's row holds `(repo, relpath, mtime_ns, size, sha256)`. `git ls-files` runs for all
  repos at once, then files are `lstat`ed. Only files whose mtime or size changed are read, and only files whose sha256
  changed are re-parsed. The untracked-file scan, which is slow on `siso/live`, runs at most once a minute per repo, so a
  brand-new untracked file shows up within that minute; `--full-scan` forces it. Full builds parse in a process pool while
  the main process writes.
- **Python:** `ast` gives exact functions, async functions, classes and methods with their ranges, signatures and first
  docstring line, plus imports and call sites (including callbacks and decorators).
- **TS/JS:** comments, strings, template literals and regex literals are masked, then a brace map gives exact extents for
  `function`, `class` (and its methods), `interface`, `type`, `enum` and `const` arrow functions. It also extracts
  `import`/`export from`/`require`/`import()` edges, calls, and JSX component uses.
- **Shell:** functions and command-position words.
- **Search:** FTS5 over name, camelCase/snake_case words, qualified name, path, signature and doc. Exact name matches
  always rank first.
- **Dupes:**
  - *exact:* same body once comments and whitespace are dropped.
  - *structural:* literals are masked and locals renamed in order of first use. Bodies under about 60 tokens are excluded,
    so a big template literal cannot fake a match.
  - *duplicate files:* a normalised whole-file fingerprint.
  - Tests and fixtures are excluded unless you pass `--include-tests`.
- **Blast:**
  - *importers* are found by matching module tails, then verified per language: Python absolute and relative imports, TS
    relative and `@/` aliases with `.js`→`.ts` mapping, workspace `package.json` names (including across repos), and shell
    `source`.
  - *tests* are importer tests, tests named after the file, and tests that mention it.
  - *string/CLI references* come from `rg` across every repo, filtered back through the index's walls.

## MCP

`bin/siso-codegraph-mcp` speaks MCP over stdio. It reads newline-delimited JSON-RPC, and also accepts `Content-Length`
framing, answering in the same framing. It handles `initialize`, `notifications/initialized`, `ping`, `tools/list` and
`tools/call`.

Tools: `codegraph_status`, `codegraph_find`, `codegraph_callers`, `codegraph_slice`, `codegraph_slice_batch`,
`codegraph_blast`, `codegraph_dupes`, `codegraph_dead`, `codegraph_salvage`, `codegraph_impact_tests`,
`codegraph_reindex`. Each takes `format: "text" | "json"`. `find`, `callers`, `slice` and `slice_batch` also take `cwd`.

On the Mini, the server must be launched with the vault grant, for example:

```json
{"command": "ssh", "args": ["-T", "-o", "BatchMode=yes", "localhost",
  "/Users/you/Projects/siso-os/bin/siso-codegraph-mcp"]}
```

You can instead run `bin/siso-codegraph-mcp` directly once the host app has Full Disk Access. Without either, it falls back
to `~/.cache`.

Tests: `python3 -m unittest discover -s bin/tests -p 'test_codegraph*.py'`.
