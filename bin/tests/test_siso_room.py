import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import select
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "siso-room.py"
room = runpy.run_path(str(TOOL))
GIB = 1 << 30
MIB = 1 << 20
# A separate process per agent. Only measurements and the final SISO Disk exec are simulated.
BOOT = """
import os, runpy, sys
r = runpy.run_path(sys.argv[1])
ctx = r["main"].__globals__
sys.argv = sys.argv[1:]
ctx["capacity"] = lambda active: ("mini", 2048 - sum(r["ram"] for r in active), 8192, [])
sys.stdin.readline()
raise SystemExit(r["main"]())
"""
DISK = """#!/usr/bin/env python3
import os, sys
assert sys.argv[1] == "run"
if sys.platform == "darwin":
    assert sys.argv[sys.argv.index("--floor") + 1] == "4"
assert sys.argv[sys.argv.index("--ram-gib") + 1] == "0.5"
assert sys.argv[sys.argv.index("--disk-gib") + 1] == "0.25"
args = sys.argv[sys.argv.index("--") + 1:]
os.execv(args[0], args)
"""
JOB = """
import os, sys
print(sys.argv[1], flush=True)
os._exit(int(sys.stdin.readline()))
"""


class RoomTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.state = self.home / ".local/state/siso/room-v1"
        disk = self.home / ".local/bin/siso-disk"
        disk.parent.mkdir(parents=True)
        disk.write_text(DISK)
        disk.chmod(0o755)

    def submit(self, job):
        p = subprocess.Popen([sys.executable, "-B", "-c", BOOT, str(TOOL), "run",
                              "--job", job, "--ram-mib", "512", "--disk-mib", "256", "--",
                              sys.executable, "-c", JOB, "literal ; $value"],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             text=True, env={**os.environ, "HOME": str(self.home)})
        self.addCleanup(self.finish, p)
        return p

    @staticmethod
    def finish(p):
        if p.poll() is None:
            p.communicate("0\n0\n", timeout=10)
        for f in (p.stdin, p.stdout, p.stderr):
            f.close()

    def start(self, workers):
        for p in workers:
            p.stdin.write("start\n")
            p.stdin.flush()
        admitted = []
        for p in workers:
            self.assertTrue(select.select([p.stdout], [], [], 15)[0], "decision timeout")
            if line := p.stdout.readline():
                self.assertEqual(line, "literal ; $value\n")
                admitted.append(p)
            else:
                self.assertEqual(p.wait(timeout=5), 75, p.stderr.read())
        return admitted

    def test_four_by_capacity_across_ten_submitters_then_one_replacement(self):
        workers = [self.submit("check-" + str(i)) for i in range(10)]
        admitted = self.start(workers)
        self.assertEqual(len(admitted), 4)
        admitted[0].communicate("27\n", timeout=5)
        self.assertEqual(admitted[0].returncode, 27)
        self.assertEqual(len(self.start([self.submit("replacement"), self.submit("second")])), 1)
        for f in self.state.iterdir():
            self.assertFalse(f.stat().st_mode & 0o077)
            self.assertNotIn(b"literal", f.read_bytes())
            self.assertNotIn(b"check-", f.read_bytes())

    def test_duplicate_only_one_exec_and_release_on_cancel(self):
        first, second = self.submit("same"), self.submit("same")
        live, = self.start([first, second])
        live.terminate()  # Only the blocking child of this temporary fixture.
        live.wait(timeout=5)
        self.assertEqual(len(self.start([self.submit("same")])), 1)

    def test_unsafe_files_and_links_stay_intact(self):
        self.state.mkdir(parents=True, mode=0o700)
        slot = self.state / "0"
        original = self.home / "other"
        original.write_bytes(b"foreign")
        slot.symlink_to(original)
        def probe(_):
            return "mini", 2048, 2048, []
        with self.assertRaises(OSError), room["admission"](self.state, probe):
            self.fail()
        self.assertTrue(slot.is_symlink())
        self.assertEqual(original.read_bytes(), b"foreign")
        slot.unlink()
        slot.write_bytes(b"other data")
        slot.chmod(0o600)
        with self.assertRaises(ValueError), room["admission"](self.state, probe, "batch", 100, 100, reserve=True):
            self.fail()
        self.assertEqual(slot.read_bytes(), b"other data")

    def test_read_only_check_does_not_claim_and_waits_for_laptop_pressure(self):
        def probe(_):
            return "laptop", 512, 1024, []
        for ram, disk, heavy, expected in [(512, 1024, False, "available"), (513, 1, False, "wait"),
                                           (1, 1025, False, "wait"), (1, 1, True, "wait")]:
            with room["admission"](self.state, probe, "name", ram, disk, heavy) as (r, fd):
                self.assertIsNone(fd)
                self.assertEqual(r["verdict"], expected)
        self.assertFalse(any(p.stat().st_size for p in self.state.iterdir()))

    def test_linux_uses_existing_pressure_and_job_policy(self):
        data = dict(decision="ready", active_jobs=1, free_bytes=44*GIB, floor_bytes=20*GIB,
                    ram_budget_bytes=5*GIB, claimed_ram_bytes=GIB, claimed_disk_bytes=GIB)
        sample = dict(budget_mib=1536, disk_free_gib=44, desktop_cpu_pct=12, memory_stall_pct=3, load1=2, cores=8)
        native = runpy.run_path(str(TOOL.parent / "agent-room"))
        native.update(capacity=lambda: sample)
        with patch.object(sys, "platform", "linux"), patch("runpy.run_path", return_value=native), \
                patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, json.dumps({"data": data}))):
            host, ram, disk, reasons = room["capacity"]([])
        self.assertEqual((host, ram, disk), ("laptop", 512, 23 * 1024))
        self.assertEqual(reasons, ["desktop CPU stalls", "memory stalls"])

    def test_claims_and_floor_are_never_ignored_or_counted_twice(self):
        data = dict(decision="ready", active_jobs=1, free_bytes=6*GIB, floor_bytes=4*GIB,
                    ram_budget_bytes=4*GIB, ram_avail_bytes=6*GIB, ram_reserve_bytes=2*GIB,
                    claimed_ram_bytes=GIB, claimed_disk_bytes=GIB)
        with patch.object(sys, "platform", "darwin"), patch("os.getloadavg", return_value=(1, 1, 1)), \
                patch("os.cpu_count", return_value=8), patch.dict(os.environ, SISO_OVERLAY="0"), patch("subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, json.dumps({"data": data}))
            self.assertEqual(room["capacity"]([dict(ram=1024, disk=1024)]), ("mini", 3072, 1024, []))
            self.assertEqual(run.call_args_list[0].args[0][-4:], ["--floor", "4", "--json", "--no-cpu"])
            run.side_effect = [run.return_value, subprocess.CompletedProcess([], 0, "Workers-MacBook-Pro\n")]
            self.assertEqual(room["capacity"]([])[0], "worker")
            run.side_effect = None
            data.update(decision="defer")
            run.return_value = subprocess.CompletedProcess([], 3, json.dumps({"data": data}))
            self.assertIn("SISO Disk deferred", room["capacity"]([])[3])
            data.pop("active_jobs")
            run.return_value = subprocess.CompletedProcess([], 3, json.dumps({"data": data}))
            with self.assertRaises(KeyError):
                room["capacity"]([])

    def test_older_siso_disk_without_no_cpu_is_asked_again_the_old_way(self):
        data = dict(decision="ready", active_jobs=0, free_bytes=6*GIB, floor_bytes=4*GIB,
                    ram_budget_bytes=4*GIB, ram_avail_bytes=6*GIB, ram_reserve_bytes=2*GIB,
                    claimed_ram_bytes=0, claimed_disk_bytes=0)
        refused = subprocess.CompletedProcess([], 2, b"", b"siso-disk: error: unrecognized arguments: --no-cpu\n")
        answered = subprocess.CompletedProcess([], 0, json.dumps({"data": data}).encode())
        with patch.object(sys, "platform", "darwin"), patch("os.getloadavg", return_value=(1, 1, 1)), \
                patch("os.cpu_count", return_value=8), patch.dict(room["capacity"].__globals__, host_name=lambda: "mini"), \
                patch("subprocess.run", side_effect=[refused, answered]) as run:
            self.assertEqual(room["capacity"]([])[0], "mini")
        self.assertEqual(run.call_args_list[0].args[0][-1], "--no-cpu")
        self.assertEqual(run.call_args_list[1].args[0][-1], "--json")

    def test_pressure_and_missing_telemetry_never_launch(self):
        cli = room["main"]
        for exc, expected in [(ValueError("unavailable"), 2), (None, 75)]:
            def probe(_):
                if exc:
                    raise exc
                return "mini", 512, 1024, ["high load"]
            with patch.dict(cli.__globals__, STATE=self.state, capacity=probe), \
                    patch("sys.argv", ["siso-room", "run", "--job", "verify", "--ram-mib", "32",
                                       "--disk-mib", "64", "--", "no-run"]), \
                    patch("os.execv") as called, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli(), expected)
                called.assert_not_called()

    def test_transient_load_and_child_burst_rss_do_not_block_agent_spawns(self):
        ps = "\n".join([
            "1 0 100 /sbin/init",
            "10 1 180000 /usr/local/bin/agy",
            "11 10 2500000 /usr/bin/postgres",   # transient 2.5 GiB test child
            "12 10 900000 /usr/bin/chromium",    # transient browser child
            "13 10 1444000 /usr/local/bin/tsgolint",  # transient linter child
            "14 10 230000 /usr/local/bin/live-types",  # transient type daemon child
        ])
        wp = room["worker_pressure"](ps)
        self.assertLess(wp["p90_harness_mib"], 300)
        self.assertGreater(wp["p90_family_mib"], 3000)
        r = dict(host="laptop", running=0, ram_mib=4096, disk_mib=30000, floor_tier="healthy",
                 reasons=["high load", "desktop CPU stalls"])
        sample = dict(wp, load1=12.0, load5=5.0, cores=8)
        dec = room["agent_decision"](r, sample, [])
        self.assertEqual(dec["verdict"], "available")
        self.assertGreater(dec["slots"], 0)
        self.assertEqual(dec["reasons"], [])

    def test_burst_child_knows_it_holds_a_slot(self):
        # a nested quiet-pass reads SISO_IN_BURST_SLOT and takes no second slot (18 Dec self-deadlock)
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, HOME=home)
            env.pop("SISO_IN_BURST_SLOT", None)
            p = subprocess.run([sys.executable, str(TOOL), "burst", "--slots", "1", "--timeout", "5", "--",
                                sys.executable, "-c", "import os; print(os.environ.get('SISO_IN_BURST_SLOT'), "
                                                      "os.environ.get('SISO_BURST_SLOT'))"],
                               env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.split(), ["1", "0"])

    def test_burst_slot_semaphore_bounds_concurrency(self):
        slot_id, fh = room["acquire_burst_slot"](self.state, max_slots=1, timeout_s=0.5)
        self.assertEqual(slot_id, 0)
        self.assertIsNotNone(fh)
        try:
            slot2, fh2 = room["acquire_burst_slot"](self.state, max_slots=1, timeout_s=0.1)
            self.assertIsNone(slot2)
            self.assertIsNone(fh2)
        finally:
            fh.close()
        slot3, fh3 = room["acquire_burst_slot"](self.state, max_slots=1, timeout_s=0.5)
        self.assertEqual(slot3, 0)
        fh3.close()


if __name__ == "__main__":
    unittest.main()
