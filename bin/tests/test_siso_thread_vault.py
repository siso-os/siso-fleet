#!/usr/bin/env python3
"""Unit tests for bin/siso-thread-vault (FTS5 search, the client fence, redaction, bundle hydration, offline compact)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import platform
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "bin" / "siso-thread-vault"


class TestSisoThreadVault(unittest.TestCase):
    def test_ingest_fences_a_client_redacts_secrets_and_searches_fts5(self):
        with tempfile.TemporaryDirectory() as td:
            t3_db = Path(td) / "t3.sqlite"
            conn = sqlite3.connect(str(t3_db))
            conn.executescript(
                """
                CREATE TABLE projection_projects (project_id TEXT PRIMARY KEY, title TEXT, workspace_root TEXT);
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT,
                    provider_instance_id TEXT, created_at TEXT, updated_at TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_messages (
                    message_id TEXT PRIMARY KEY, thread_id TEXT, role TEXT,
                    streaming INTEGER, created_at TEXT, updated_at TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    turn_item_id TEXT PRIMARY KEY, thread_id TEXT, type TEXT,
                    created_at TEXT, payload_json TEXT
                );
                """
            )
            conn.execute("INSERT INTO projection_projects VALUES ('p1', 'SISO OS', '/home/user/SISO_Workspace')")
            conn.execute("INSERT INTO projection_projects VALUES ('p2', 'Client A ERP', '/home/user/ClientA_Workspace')")
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES ('t-siso-1', 'p1', 'MCP Gateway 1000x Architecture', 'claudeAgent', '2026-12-15T01:00:00Z', '2026-12-15T02:00:00Z', '{}')"
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_threads VALUES ('t-fenced-1', 'p2', 'Payroll secret thread', 'claudeAlice', '2026-12-15T01:00:00Z', '2026-12-15T02:00:00Z', '{}')"
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES ('m1', 't-siso-1', 'user', 0, '2026-12-15T01:01:00Z', '2026-12-15T01:01:00Z', ?)",
                (json.dumps({"text": "Route agents via loopback siso-mcp-gateway using token " + "sk-" + "abcdefghijklmnopqrstuvwxyz123456"}),),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_messages VALUES ('m2', 't-fenced-1', 'user', 0, '2026-12-15T01:01:00Z', '2026-12-15T01:01:00Z', ?)",
                (json.dumps({"text": "Client A internal customer record"}),),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_turn_items VALUES ('ti1', 't-siso-1', 'command_execution', '2026-12-15T01:02:00Z', ?)",
                (json.dumps({"command": "quiet-pass -- pytest -q", "output": "ALL PASS 412ms"}),),
            )
            conn.commit()
            conn.close()

            vault_dir = Path(td) / "vault"
            ext_dir = Path(td) / "ext-drive"
            env = os.environ.copy()
            env["SISO_THREAD_VAULT_DIR"] = str(vault_dir)
            env["SISO_THREAD_VAULT_EXT_ROOT"] = str(ext_dir)
            env["SISO_THREAD_VAULT_EXT_LOCAL"] = "1"
            env["SISO_THREAD_VAULT_MACHINE"] = "laptop"
            env["SISO_OVERLAY"] = td
            (Path(td) / "factory/overlay").mkdir(parents=True)
            (Path(td) / "factory/overlay/bin-siso-thread-vault.json").write_text(json.dumps({"fence": r"client\s*a|claudeAlice", "houses": {"acme": "acme"}}))

            ing = subprocess.run(
                [str(SCRIPT), "ingest", "--t3-db", str(t3_db), "--codex-db", str(Path(td) / "none.sqlite"), "--json"],
                capture_output=True, text=True, env=env, check=True,
            )
            ing_data = json.loads(ing.stdout)
            self.assertEqual(ing_data["t3"]["ingested"], 1)
            self.assertEqual(ing_data["t3"]["skipped_fenced"], 1)

            # Search finds both message content AND turn_item command output!
            srch = subprocess.run([str(SCRIPT), "search", "quiet-pass", "--json"], capture_output=True, text=True, env=env, check=True)
            hits = json.loads(srch.stdout)["hits"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["thread_id"], "t-siso-1")

            # Verify secret sk-... was redacted in FTS5 index and the fenced client was never indexed
            srch_secret = subprocess.run([str(SCRIPT), "search", "abcdefghijklmnopqrstuvwxyz123456", "--json"], capture_output=True, text=True, env=env, check=True)
            self.assertEqual(json.loads(srch_secret.stdout)["count"], 0)
            srch_fenced = subprocess.run([str(SCRIPT), "search", "Payroll", "--json"], capture_output=True, text=True, env=env, check=True)
            self.assertEqual(json.loads(srch_fenced.stdout)["count"], 0)

            # Hydrate full thread including turn_items
            shown = subprocess.run([str(SCRIPT), "show", "t-siso-1", "--turns", "--json"], capture_output=True, text=True, env=env, check=True)
            sdata = json.loads(shown.stdout)
            self.assertEqual(len(sdata["bundle"]["turn_items"]), 1)

            # Sync to external drive folder
            syn = subprocess.run([str(SCRIPT), "sync", "--json"], capture_output=True, text=True, env=env, check=True)
            self.assertTrue(json.loads(syn.stdout)["ok"])
            sent = ext_dir / "laptop" / "catalog-laptop.sqlite"
            self.assertTrue(sent.is_file())
            # the snapshot was only there to be sent: a second copy of an index over 1 GB is not kept
            self.assertEqual([p.name for p in vault_dir.glob("catalog-*")], [])

            # an index that did not change is not sent again, and a preview leaves nothing behind either
            first = sent.stat()
            subprocess.run([str(SCRIPT), "sync", "--json"], capture_output=True, text=True, env=env, check=True)
            subprocess.run([str(SCRIPT), "sync", "--dry-run", "--json"], capture_output=True, text=True, env=env, check=True)
            again = sent.stat()
            self.assertEqual((first.st_ino, first.st_mtime_ns), (again.st_ino, again.st_mtime_ns))
            self.assertEqual([p.name for p in vault_dir.glob("catalog-*")], [])


class TestSnapshot(unittest.TestCase):
    """The snapshot holds everything written so far, whether the file system could clone it or not."""

    def setUp(self):
        loader = importlib.machinery.SourceFileLoader("siso_thread_vault", str(SCRIPT))
        self.tv = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(self.tv)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog, self.snap = Path(tmp.name) / "catalog.sqlite", Path(tmp.name) / "catalog-x.sqlite"
        self.writer = sqlite3.connect(str(self.catalog))
        self.addCleanup(self.writer.close)
        self.writer.execute("PRAGMA journal_mode = WAL")
        self.writer.execute("CREATE TABLE docs (n INTEGER)")
        self.add(1)

    def add(self, n):
        self.writer.execute("INSERT INTO docs VALUES (?)", (n,))
        self.writer.commit()  # stays in the WAL: this connection never closes during the test

    def sent(self):
        conn = sqlite3.connect(str(self.snap))
        try:
            self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            return [r[0] for r in conn.execute("SELECT n FROM docs ORDER BY n")]
        finally:
            conn.close()

    def test_rows_still_in_the_wal_are_in_the_snapshot(self):
        self.snap.write_bytes(b"left by a sync that was cut short")
        how = self.tv.snapshot_catalog(self.catalog, self.snap)
        if platform.system() == "Darwin":
            self.assertEqual(how, "clone")  # every Mac volume we write to can clone
        self.assertEqual(self.sent(), [1])
        self.add(2)  # the catalog was let go of, and the snapshot does not follow it
        self.assertEqual(self.sent(), [1])

    def test_a_reader_on_an_older_version_means_a_full_copy_with_every_row(self):
        reader = sqlite3.connect(str(self.catalog), isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM docs").fetchone()
        self.add(2)
        # the row is not in the catalog's own file yet, so its date would make rsync skip a snapshot that has it
        # (asked of the call, not of the two dates: Linux gives files written within 4 ms the same one, 25 Dec)
        with unittest.mock.patch.object(self.tv.os, "utime") as dated:
            self.assertEqual(self.tv.snapshot_catalog(self.catalog, self.snap, wait=0.1), "copy")
        dated.assert_not_called()
        self.assertEqual(self.sent(), [1, 2])

    def test_a_copy_of_a_catalog_that_did_not_change_keeps_its_date(self):
        # where the file system cannot clone, two syncs in different seconds sent the same index twice
        run = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1)
        with unittest.mock.patch.object(self.tv.subprocess, "run", run):
            self.assertEqual(self.tv.snapshot_catalog(self.catalog, self.snap), "copy")
        self.assertEqual(self.sent(), [1])
        self.assertEqual(self.snap.stat().st_mtime_ns, self.catalog.stat().st_mtime_ns)


class Fence(unittest.TestCase):
    def ingest(self, checkout, place):
        env = {**os.environ, "SISO_OVERLAY": str(place), "SISO_THREAD_VAULT_DIR": str(checkout / "vault")}
        script = checkout / "bin/siso-thread-vault"
        script.parent.mkdir(exist_ok=True)
        script.write_bytes(SCRIPT.read_bytes())
        loader = checkout / "tools/control_plane/overlay.py"
        loader.parent.mkdir(parents=True, exist_ok=True)
        loader.write_bytes((ROOT / "tools/control_plane/overlay.py").read_bytes())
        return subprocess.run([sys.executable, str(script), "ingest", "--t3-db", str(checkout / "none"), "--codex-db", str(checkout / "none")],
                              capture_output=True, text=True, env=env)

    def test_a_private_checkout_without_its_fence_ingests_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            checkout = Path(td)
            self.assertEqual(self.ingest(checkout, "0").returncode, 0, "a public checkout has no fence to miss")
            (checkout / "factory/overlay").mkdir(parents=True)
            for place in ("0", checkout, checkout / "elsewhere"):
                r = self.ingest(checkout, place)
                self.assertEqual(r.returncode, 2, (place, r.stdout, r.stderr))
                self.assertIn("has no fence", r.stderr)
            (checkout / "factory/overlay/bin-siso-thread-vault.json").write_text("{")
            self.assertNotEqual(self.ingest(checkout, checkout).returncode, 0, "a broken fence is not an empty one")
            (checkout / "factory/overlay/bin-siso-thread-vault.json").write_text('{"fence": "client a"}')
            self.assertEqual(self.ingest(checkout, checkout).returncode, 0)


if __name__ == "__main__":
    unittest.main()
