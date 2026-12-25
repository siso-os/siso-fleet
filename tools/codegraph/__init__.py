"""siso-codegraph: an incremental, cross-repo code, symbol, call-graph, blast-radius and near-duplicate index.

Pure Python 3 stdlib + sqlite3 (FTS5). Entry points: bin/siso-codegraph (CLI) and bin/siso-codegraph-mcp (stdio MCP).
Modules:
  config   - DB location and the default repo registry
  filters  - what never gets indexed (secrets, private data, vendored and build trees, binaries)
  pyparse  - Python symbols, imports and calls via ast
  tsparse  - TypeScript / JavaScript structural parser
  shparse  - shell functions (for slicing scripts)
  db       - SQLite schema
  indexer  - incremental indexer
  query    - find, callers, slice, blast, dupes, status
  cli, mcp - the two front doors
"""
__version__ = '1.0.0'
