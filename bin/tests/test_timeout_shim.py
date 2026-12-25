"""bin/timeout gives GNU timeout's answers on every host (trim audit BT-07, 17 Dec 2026).

Whichever backend the shim picks (a compiled timeout on PATH, Homebrew's GNU, or its perl fallback, forced here with
perl -x), the exit codes must match GNU coreutils 9.11, measured on the Mini. A script stub first on PATH, like the
Mini's perl gtimeout, must be skipped, and so must a second shim copy (no exec loop). Planted defect: without the
script skip, the stub answers instead.
"""
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SHIM = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "timeout")
SKIP = """ && [ "$(head -c 2 "$t")" != '#!' ]"""
CASES = [  # (arguments, GNU exit status). The 0.3 s limits cut 30 s commands, so a run near 30 s was not cut
    ("0.3 sleep 30", 124), ("3 true", 0), ("3 sh -c 'exit 3'", 3), ("-s KILL 0.3 sleep 30", 137),
    ("-s 9 0.3 sleep 30", 137), ("-sUSR1 0.3 sleep 30", 124), ("--signal=USR2 0.3 sleep 30", 124),
    ("-s WINCH -k 0.3 0.3 sleep 30", 137),  # WINCH is ignored by default, so only -k's KILL ends it (no trap race)
    ("--preserve-status 0.3 sleep 30", 143), ("0 true", 0), ("1x true", 125), ("-s NOPE 1 true", 125), ("5", 125),
    ("5 /nonexistent/cmd", 127), ("0.3 sh -c 'sleep 30 & sleep 30'", 124),  # CMD's children die too: stdout closes
]

@unittest.skipUnless(shutil.which("perl"), "the fallback needs perl")
class TimeoutShim(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.dirs = {n: Path(tmp, n) for n in ("stub", "a", "b", "tools", "mutant")}
        for d in self.dirs.values():
            d.mkdir()
        for n in ("sh", "sleep", "true", "perl", "head"):
            (self.dirs["tools"] / n).symlink_to(shutil.which(n))
        text = Path(SHIM).read_text()
        self.assertIn(SKIP, text)
        for d, name, body in (("stub", "gtimeout", "#!/bin/sh\nexit 99\n"), ("a", "timeout", text),
                              ("b", "timeout", text), ("mutant", "timeout", text.replace(SKIP, ""))):
            (self.dirs[d] / name).write_text(body)
            (self.dirs[d] / name).chmod(0o755)
        self.env = {"PATH": ":".join(str(self.dirs[n]) for n in ("stub", "a", "b", "tools")), "HOME": tmp}

    def run_timeout(self, argv):
        start = time.monotonic()
        rc = subprocess.run(argv, env=self.env, capture_output=True, timeout=90).returncode
        return (128 - rc if rc < 0 else rc), time.monotonic() - start  # as a shell's $? shows it: KILL is 137

    def test_gnu_answers_from_shim_and_fallback(self):
        runs = [(how + args, want, [cmd, *prefix, *shlex.split(args)])
                for how, cmd, prefix in (("shim: ", str(self.dirs["a"] / "timeout"), []),
                                         ("perl -x: ", "perl", ["-x", SHIM]))
                for args, want in CASES]
        with ThreadPoolExecutor(8) as pool:  # a busy CI box can stall each start by seconds; 15 s still holds
            got = list(pool.map(lambda r: self.run_timeout(r[2]), runs))
        for (name, want, _), (rc, secs) in zip(runs, got):
            with self.subTest(name):
                self.assertEqual(rc, want)
                self.assertLess(secs, 15, "the 30 s command or its children outlived the limit")

    def test_planted_defect_without_script_skip_runs_the_stub(self):
        self.assertEqual(self.run_timeout([str(self.dirs["mutant"] / "timeout"), "0.3", "true"])[0], 99)


if __name__ == "__main__":
    unittest.main()
