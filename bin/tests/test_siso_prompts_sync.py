"""bin/siso-prompts-sync: the union of Prompts OS receipts and usage across machines only ever grows.
Run: python3 bin/tests/test_siso_prompts_sync.py
Temp folders stand in for machines; a fake ssh runs the real remote shell with HOME set to that machine's folder."""
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent / "siso-prompts-sync"
FILES = ("prompt-receipts.jsonl", "prompt-usage.jsonl")


def load():
    loader = importlib.machinery.SourceFileLoader("siso_prompts_sync", str(TOOL))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


ps = load()


def receipt(n, outcome="win", ts=None):
    return {"schema": "siso.prompt-receipt/1", "timestamp": ts or f"2026-12-25T0{n % 10}:00:00.000Z",
            "missionId": f"m{n}", "brickIds": ["a", "b"], "outcome": outcome, "prsMerged": n}


def line(record, **dump):
    return json.dumps(record, **dump) + "\n"


FAKE_SSH = textwrap.dedent("""\
    import os, subprocess, sys
    args = sys.argv[1:]
    while args and args[0] == "-o":
        args = args[2:]
    host, cmd = args[0], " ".join(args[1:])
    if host == "down":
        sys.stderr.write("ssh: connect to host down: Connection refused\\n")
        sys.exit(255)
    home = os.path.join(os.environ["FAKE_SSH_ROOT"], host)
    os.makedirs(home, exist_ok=True)
    sys.exit(subprocess.run(["bash", "-c", cmd], env={**os.environ, "HOME": home}).returncode)
    """)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="prompts-sync-"))
        self.local = self.tmp / "local"
        self.local.mkdir()

    def tearDown(self):
        subprocess.run(["rm", "-rf", str(self.tmp)])

    def folder(self, name, receipts=(), usage=(), raw=""):
        d = self.tmp / name
        d.mkdir(exist_ok=True)
        (d / FILES[0]).write_text("".join(line(r) for r in receipts) + raw)
        if usage:
            (d / FILES[1]).write_text("".join(line(r) for r in usage))
        return d

    def rows(self, d, name=FILES[0]):
        p = d / name
        return [json.loads(x) for x in p.read_text().splitlines() if x.startswith("{")] if p.exists() else []


class Merge(Base):
    def test_pulls_every_record_once_and_keeps_local_bytes_first(self):
        before = line(receipt(1)) + "not json at all\n" + line(receipt(1))   # a bad line and a duplicate: both stay
        (self.local / FILES[0]).write_text(before)
        a = self.folder("a", [receipt(1), receipt(3)], usage=[{"ts": "2026-12-25T01:00:00Z", "id": "u1"}])
        b = self.folder("b", [receipt(2), receipt(3)], raw="{broken\n")
        rep = ps.sync(self.local, [ps.Source("a", folder=a), ps.Source("b", folder=b)], hub=False)
        self.assertTrue(rep["ok"], rep)
        text = (self.local / FILES[0]).read_text()
        self.assertTrue(text.startswith(before), "the lines already there must be untouched")
        self.assertEqual([r["missionId"] for r in self.rows(self.local)][2:], ["m2", "m3"])  # timestamp order
        self.assertEqual(rep["files"][FILES[0]]["added"], 2)
        self.assertEqual(rep["files"][FILES[0]]["kept_bad_local_lines"], 1)
        self.assertEqual(rep["files"][FILES[0]]["skipped_bad_remote_lines"], 1)
        self.assertEqual(self.rows(self.local, FILES[1]), [{"ts": "2026-12-25T01:00:00Z", "id": "u1"}])

    def test_same_record_with_other_key_order_or_spacing_is_one_record(self):
        r = receipt(4)
        (self.local / FILES[0]).write_text(line(r))
        flipped = dict(reversed(list(r.items())))
        a = self.folder("a", raw=line(flipped, indent=None, separators=(" , ", " : ")))
        rep = ps.sync(self.local, [ps.Source("a", folder=a)], hub=False)
        self.assertEqual(rep["files"][FILES[0]]["added"], 0)
        self.assertEqual(len(self.rows(self.local)), 1)

    def test_records_that_differ_in_one_field_are_both_kept(self):
        (self.local / FILES[0]).write_text(line(receipt(5, "win")))
        a = self.folder("a", [receipt(5, "fail")])
        ps.sync(self.local, [ps.Source("a", folder=a)], hub=False)
        self.assertEqual([r["outcome"] for r in self.rows(self.local)], ["win", "fail"])

    def test_second_run_adds_nothing(self):
        a = self.folder("a", [receipt(1), receipt(2)])
        ps.sync(self.local, [ps.Source("a", folder=a)], hub=False)
        first = (self.local / FILES[0]).read_bytes()
        rep = ps.sync(self.local, [ps.Source("a", folder=a)], hub=False)
        self.assertEqual(rep["files"][FILES[0]]["added"], 0)
        self.assertEqual((self.local / FILES[0]).read_bytes(), first)

    def test_a_last_line_without_newline_is_not_glued_to_the_next(self):
        (self.local / FILES[0]).write_text(json.dumps(receipt(1)))
        a = self.folder("a", [receipt(2)])
        ps.sync(self.local, [ps.Source("a", folder=a)], hub=False)
        self.assertEqual([r["missionId"] for r in self.rows(self.local)], ["m1", "m2"])

    def test_push_makes_every_side_hold_the_same_set(self):
        (self.local / FILES[0]).write_text(line(receipt(1)))
        a = self.folder("a", [receipt(2)])
        b = self.folder("b", [receipt(3), receipt(1)])
        rep = ps.sync(self.local, [ps.Source("a", folder=a), ps.Source("b", folder=b)], push=True, hub=False)
        self.assertEqual(rep["files"][FILES[0]]["pushed"], {"a": 2, "b": 1})
        sets = [{ps.canonical_hash(r) for r in self.rows(d)} for d in (self.local, a, b)]
        self.assertEqual(sets[0], sets[1])
        self.assertEqual(sets[0], sets[2])
        self.assertEqual(len(sets[0]), 3)
        self.assertEqual(self.rows(b)[:2], [receipt(3), receipt(1)], "a source's own lines stay first")

    def test_both_directions_converge_whatever_order_machines_sync_in(self):
        a = self.folder("a", [receipt(1), receipt(2)])
        b = self.folder("b", [receipt(3)])
        ps.sync(a, [ps.Source("b", folder=b)], push=True, hub=False)
        ps.sync(b, [ps.Source("a", folder=a)], push=True, hub=False)
        self.assertEqual(sorted(map(ps.canonical_hash, self.rows(a))), sorted(map(ps.canonical_hash, self.rows(b))))

    def test_dry_run_writes_nothing(self):
        a = self.folder("a", [receipt(1)])
        rep = ps.sync(self.local, [ps.Source("a", folder=a)], push=True, dry_run=True, hub=False)
        self.assertEqual(rep["files"][FILES[0]]["added"], 1)
        self.assertFalse((self.local / FILES[0]).exists())
        self.assertFalse((a / FILES[1]).exists())

    def test_never_shrinks_a_file(self):
        many = [receipt(i, ts=f"2026-12-{10 + i % 15}T00:00:00Z") for i in range(40)]
        (self.local / FILES[0]).write_text("".join(line(r) for r in many[:30]) + "junk\n")
        a = self.folder("a", many[10:])
        size = (self.local / FILES[0]).stat().st_size
        ps.sync(self.local, [ps.Source("a", folder=a)], push=True, hub=False)
        self.assertGreater((self.local / FILES[0]).stat().st_size, size)
        self.assertEqual(len(self.rows_ok(self.local)), 40)

    def rows_ok(self, d):
        return [x for x in (d / FILES[0]).read_text().splitlines() if x.startswith("{")]


class Hosts(Base):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "hosts"
        fake = self.tmp / "fake_ssh.py"
        fake.write_text(FAKE_SSH)
        self.ssh = [sys.executable, str(fake)]
        os.environ["FAKE_SSH_ROOT"] = str(self.root)

    def tearDown(self):
        os.environ.pop("FAKE_SSH_ROOT", None)
        super().tearDown()

    def host_dir(self, host):
        d = self.root / host / ".local/state/siso-prompts"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def test_pulls_and_pushes_over_ssh_and_reports_a_host_that_is_down(self):
        mini = self.host_dir("mini")
        (mini / FILES[0]).write_text(json.dumps(receipt(7)))            # no newline at the end
        (self.local / FILES[0]).write_text(line(receipt(1)))
        rep = ps.sync(self.local, [ps.Source("mini", host="mini", ssh=self.ssh),
                                   ps.Source("down", host="down", ssh=self.ssh)], push=True, hub=False)
        self.assertFalse(rep["ok"])
        self.assertIn("Connection refused", rep["sources"]["down"]["error"])
        self.assertEqual([r["missionId"] for r in self.rows(self.local)], ["m1", "m7"])
        self.assertEqual([r["missionId"] for r in self.rows(mini)], ["m7", "m1"])

    def test_host_without_state_gets_its_folder_made(self):
        (self.local / FILES[0]).write_text(line(receipt(1)))
        ps.sync(self.local, [ps.Source("laptop", host="laptop", ssh=self.ssh)], push=True, hub=False)
        self.assertEqual(self.rows(self.root / "laptop/.local/state/siso-prompts"), [receipt(1)])


class Cli(Base):
    def setUp(self):
        super().setUp()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "calls.log"

    def fake(self, name, code=0):
        p = self.bin / name
        p.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.log}"\nexit {code}\n')
        p.chmod(0o755)

    def run_cli(self, *args):
        env = {**os.environ, "PATH": f"{self.bin}:/usr/bin:/bin", "SISO_PROMPTS_STATE_DIR": str(self.local)}
        return subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_rebuilds_the_hub_and_syncs_bins(self):
        self.fake("siso-prompt")
        self.fake("siso-bin-sync")
        a = self.folder("a", [receipt(1)])
        done = self.run_cli("--sources", str(a), "--sync-bins", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        rep = json.loads(done.stdout)
        self.assertEqual(rep["files"][FILES[0]]["added"], 1)
        self.assertEqual(self.calls(), [f"siso-prompt hub --out {self.local}/hub.html --state-dir {self.local}",
                                        "siso-bin-sync --apply"])

    def test_dry_run_runs_no_step(self):
        self.fake("siso-prompt")
        self.fake("siso-bin-sync")
        a = self.folder("a", [receipt(1)])
        done = self.run_cli("--sources", str(a), "--sync-bins", "--dry-run")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("would sync", done.stdout)
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.local / FILES[0]).exists())

    def test_missing_hub_tool_is_skipped_but_a_failed_bin_sync_fails(self):
        self.fake("siso-bin-sync", code=1)
        done = self.run_cli("--sync-bins", "--json")
        self.assertEqual(done.returncode, 1)
        steps = json.loads(done.stdout)["steps"]
        self.assertEqual(steps[0]["skipped"], "siso-prompt not on PATH")
        self.assertEqual(steps[1]["exit"], 1)

    def test_a_missing_sources_folder_is_a_usage_error(self):
        done = self.run_cli("--sources", str(self.tmp / "nope"))
        self.assertEqual(done.returncode, 2)


if __name__ == "__main__":
    unittest.main()
