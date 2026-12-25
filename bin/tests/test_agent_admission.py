"""The incident had many live providers and no registered foreground builds."""
import concurrent.futures
import json
from pathlib import Path
import runpy
import tempfile
import time
import unittest

ROOM = runpy.run_path(str(Path(__file__).resolve().parents[1] / "siso-room.py"))


def free(active):
    return "mini", 6144, 8192, []


def normal():
    return dict(cores=10, workers=1, processes=110, family_processes=4, family_rss_mib=200,
                p90_family_mib=200, load1=1.5, load5=2.0)


def snapshot(**overrides):
    return dict(dict(host="mini", running=0, reasons=[], ram_mib=6144, disk_mib=8192), **overrides)


class Admission(unittest.TestCase):
    def test_incident_skips_every_start_even_if_job_registry_is_empty(self):
        incident = dict(normal(), workers=47, processes=1196, load1=77.17, load5=127.74)
        result = ROOM["agent_decision"](snapshot(ram_mib=939, disk_mib=0), incident, [])
        self.assertEqual((result["slots"], result["verdict"]), (0, "wait"))
        self.assertIn("provider disk budget", result["reasons"])
        # Direct pressure, too little memory and below-floor disk independently refuse a launch.
        for room, sample in [(snapshot(reasons=["disk floor"]), normal()), (snapshot(disk_mib=1), normal()),
                             (snapshot(reasons=["memory-pressure"]), normal()), (snapshot(ram_mib=67), normal())]:
            self.assertEqual(ROOM["agent_decision"](room, sample, [])["slots"], 0)

    def test_a_machine_busy_with_builds_still_takes_agents(self):
        # 22 Dec 2026: other agents' builds held the Mini at load 187 on 10, and it refused every new agent with 2.8 GiB free.
        # 25 Dec 2026: CI moved off Mini (ours -> GitHub, a client's -> GCP), so Mini caps per-agent reserve at 384 MiB (2818 // 384 = 7).
        busy = dict(normal(), load1=190.0, load5=187.6, p90_harness_mib=700)
        result = ROOM["agent_decision"](snapshot(ram_mib=2818), busy, [])
        self.assertEqual((result["verdict"], result["slots"], result["reasons"]), ("available", 7, []))
        # The owner works on the laptop and other work runs on the worker.
        # Both refuse new agents after sustained overload but allow short spikes.
        for host in ("laptop", "worker"):
            result = ROOM["agent_decision"](snapshot(host=host), busy, [])
            self.assertEqual((result["slots"], result["reasons"]), (0, ["sustained load"]))
            calm = ROOM["agent_decision"](snapshot(host=host, ram_mib=2818), dict(busy, load5=3.0), [])
            self.assertEqual((calm["verdict"], calm["slots"]), ("available", 3))

    def test_family_only_once_without_arguments_or_ids_in_receipt(self):
        rows = ("912345 1 99 /System/T3\n2 912345 2048 /opt/claude\n3 2 1024 /bin/claude\n"
                "4 3 1024 /bin/node\n5 1 2048 /bin/codex\n6 1 1024 /tmp/something-private\n"
                "7 912345 307200 /opt/agy\n8 7 512000 /bin/node\n")
        report = ROOM["worker_pressure"](rows)
        self.assertEqual(report, dict(workers=3, processes=8, family_processes=6,
                                      family_rss_mib=806, p90_family_mib=800, p90_harness_mib=800))
        sample = {**normal(), **report}
        # Mini caps per-agent start reserve at 384 MiB post-CI; non-Mini hosts keep 1.25 * p90 = 1000 MiB.
        self.assertEqual(ROOM["agent_decision"](snapshot(ram_mib=999), sample, [])["slots"], 2)
        self.assertEqual(ROOM["agent_decision"](snapshot(ram_mib=383), sample, [])["slots"], 0)
        self.assertEqual(ROOM["agent_decision"](snapshot(host="worker", ram_mib=999), sample, [])["slots"], 0)
        self.assertNotIn("private", json.dumps(report))
        self.assertNotIn("912345", json.dumps(report))
        self.assertRaises(ValueError, ROOM["worker_pressure"], "")

    def test_competing_starts_are_charged_before_processes_appear(self):
        with tempfile.TemporaryDirectory() as tmp:
            def go(i):
                return ROOM["agent_capacity"](Path(tmp), True, 100, free, normal)["verdict"]
            with concurrent.futures.ThreadPoolExecutor(8) as pool:
                results = list(pool.map(go, range(40)))
            self.assertEqual(results.count("reserved"), 20)
            self.assertEqual(results.count("wait"), 20)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), False, 114, free, normal)["slots"], 0)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), False, 115, free, normal)["slots"], 20)
            self.assertEqual(ROOM["agent_capacity"](Path(tmp), True, 115, free, normal)["slots"], 19)

    def test_registered_builds_and_pending_starts_share_resource_budgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            with ROOM["admission"](path, free, "build-a", 3072, 1024, reserve=True), \
                 ROOM["admission"](path, free, "build-b", 3072, 1024, reserve=True):
                def probe(active):
                    return "mini", 6800 - sum(row["ram"] for row in active), 8192, []
                now = int(time.time())
                self.assertEqual(ROOM["agent_capacity"](path, True, now, probe, normal)["verdict"], "reserved")
                with ROOM["admission"](path, probe, "build-c", 600, 1024, reserve=True) as (state, fd):
                    self.assertIsNone(fd)
                    self.assertEqual(state["running"], 2)
                    self.assertEqual(state["ram_mib"], 426)
                    self.assertIn("insufficient RAM budget", state["reasons"])

    def test_malformed_state_and_clock_rollback_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            start = ROOM["agent_capacity"]
            path = Path(tmp)
            start(path, True, 100, free, normal)
            self.assertRaises(ValueError, start, path, True, 99, free, normal)
            (path / ROOM["START_JOURNAL"]).write_text("bad")
            self.assertRaises(ValueError, start, path, True, 101, free, normal)
            self.assertEqual((path / ROOM["START_JOURNAL"]).read_text(), "bad")


if __name__ == "__main__":
    unittest.main()
