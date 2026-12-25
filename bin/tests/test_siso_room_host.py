"""siso-room names its host: SISO_HOST, else the machine's name (trim call 4a, 17 Dec 2026).

Every darwin machine used to read as "mini", so the worker MacBook reported itself as the Mini and route checks
rejected its readings.
"""
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "siso-room.py"
room = runpy.run_path(str(TOOL))
host_name = room["host_name"]
GIB = 1 << 30
MIB = 1 << 20


def scutil(name):
    return patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, name + "\n"))


def overlay(place):
    return patch.dict("os.environ", SISO_OVERLAY=str(place))


@overlay(0)
class HostName(unittest.TestCase):
    def test_siso_host_wins_everywhere(self):
        for platform in ("darwin", "linux"):
            with scutil("Acme-Mac-mini"):
                self.assertEqual(host_name({"SISO_HOST": "Worker"}, platform), "worker")
                self.assertEqual(host_name({"SISO_HOST": " laptop "}, platform), "laptop")

    def test_bad_siso_host_fails_closed(self):
        for bad in ("worker mac", "../mini", "x" * 40):
            with self.assertRaises(ValueError):
                host_name({"SISO_HOST": bad}, "darwin")

    def test_machine_names(self):
        cases = {"Workers-MacBook-Pro": "worker", "Acme-Mac-mini": "mini", "Acme-Mac-Mini-2": "mini"}
        for name, want in cases.items():
            with scutil(name):
                self.assertEqual(host_name({}, "darwin"), want, name)
        with scutil("Acme-Mac-mini"):
            self.assertEqual(host_name({}, "linux"), "laptop")
        self.assertEqual(host_name({"SISO_HOST": ""}, "linux"), "laptop")

    def test_scutil_missing_falls_back_to_the_hostname(self):
        with patch("subprocess.run", side_effect=OSError("no scutil")), \
                patch("socket.gethostname", return_value="Workers-MacBook-Pro.local"):
            self.assertEqual(host_name({}, "darwin"), "worker")
        with scutil(""), patch("socket.gethostname", return_value="Acme-Mac-mini.local"):
            self.assertEqual(host_name({}, "darwin"), "mini")

    def test_the_overlay_names_the_workers(self):
        with tempfile.TemporaryDirectory() as tmp, overlay(tmp):
            file = Path(tmp) / "bin-siso-room.json"
            file.write_text('{"workers": ["acme"]}')
            for name, want in {"Acmes-MacBook-Pro": "acme", "Workers-MacBook-Pro": "mini"}.items():
                with scutil(name):
                    self.assertEqual(host_name({}, "darwin"), want, name)
            file.write_text("{")
            with scutil("Acmes-MacBook-Pro"), self.assertRaises(ValueError):
                host_name({}, "darwin")

    @unittest.skipUnless((TOOL.parents[1] / "factory").is_dir(), "no factory/ in a public copy")
    def test_each_worker_in_our_overlay_is_a_machine_of_the_fleet(self):
        """Without its name there, that machine would report itself as the Mini again."""
        machines = json.loads((TOOL.parents[1] / "factory/fleet.json").read_text())["machines"]
        with overlay(TOOL.parents[1]):
            workers = room["workers"]()
            self.assertTrue(workers)
            for worker in workers:
                [machine] = [m for m in machines if (m["ssh"] or "").startswith(worker)]
                with scutil(machine["ssh"]):
                    self.assertEqual(host_name({}, "darwin"), worker)


@overlay(0)
class CapacityReportsTheHost(unittest.TestCase):
    DATA = dict(decision="ready", active_jobs=0, free_bytes=60 * GIB, floor_bytes=4 * GIB,
                ram_budget_bytes=4 * GIB, ram_avail_bytes=6 * GIB, ram_reserve_bytes=GIB,
                claimed_ram_bytes=0, claimed_disk_bytes=0)

    def capacity(self, name, env):
        disk = subprocess.CompletedProcess([], 0, json.dumps({"data": self.DATA}))
        with patch.object(sys, "platform", "darwin"), patch("os.getloadavg", return_value=(1, 1, 1)), \
                patch("os.cpu_count", return_value=8), patch.dict("os.environ", env, clear=False), \
                patch("subprocess.run", side_effect=[disk, subprocess.CompletedProcess([], 0, name + "\n")]):
            return room["capacity"]([])

    def test_worker_mini_and_override_through_capacity(self):
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("SISO_HOST", None)
            self.assertEqual(self.capacity("Workers-MacBook-Pro", {})[0], "worker")
            self.assertEqual(self.capacity("Acme-Mac-mini", {})[0], "mini")
        self.assertEqual(self.capacity("Acme-Mac-mini", {"SISO_HOST": "worker"})[0], "worker")

    def test_hold_gib_tiers_still_resolve_for_every_host(self):
        self.assertEqual(set(room["HOLD_GIB"]), {"mini", "laptop"})
        for host in ("worker", "mini"):
            self.assertEqual(room["host_tier"](host, 50 * 1024), room["host_tier"]("mini", 50 * 1024))
        self.assertIn(room["host_tier"]("laptop", 50 * 1024), {"healthy", "watch", "constrained", "hold", "emergency"})


if __name__ == "__main__":
    unittest.main()
