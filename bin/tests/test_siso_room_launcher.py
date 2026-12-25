"""bin/siso-room picks the program: the Rust build for status, agents and burst, siso-room.py for all else."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

TOOL = Path(__file__).resolve().parents[1] / "siso-room"


class Launcher(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.bin = self.home / ".siso/native/bin"
        self.bin.mkdir(parents=True)
        self.path = self.home / "path"
        self.path.mkdir()
        self.program(self.path / "python3", "python")

    def program(self, path, name, code=0):
        path.write_text(f'#!/bin/sh\necho "{name}" "$@"\nexit {code}\n')
        path.chmod(0o755)

    def ask(self, *args, tool=TOOL, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("SISO_NATIVE")}
        return subprocess.run([str(tool), *args], capture_output=True, text=True,
                              env={**clean, "HOME": str(self.home), "PATH": f"{self.path}:{os.environ['PATH']}", **env})

    def test_rust_answers_its_three_commands_and_keeps_the_exit_code(self):
        self.program(self.bin / "siso-room-fast", "rust", 75)
        for args in (["status"], ["agents", "--json", "--admit"], ["--json", "status"],
                     ["burst", "--slots", "2", "--timeout=5", "--", "sh", "-c", "check --job"]):
            p = self.ask(*args)
            self.assertEqual((p.stdout, p.stderr, p.returncode), ("rust " + " ".join(args) + "\n", "", 75))

    def test_python_keeps_the_rest(self):
        self.program(self.bin / "siso-room-fast", "rust")
        for args in (["check", "--job", "a", "--ram-mib", "1"], ["run", "--", "status"], ["--help"], [],
                     ["agents", "--js"], ["status", "--heavy"]):
            p = self.ask(*args)
            self.assertEqual((p.stdout.split()[0], p.stderr), ("python", ""), args)
            self.assertIn("siso-room.py", p.stdout)

    def test_a_missing_build_is_said_out_loud(self):
        p = self.ask("agents", "--json")
        self.assertTrue(p.stdout.startswith("python"))
        self.assertIn("no Rust build here", p.stderr)

    def test_the_way_back(self):
        self.program(self.bin / "siso-room-fast", "rust")
        for env in ({"SISO_NATIVE_DISABLE": "1"}, {"SISO_NATIVE_DISABLE_IDS": "x,siso-room-fast"}):
            p = self.ask("status", **env)
            self.assertEqual((p.stdout.split()[0], p.stderr), ("python", ""))
        off = self.home / ".siso/native/off/siso-room-fast"
        off.parent.mkdir()
        off.touch()
        self.assertEqual(self.ask("status").stdout.split()[0], "python")
        off.unlink()
        self.assertEqual(self.ask("status").stdout.split()[0], "rust")

    def test_it_finds_its_python_through_a_link(self):
        link = self.home / "siso-room"
        link.symlink_to(TOOL)
        self.assertIn(str(TOOL.with_name("siso-room.py")), self.ask("check", tool=link).stdout)


if __name__ == "__main__":
    unittest.main()
