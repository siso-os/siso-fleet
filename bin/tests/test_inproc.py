"""inproc.run answers as a real start does: every case here runs both ways and must give the same result."""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inproc  # noqa: E402

TOOL = textwrap.dedent('''\
    #!/usr/bin/env python3
    import json, os, subprocess, sys, tempfile
    from pathlib import Path
    import helper
    helper.seen.append(1)
    what = sys.argv[1]
    if what == "look":
        for added in ("__CF_USER_TEXT_ENCODING", "LC_CTYPE"):   # macOS and Python add these to a real start
            os.environ.pop(added, None)
        print(json.dumps([sys.argv, os.getcwd(), dict(os.environ), sys.stdin.read(), helper.seen, __name__, __file__,
                          sys.path[0], [p for p in sys.path if p.startswith(os.environ["REPO"])], tempfile.gettempdir()]))
    if what == "bytes":
        sys.stdout.buffer.write(b"\\xff\\x00"); print("late", file=sys.stderr)
    if what == "child":
        child = [str(Path(__file__).with_name("child"))]
        subprocess.run([*child, "3"], stdout=subprocess.DEVNULL)
        got = subprocess.run([*child, "4"], capture_output=True, text=True, input="in")
        both = subprocess.run([*child, "0"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        print(got.returncode, got.stdout, got.stderr, both.stdout, both.stderr, subprocess.check_output(child + ["0"], text=True))
    if what == "none": sys.exit()
    if what == "words": sys.exit("no such thing")
    if what == "crash": raise KeyError("x")
    if what == "exec": os.execv("/bin/echo", ["echo", "replaced"])
    sys.exit(7)
''')
CHILD = ('#!/usr/bin/env python3\nimport sys\nprint("out", sys.stdin.read() if sys.argv[1] == "4" else "")\n'
         'sys.stdout.flush()\nprint("err", file=sys.stderr)\nsys.exit(int(sys.argv[1]))\n')


class Inproc(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        td = tempfile.TemporaryDirectory()
        cls.addClassCleanup(td.cleanup)
        cls.dir = Path(td.name).resolve()
        (cls.dir / "elsewhere").mkdir()
        (cls.dir / "helper.py").write_text("seen = []\n")
        for name, text in (("tool", TOOL), ("child", CHILD)):
            (cls.dir / name).write_text(text)
            (cls.dir / name).chmod(0o755)
        (cls.dir / "elsewhere/link").symlink_to(cls.dir / "tool")

    def both(self, *cmd, **kw):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.dir), "TMPDIR": str(self.dir), "REPO": inproc.ROOT}
        kw = {"cwd": self.dir / "elsewhere", "env": env, **kw}
        real = subprocess.run(cmd, capture_output=True, **kw)
        for _ in range(2):   # nothing of the first run is left for the second
            here = inproc.run(cmd, deep=True, **kw)
            self.assertEqual((here.returncode, here.stdout), (real.returncode, real.stdout), here.stderr)
        return real, here

    def test_the_command_sees_what_a_fresh_start_gives_it(self):
        before = (os.getcwd(), dict(os.environ), sys.argv, sys.path[:], sys.stdout)
        for cmd in ([str(self.dir / "tool"), "look", "a b"], [sys.executable, str(self.dir / "elsewhere/link"), "look"]):
            self.both(*cmd, input="typed", text=True)
        self.assertEqual(before, (os.getcwd(), dict(os.environ), sys.argv, sys.path, sys.stdout))

    def test_every_way_to_end(self):
        for how in ("none", "words", "crash", "other", "bytes"):
            real, here = self.both(str(self.dir / "tool"), how)
            self.assertEqual(real.stderr.splitlines()[-1:], here.stderr.splitlines()[-1:], how)

    def test_the_tools_it_starts_answer_the_same(self):
        self.both(str(self.dir / "tool"), "child", text=True)

    def test_a_command_that_replaces_itself_is_refused(self):
        with self.assertRaisesRegex(AssertionError, "start it with subprocess"):
            inproc.run([str(self.dir / "tool"), "exec"], env={"PATH": os.environ["PATH"]})


if __name__ == "__main__":
    unittest.main()
