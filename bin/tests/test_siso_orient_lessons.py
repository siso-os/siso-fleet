"""Offline unit tests for siso-orient's bounded, fail-open recent_lessons push digest."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

BIN = Path(__file__).resolve().parent.parent
ORIENT = BIN / "siso-orient"
sys.path.insert(0, str(BIN.parent / "tools"))
from workflow_chain import chain  # noqa: E402

# Minimal offline stand-in matching siso_lessons.py CLI (--max-items, --max-chars, words, SISO_ASK_FEEDS).
SYNTH_LESSONS_SCRIPT = """#!/usr/bin/env python3
import argparse, json, os, sys
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("words", nargs="*")
ap.add_argument("--max-items", type=int, default=5)
ap.add_argument("--max-chars", type=int, default=1200)
args = ap.parse_args()

base = os.environ.get("SISO_ASK_FEEDS")
feed = (Path(base) if base else Path.home() / ".siso" / "ask-feeds") / "lessons.jsonl"
if not feed.is_file():
    sys.exit(0)
rows = []
for raw in feed.read_text(encoding="utf-8").splitlines():
    if not raw.strip():
        continue
    row = json.loads(raw)
    if args.words:
        blob = (row.get("title", "") + " " + row.get("says", "")).lower()
        if not any(w.lower() in blob for w in args.words):
            continue
    rows.append(row)
rows.sort(key=lambda r: r.get("date", ""), reverse=True)
chosen = rows[: args.max_items]
if not chosen:
    sys.exit(0)
lines = [f"RECENT CLIENT + MACHINE LESSONS ({len(chosen)}, <={args.max_chars // 4} tok; `siso ask` for more):"]
for r in chosen:
    lines.append(f"- [{r['from']} {r['date']}] {r['title']} — {r['says']}")
out = "\\n".join(lines)
print(out[: args.max_chars])
"""

SYNTH_ROWS = [
    {"from": "clients", "date": "2026-12-24", "title": "Check retry idempotency",
     "says": "Persist idempotency keys before outbound billing retries."},
    {"from": "siso-os", "date": "2026-12-23", "title": "Bound orient subprocesses",
     "says": "Keep cold-start helper timeouts at or under 1.5 seconds."},
    {"from": "clients", "date": "2026-12-22", "title": "Verify webhook signatures",
     "says": "Validate raw request bodies before parsing JSON payloads."},
    {"from": "siso-os", "date": "2026-12-21", "title": "Pin offline fixtures",
     "says": "Use temporary directories for deterministic unit tests."},
]


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_") and k != "PYTHONPATH"}
    env.update(extra)
    return env


class OrientLessonsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="siso-orient-lessons-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.helpers = self.tmp / "helpers"
        self.helpers.mkdir()
        self.feeds = self.tmp / "feeds"
        self.feeds.mkdir()
        (self.feeds / "lessons.jsonl").write_text(
            "\n".join(json.dumps(r) for r in SYNTH_ROWS) + "\n", encoding="utf-8"
        )
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self._git("init", "-q", "-b", "main")
        (self.repo / "app.py").write_text("def run():\n    return 1\n", encoding="utf-8")
        self._git("add", "app.py")
        self._git("commit", "-q", "-m", "initial synthetic commit")
        self.env = clean_env(
            HOME=str(self.home),
            SISO_CHAIN_HELPERS_DIR=str(self.helpers),
            SISO_ASK_FEEDS=str(self.feeds),
        )

    def _git(self, *args):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", *args],
            cwd=self.repo, env=clean_env(HOME=str(self.home)), capture_output=True, check=True,
        )

    def _write_script(self, name, body, executable=True):
        p = self.tmp / name
        p.write_text(body, encoding="utf-8")
        if executable:
            p.chmod(0o755)
        return p

    def _orient(self, *args, env_extra=None):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [str(ORIENT), "--repo", str(self.repo), *args],
            cwd=self.repo, env=env, capture_output=True, text=True, timeout=15,
        )

    def test_pushes_up_to_three_recent_lessons_and_passes_topic_words(self):
        script = self._write_script("siso_lessons.py", SYNTH_LESSONS_SCRIPT)
        p = self._orient(env_extra={"SISO_LESSONS_BIN": str(script)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertLessEqual(len(p.stdout.encode()), chain.ORIENT_CAP)
        self.assertIn("RECENT CLIENT + MACHINE LESSONS (3,", p.stdout)
        self.assertIn("Check retry idempotency", p.stdout)
        self.assertIn("Bound orient subprocesses", p.stdout)
        self.assertIn("Verify webhook signatures", p.stdout)
        self.assertNotIn("Pin offline fixtures", p.stdout)
        self.assertIn("VERDICT OK", p.stdout)

        pj = self._orient("--json", "--topic", "webhook", "--topic", "webhook --ignored",
                          env_extra={"SISO_LESSONS_BIN": str(script)})
        self.assertEqual(pj.returncode, 0, pj.stderr)
        data = json.loads(pj.stdout)
        self.assertIn("Verify webhook signatures", data["recent_lessons"])
        self.assertNotIn("Check retry idempotency", data["recent_lessons"])
        self.assertLessEqual(len(data["recent_lessons"]), 600)

    def test_enforces_hard_600_char_cap_and_redacts_secrets(self):
        token = "ghp_" + "Z" * 36
        verbose_script = self._write_script(
            "verbose_lessons.py",
            "#!/usr/bin/env python3\n"
            f"token = {token!r}\n"
            "print('RECENT LESSONS (3):')\n"
            "for i in range(3):\n"
            "    print(f'- [clients 2026-12-2{i}] item {i} secret={token} ' + 'x' * 280)\n",
        )
        p = self._orient("--json", env_extra={"SISO_LESSONS_BIN": str(verbose_script)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        data = json.loads(p.stdout)
        rl = data["recent_lessons"]
        self.assertLessEqual(len(rl), 600)
        self.assertNotIn(token, p.stdout)
        self.assertIn("[redacted:github-token]", rl)

    def test_single_oversized_line_stays_under_600_chars(self):
        one_line_script = self._write_script(
            "oneline_lessons.py",
            "#!/usr/bin/env python3\n"
            "print('RECENT LESSONS (1):\\n- [clients 2026-12-24] ' + 'a' * 900)\n",
        )
        p = self._orient("--json", env_extra={"SISO_LESSONS_BIN": str(one_line_script)})
        self.assertEqual(p.returncode, 0, p.stderr)
        rl = json.loads(p.stdout)["recent_lessons"]
        self.assertLessEqual(len(rl), 600)
        self.assertIn("RECENT LESSONS (1):", rl)
        self.assertTrue(rl.endswith("…"))

    def test_passes_exact_flags_and_omits_flag_like_topic_words(self):
        spy_log = self.tmp / "argv.json"
        spy_script = self._write_script(
            "spy_lessons.py",
            "#!/usr/bin/env python3\n"
            "import json, sys\n"
            f"open({str(spy_log)!r}, 'w', encoding='utf-8').write(json.dumps(sys.argv[1:]))\n"
            "print('RECENT LESSONS (1):\\n- [siso-os 2026-12-24] Captured args cleanly')\n",
        )
        p = self._orient("--topic", "billing -flag retries", env_extra={"SISO_LESSONS_BIN": str(spy_script)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(
            json.loads(spy_log.read_text(encoding="utf-8")),
            ["--max-items", "3", "--max-chars", "600", "billing", "retries"],
        )

    def test_fails_open_when_script_missing_empty_nonzero_or_disabled(self):
        empty = self._write_script("empty.py", "#!/usr/bin/env python3\n")
        failing = self._write_script(
            "failing.py",
            "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n",
        )
        non_exec = self._write_script("non_exec.sh", "#!/bin/sh\necho nope\n", executable=False)
        for label, extra in (
            ("missing", {"SISO_LESSONS_BIN": str(self.tmp / "does-not-exist.py")}),
            ("disabled", {"SISO_LESSONS_BIN": ""}),
            ("empty", {"SISO_LESSONS_BIN": str(empty)}),
            ("nonzero", {"SISO_LESSONS_BIN": str(failing)}),
            ("non_exec", {"SISO_LESSONS_BIN": str(non_exec)}),
            ("helpers_isolation", {}),
        ):
            with self.subTest(label):
                p = self._orient("--json", env_extra=extra)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertEqual(p.stderr, "")
                data = json.loads(p.stdout)
                self.assertNotIn("recent_lessons", data)
                self.assertEqual(data["verdict"], "OK")

    def test_fails_open_on_timeout(self):
        marker = self.home / "slow_finished.flag"
        slow = self._write_script(
            "slow.py",
            f"#!/usr/bin/env python3\nimport pathlib, time\ntime.sleep(30)\npathlib.Path({str(marker)!r}).write_text('done')\nprint('too late')\n",
        )
        p = self._orient("--json", env_extra={"SISO_LESSONS_BIN": str(slow)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertFalse(marker.exists(), "slow helper should be killed by LESSONS_TIMEOUT before finishing")
        data = json.loads(p.stdout)
        self.assertNotIn("recent_lessons", data)
        self.assertEqual(data["verdict"], "OK")

    def test_helpers_dir_symlink_works_without_override(self):
        (self.helpers / "siso_lessons.py").write_text(SYNTH_LESSONS_SCRIPT, encoding="utf-8")
        p = self._orient("--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Check retry idempotency", json.loads(p.stdout)["recent_lessons"])

    def test_human_output_keeps_verdict_under_orient_cap(self):
        for i in range(6):
            (self.repo / f"very_long_synthetic_module_name_{i}_padding.py").write_text("x = 1\n", encoding="utf-8")
        self._git("add", ".")
        self._git("commit", "-q", "-m", "add " + "long-commit-message " * 6)
        for i in range(6):
            (self.repo / f"dirty_very_long_synthetic_filename_{i}_padding.txt").write_text("wip\n", encoding="utf-8")
        verbose = self._write_script(
            "cap_lessons.py",
            "#!/usr/bin/env python3\n"
            "print('RECENT CLIENT + MACHINE LESSONS (3, <=150 tok; `siso ask` for more):')\n"
            "for i in range(3):\n"
            "    print(f'- [clients 2026-12-2{i}] lesson {i} ' + 'detail ' * 24)\n",
        )
        p = self._orient("--files", "app.py", env_extra={"SISO_LESSONS_BIN": str(verbose)})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertLessEqual(len(p.stdout.encode()), chain.ORIENT_CAP)
        self.assertTrue(p.stdout.rstrip().endswith("VERDICT OK"), p.stdout)

    def test_default_live_resolution_falls_back_to_projects_siso(self):
        # Simulate default resolution without SISO_LESSONS_BIN or SISO_CHAIN_HELPERS_DIR using fake HOME.
        live_script = self.home / "Projects" / "siso" / "bin" / "siso_lessons.py"
        live_script.parent.mkdir(parents=True)
        live_script.write_text(SYNTH_LESSONS_SCRIPT, encoding="utf-8")
        env = clean_env(HOME=str(self.home), SISO_ASK_FEEDS=str(self.feeds))
        p = subprocess.run(
            [str(ORIENT), "--repo", str(self.repo), "--json"],
            cwd=self.repo, env=env, capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, "")
        self.assertIn("Check retry idempotency", json.loads(p.stdout)["recent_lessons"])


if __name__ == "__main__":
    unittest.main()
