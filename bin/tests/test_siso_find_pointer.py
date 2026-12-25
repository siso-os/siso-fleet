"""`siso-find` is `siso have` now: an old call still gets an answer, and a machine without `siso` says so."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

COMMAND = Path(__file__).resolve().parents[1] / "siso-find"


class Pointer(unittest.TestCase):
    def run_with(self, siso, *args):
        with tempfile.TemporaryDirectory() as home:
            if siso:
                Path(home, "siso").write_text('#!/bin/sh\necho "siso $*"\n')
                Path(home, "siso").chmod(0o755)
            return subprocess.run([COMMAND, *args], capture_output=True, text=True, env={**os.environ, "PATH": f"{home}:/usr/bin:/bin"})

    def test_an_old_call_gets_the_list_and_the_new_names(self):
        for args in (("ask", "send an invoice"), ("where", "omarchy"), ("docs", "x", "--json"), ()):
            got = self.run_with(True, *args)
            self.assertEqual((got.returncode, got.stdout), (0, "siso have\n"), args)
            for name in ("siso have", "siso-codegraph find", "siso how"):
                self.assertIn(name, got.stderr)

    def test_without_siso_it_fails_and_names_the_repair(self):
        got = self.run_with(False, "ask", "x")
        self.assertEqual((got.returncode, got.stdout), (1, ""))
        self.assertIn("siso-runtime-sync apply", got.stderr)


if __name__ == "__main__":
    unittest.main()
