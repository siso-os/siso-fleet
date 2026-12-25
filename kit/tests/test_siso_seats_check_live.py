"""siso-seats-check-live says what Codex really runs. The stand-in Codex stops when its input closes, as the real one does."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHECK = Path(__file__).resolve().parents[1] / "bin/siso-seats-check-live"
FAKE = """#!{python}
import json, os, select, sys, time
if sys.argv[1] == "debug":
    sys.exit(print(os.environ["TEXT"]))
for line in sys.stdin:
    ask = json.loads(line)
    if ask.get("id") == 1:
        print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
    if ask.get("id") == 2:
        time.sleep(0.2)
        if select.select([sys.stdin], [], [], 0)[0]:
            sys.exit(0)  # the input was closed before the answer
        if os.environ["ANSWER"] == "hang":
            time.sleep(60)
        print("a line that is not an answer")
        print(json.dumps({{"id": 2, **json.loads(os.environ["ANSWER"])}}), flush=True)
"""


def listed(*trust):
    return json.dumps({"result": {"data": [{"hooks": [
        {"key": f"/h/.codex/hooks.json:stop:{i}:0", "trustStatus": t} for i, t in enumerate(trust)]}]}})


class CheckLive(unittest.TestCase):
    def check(self, answer, installed=True, timeout="20", text="Working with Alice", heading="Working with Alice", reads="ok"):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / ".codex").mkdir()
            if installed:
                (home / ".codex/hooks.json").write_text("{}")
            if heading:
                (home / "kit-seats.json").write_text(json.dumps({"text_heading": heading}))
            fake = home / "codex"
            fake.write_text(FAKE.format(python=sys.executable))
            fake.chmod(0o755)
            run = subprocess.run([sys.executable, str(CHECK), "--home", folder, "--timeout", timeout], capture_output=True,
                                 text=True, env={**os.environ, "PATH": f"{folder}:{os.environ['PATH']}", "ANSWER": answer, "TEXT": text,
                                      "SISO_OVERLAY": folder if heading else "0"})
            self.assertIn(f"codex prompt-input: {reads}", run.stdout, run.stderr)
            return run.returncode, run.stdout.splitlines()[-1].split("hooks: ", 1)[1]

    def test_all_trusted_is_ok(self):
        self.assertEqual(self.check(listed("trusted", "managed")), (0, "ok (2 hooks)"))

    def test_the_seat_text_is_known_by_the_overlays_heading_and_without_one_by_any_owners(self):
        good = listed("trusted")
        self.assertEqual(self.check(good, text="Working with Bob", reads="broken (exit 0)")[0], 1)
        self.assertEqual(self.check(good, text="Working with Bob", heading=None)[0], 0)
        self.assertEqual(self.check(good, text="no seat text", heading=None, reads="broken (exit 0)")[0], 1)

    def test_a_skipped_hook_is_named(self):
        code, said = self.check(listed("trusted", "modified", "untrusted"))
        self.assertEqual((code, said), (1, "broken (2 of 3 never run: hooks.json:stop:1:0 modified, hooks.json:stop:2:0 untrusted)"))

    def test_an_empty_list_is_ok_only_where_no_hooks_are_installed(self):
        self.assertEqual(self.check(listed(), installed=False), (0, "ok (0 hooks)"))
        self.assertEqual(self.check(listed()), (1, "broken (hooks.json is there, Codex runs none of it)"))

    def test_no_answer_is_broken(self):
        self.assertEqual(self.check('{"error": {"message": "unknown method"}}'), (1, "broken (no answer)"))
        self.assertEqual(self.check("hang", timeout="3"), (1, "broken (no answer)"))


if __name__ == "__main__":
    unittest.main()
