#!/usr/bin/env python3
"""siso-codegraph: cross-repo code, symbol, call-graph, blast-radius and near-duplicate index.
`impact-tests` lists the tests to run for the files you changed.
Run `siso-codegraph --help`. Package: tools/codegraph/."""
import os, sys

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), 'tools'))

from codegraph import cli  # noqa: E402

if __name__ == '__main__':
    sys.exit(cli.main())
