#!/usr/bin/env python3
"""Unit tests for bin/siso-vm-admit."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin" / "siso-vm-admit"


def load_mod():
    loader = importlib.machinery.SourceFileLoader("siso_vm_admit", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class TestSisoVmAdmit(unittest.TestCase):
    def test_admits_within_8gib_and_defers_11gib_overlap(self):
        m = load_mod()
        vms = [
            {"name": "ci", "status": "Running", "memory_gib": 3.0},
            {"name": "acme-ci", "status": "Running", "memory_gib": 4.0},
            {"name": "acme-image", "status": "Stopped", "memory_gib": 4.0},
        ]
        # Starting acme-image (4G) while ci (3G) + acme-ci (4G) = 7G are running -> 11G > 8G -> DEFER!
        v1 = m.evaluate_admission(vms, "acme-image", None, 8.0)
        self.assertFalse(v1["admit"])
        self.assertEqual(v1["projected_gib"], 11.0)

        # Already-running acme-ci -> ADMIT idempotently
        v2 = m.evaluate_admission(vms, "acme-ci", None, 8.0)
        self.assertTrue(v2["admit"])

        # Once acme-ci parks, starting acme-image (3G + 4G = 7G <= 8G) -> ADMIT!
        vms[1]["status"] = "Stopped"
        v3 = m.evaluate_admission(vms, "acme-image", None, 8.0)
        self.assertTrue(v3["admit"])
        self.assertEqual(v3["projected_gib"], 7.0)


if __name__ == "__main__":
    unittest.main()
