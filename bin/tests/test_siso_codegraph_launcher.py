"""bin/siso-codegraph and bin/siso-codegraph-mcp pick the program: the Rust build where it has the verb, else Python."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

BIN = Path(__file__).resolve().parents[1]
CLI, MCP = BIN / "siso-codegraph", BIN / "siso-codegraph-mcp"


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
        path.write_text(f'#!/bin/sh\necho "{name}" "$@"\necho "list:$SISO_CODEGRAPH_PYTHON" >&3\nexit {code}\n')
        path.chmod(0o755)

    def ask(self, tool, *args, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith(("SISO_NATIVE", "SISO_CODEGRAPH"))}
        with open(self.home / "list", "w+") as told:
            p = subprocess.run(["sh", "-c", 'exec "$0" "$@" 3>&%d' % told.fileno(), str(tool), *args], capture_output=True,
                               text=True, pass_fds=[told.fileno()],
                               env={**clean, "HOME": str(self.home), "PATH": f"{self.path}:{os.environ['PATH']}", **env})
            told.seek(0)
            self.told = told.read().strip().removeprefix("list:")
        return p

    def test_rust_answers_its_verbs_and_keeps_the_exit_code(self):
        self.program(self.bin / "siso-codegraphd", "rust", 3)
        for args in (["find", "two words", "--limit", "5"], ["--json", "--no-refresh", "find", "--repo", "siso", "x"],
                     ["callers", "a.b", "--cwd=/tmp"], ["blast", "siso", "a.ts", "--depth", "3"], ["slice", "x", "--full"],
                     ["status"], ["find", "--", "--odd"]):
            p = self.ask(CLI, *args)
            self.assertEqual((p.stdout, p.stderr, p.returncode), ("rust " + " ".join(args) + "\n", "", 3))
            self.assertEqual(self.told, str(BIN / "siso-codegraph.py"))
        self.assertEqual(self.ask(CLI, "index").stdout, "rust index --every\n")

    def test_python_keeps_the_rest(self):
        self.program(self.bin / "siso-codegraphd", "rust")
        for args in (["dupes"], ["dead", "--repo", "siso"], ["impact-tests"], ["slice-batch", "find"], ["repos"], ["coverage"],
                     ["salvage"], ["index", "--compact"], ["--help"], ["find", "--help"], [], ["blast", "a", "b", "--cross-repo"],
                     ["--db", "find", "find", "x"], ["--repo", "find", "dupes"]):
            p = self.ask(CLI, *args)
            self.assertEqual((p.stdout.split()[:2], p.stderr), (["python", str(BIN / "siso-codegraph.py")], ""), args)
        self.assertEqual(self.ask(CLI, "find", "x", SISO_CODEGRAPH_DB="/tmp/other.sqlite").stdout.split()[0], "python")

    def test_the_mcp_server(self):
        said = self.ask(MCP)
        self.assertEqual(said.stdout.split()[:2], ["python", str(BIN / "siso-codegraph-mcp.py")])
        self.assertIn("no Rust build here", said.stderr)
        self.program(self.bin / "siso-codegraphd", "rust")
        # the gateway sets SISO_CODEGRAPH_DB for the Python one
        self.assertEqual(self.ask(MCP, SISO_CODEGRAPH_DB="/tmp/x").stdout, "rust serve\n")
        self.assertEqual(self.told, str(BIN / "siso-codegraph.py"))
        self.assertEqual(self.ask(MCP, "--db", "x").stdout.split()[0], "python")

    def test_a_missing_build_is_said_out_loud(self):
        p = self.ask(CLI, "find", "x")
        self.assertTrue(p.stdout.startswith("python"))
        self.assertIn("no Rust build here", p.stderr)

    def test_the_way_back(self):
        self.program(self.bin / "siso-codegraphd", "rust")
        off = self.home / ".siso/native/off/siso-codegraphd"
        off.parent.mkdir()
        for args in ([CLI, "find", "x"], [MCP]):
            for env in ({"SISO_NATIVE_DISABLE": "1"}, {"SISO_NATIVE_DISABLE_IDS": "x,siso-codegraphd"}):
                p = self.ask(*args, **env)
                self.assertEqual((p.stdout.split()[0], p.stderr), ("python", ""))
            off.touch()
            self.assertEqual(self.ask(*args).stdout.split()[0], "python")
            off.unlink()
            self.assertEqual(self.ask(*args).stdout.split()[0], "rust")

    def test_they_find_their_python_through_a_link(self):
        for tool in (CLI, MCP):
            link = self.home / tool.name
            link.symlink_to(tool)
            self.assertIn(str(BIN / (tool.name + ".py")), self.ask(link).stdout)


if __name__ == "__main__":
    unittest.main()
