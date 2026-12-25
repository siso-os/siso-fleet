"""Runs tools/gh_hub/test_gh_hub.py here, where ci-run looks. The suite itself lives next to the code it tests."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
from gh_hub.test_gh_hub import *  # noqa: E402,F401,F403

if __name__ == "__main__":
    unittest.main()
