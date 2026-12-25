"""siso context diet: PreToolUse router, spill cache, AGENTS.md deduplicator, read guard & public GH matrix dispatcher.

Pure Python 3 stdlib, no runtime dependencies. Modules:
  router        - decide(payload) -> hook response dict ({} means pass through untouched)
  spill         - content-addressed output capping for read-only commands
  spill_gc      - deterministic LRU 200 MB cap enforcer for ~/.cache/siso-spill
  agents_dedupe - SHA-256 deduplicator for multi-worktree AGENTS.md injection (KV-stable)
  read_guard    - deterministic >16 KB unwindowed Read budget guard
  gh_matrix     - fail-closed $0 GitHub Pro public-runner (siso-os/*) matrix dispatcher
"""
