"""CI runner bridge for tools/context_diet/test_context_diet.py (Magic-W4D Dim A + Dim D)."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if os.path.join(ROOT, "tools") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "tools"))

# Keep explicit reference for bin/ci-run inventory traceability: tools/context_diet/test_context_diet.py
from context_diet.test_context_diet import (  # noqa: E402,F401
    TestAgentsDedupe,
    TestGhMatrix,
    TestReadGuard,
    TestSpillGC,
)

if __name__ == "__main__":
    unittest.main()
