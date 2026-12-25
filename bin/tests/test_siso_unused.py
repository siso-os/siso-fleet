"""siso-unused: a wrong "nobody uses it" deletes a live command, so running and only mentioning must never be mixed up."""
import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PATH = Path(__file__).resolve().parents[1] / "siso-unused"
loader = importlib.machinery.SourceFileLoader("siso_unused", str(PATH))
unused = importlib.util.module_from_spec(importlib.util.spec_from_loader("siso_unused", loader))
loader.exec_module(unused)
NAMES = frozenset({"quiet-pass", "siso-room", "heavy", "siso-map", "row.py", "skill:explain"})


class Unused(unittest.TestCase):
    def test_a_run_counts_however_it_is_started(self):
        for command in ("siso-room check", "cd ~/x && siso-room check", "~/Projects/siso-os/bin/siso-room", "A=1 nice -n 19 siso-room | head",
                        "timeout 60 siso-room", "bash -c 'cd /x; siso-room go'", "ssh mini 'cd /x && siso-room go'", "x=$(siso-room now)",
                        "for f in a b; do siso-room $f; done", "if siso-room ok; then echo y; fi", "echo hi\nsiso-room check",
                        "siso-spill run --cap 9 --sh 'siso-room check'", "cat <<'E'\nit's open\nE\nsiso-room check"):
            self.assertIn("siso-room", unused.ran(command, NAMES), command)
        self.assertEqual({"quiet-pass", "siso-room"}, unused.ran("quiet-pass -- siso-room check", NAMES))
        self.assertEqual({"row.py"}, unused.ran("python3 bin/row.py dumb", NAMES))
        self.assertEqual({"row.py"}, unused.ran("bin/factory row dumb 'a | b'", NAMES))

    def test_reading_or_naming_a_command_is_not_a_run(self):
        for command in ("cat bin/siso-room", "grep -rn siso-room .", "git log -- bin/siso-room", "echo siso-room", "ls bin | grep siso-room",
                        "sed -n 1,9p bin/siso-room; wc -l bin/siso-room", "siso-room-old check", "siso-room --help 2>&1 | head -3",
                        "# Link the receipt (bin/siso-room)", "ls\n  # don't run siso-room"):
            self.assertEqual(set(), unused.ran(command, NAMES), command)

    def test_every_agent_s_log_is_understood(self):
        claude = {"timestamp": "2026-12-20T01:00:00Z", "message": {"content": [
            {"type": "tool_use", "name": "Bash", "input": {"command": "siso-room x"}},
            {"type": "tool_use", "name": "Skill", "input": {"skill": "explain"}},
            {"type": "text", "text": "siso-map is a command"}]}}
        codex = {"timestamp": "2026-12-20T01:00:00Z", "payload": {"type": "function_call", "arguments": json.dumps({"cmd": "heavy -- make"})}}
        codex_js = {"timestamp": "2026-12-20T01:00:00Z", "payload": {"type": "custom_tool_call", "input": 'await tools.exec_command({cmd: "siso-map where \\"x\\""})'}}
        gemini = {"created_at": "2026-12-20T01:00:00Z", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "\"quiet-pass -- ls\""}}]}
        old = {**claude, "timestamp": "2026-10-01T01:00:00Z"}
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "s.jsonl"
            log.write_text("\n".join(json.dumps(r) for r in (claude, codex, codex_js, gemini, old)) + '\n{"tool_use" broken\n')
            seen = unused.scan(([str(log)], NAMES, "2026-12-01"))
        self.assertEqual({n: ["2026-12-20"] for n in ("siso-room", "skill:explain", "heavy", "siso-map", "quiet-pass")},
                         {n: [day for _, day in made.values()] for n, made in seen.items()})

    def test_a_call_copied_into_forked_sessions_counts_once(self):
        def call(ident):
            return json.dumps({"timestamp": "2026-12-20T01:00:00Z", "message": {"content": [
                {"type": "tool_use", "id": ident, "name": "Bash", "input": {"command": "siso-room x"}}]}}) + "\n"
        with tempfile.TemporaryDirectory() as d:
            logs = Path(d) / ".claude/projects/p"
            logs.mkdir(parents=True)
            (logs / "first.jsonl").write_text(call("a") + call("b"))
            for n in range(5):
                (logs / ("fork%d.jsonl" % n)).write_text(call("a") + call("b"))
            (logs / "other.jsonl").write_text(call("c"))
            said = subprocess.run([sys.executable, str(PATH), "--here", "--json", "--days", "36500", "siso-room"],
                                  env={**os.environ, "HOME": d}, capture_output=True, text=True, check=True).stdout
            uses = json.loads(said)["uses"]
        self.assertEqual({"siso-room": [3, 2, "2026-12-20"]}, uses)

    def test_private_seats_are_never_opened(self):
        seats, houses = (re.findall(name, unused.PRIVATE.pattern) for name in (r"claude-\w+", r"\w+_Workspace"))
        self.assertTrue(seats and houses, unused.PRIVATE.pattern)
        for path in [f"/h/.config/{seat}/projects{more}" for seat in seats for more in ("", "/x")] + [f"/h/{house}" for house in houses]:
            self.assertRegex(path, unused.PRIVATE)
        self.assertNotRegex("/h/.config/siso-seat-hub/t3-claude/projects", unused.PRIVATE)


if __name__ == "__main__":
    unittest.main()
