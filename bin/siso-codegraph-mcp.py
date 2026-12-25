#!/usr/bin/env python3
"""siso-codegraph-mcp: stdio MCP server over the siso-codegraph index (tools/codegraph/mcp.py)."""
import os, sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'tools'))

from codegraph import mcp  # noqa: E402

if __name__ == '__main__':
    sys.exit(mcp.main())
