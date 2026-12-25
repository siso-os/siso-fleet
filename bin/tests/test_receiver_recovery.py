"""Offline tests for FD-04 receiver recovery, FD-17 agent-thread steering, and FD-29 waiting classification.

All fixtures are synthetic SQLite projections with canary strings in every text/transcript column.
No real T3 writes, no worker re-execution, no network, no external messaging.
"""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
from control_plane import delivery as D  # noqa: E402
from control_plane import receiver_recovery as RR  # noqa: E402

CLI = ROOT / "bin" / "siso-route"
FX = ROOT / "bin" / "tests" / "fixtures" / "route"
CANARY = "FORBIDDEN_TRANSCRIPT_SECRET_999"


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env.update(extra)
    return env


class SyntheticT3(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.db_path = self.home / "t3-synthetic.sqlite"
        self.ledger = self.home / "recovery.ledger"
        self.now = 1797138000
        self.at = D.iso(self.now - 1800)
        self.db = sqlite3.connect(self.db_path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE projection_projects(project_id, workspace_root, archived_at, deleted_at);
            CREATE TABLE v2_threads(thread_id, project_id, title, updated_at, deleted_at, provider_instance_id, payload_json);
            CREATE TABLE v2_runs(run_id, thread_id, requested_at, completed_at, status, provider_instance_id, payload_json);
            CREATE TABLE v2_messages(message_id, thread_id, run_id, role, created_at, payload_json);
            CREATE TABLE v2_turn_items(thread_id, run_id, type, status, updated_at, provider_thread_id, payload_json);
            CREATE TABLE v2_provider_threads(provider_thread_id, thread_id, driver, updated_at, provider_instance_id,
                                            provider_session_id, payload_json);
            CREATE TABLE v2_provider_sessions(provider_session_id, model);
            CREATE TABLE v2_subagents(subagent_id, thread_id, run_id, child_thread_id, status, started_at,
                                      completed_at, updated_at, provider_instance_id, completion_delivery_state, payload_json);
            CREATE TABLE v2_runtime_requests(runtime_request_id, thread_id, node_id, kind, status, created_at,
                                             resolved_at, payload_json);
        """.replace("v2_", D.PREFIX))
        self.db.execute("INSERT INTO projection_projects VALUES (1,?,null,null)", (str(self.home / "SISO_Workspace"),))
        self.db.commit()

    def add(self, table, *values):
        self.db.execute(f"INSERT INTO {D.PREFIX}{table} VALUES ({','.join('?' for _ in values)})", values)
        self.db.commit()

    def add_thread(self, tid, created_by="user", provider="codex", when=None, **extra):
        payload = {"createdBy": created_by, "title": CANARY, **extra}
        self.add("threads", tid, 1, CANARY, when or self.at, None, provider, json.dumps(payload))

    def add_run(self, rid, tid, status="completed", user_msg=None, when=None, end=None, provider="codex"):
        at = when or self.at
        self.add("runs", rid, tid, at, end if end is not None else at, status, provider,
                 json.dumps({"userMessageId": user_msg or rid}))

    def add_msg(self, mid, tid, rid, created_by="user", when=None, **extra):
        self.add("messages", mid, tid, rid, "user", when or self.at,
                 json.dumps({"text": CANARY, "createdBy": created_by, **extra}))

    def add_worker(self, sid, tid, parent_run, status="completed", child_tid="child-t1",
                   delivery_state="delivered", observed_run=None, has_result=True, provider="codex", when=None):
        at = when or self.at
        payload = {
            "prompt": CANARY,
            "result": CANARY if has_result else "",
            "completionDelivery": {"state": delivery_state, "observedByRunId": observed_run},
        }
        self.add("subagents", sid, tid, parent_run, child_tid, status, at, at if status == "completed" else None,
                 at, provider, delivery_state, json.dumps(payload))

    def inject_failed_receiver(self, tid="parent-1", worker_id="w-1", recv_run="recv-fail-1",
                               msg_id="msg-recv-1", worker_status="completed", has_result=True,
                               delivery_state="delivered", when=None):
        at = when or self.at
        self.add_thread(tid, created_by="user", when=at)
        self.add_run("spawn-1", tid, status="completed", when=D.iso(self.now - 2400))
        self.add_worker(worker_id, tid, "spawn-1", status=worker_status, child_tid="child-" + worker_id,
                        delivery_state=delivery_state, observed_run=recv_run, has_result=has_result, when=at)
        self.add_run(recv_run, tid, status="failed", user_msg=msg_id, when=at, end=at)
        self.add_msg(msg_id, tid, recv_run, created_by="agent", when=at,
                     delegatedCompletion={"taskIds": [worker_id], "parentRunId": "spawn-1"})


class FD04ReceiverRecovery(SyntheticT3):
    def test_inject_failed_receiver_recovers_existing_result_once_across_restart(self):
        self.inject_failed_receiver()
        deliveries = []
        worker_reruns = []

        def deliver(item):
            deliveries.append(item)
            return True

        first = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                          ledger_path=self.ledger, owner="owner-runtime", deliver=deliver)
        self.assertEqual((first["recovered"], first["pending"], first["already_resolved"]), (1, 0, 0))
        self.assertEqual(first["reviews"], [])
        self.assertFalse(first["rerun_worker"])
        self.assertFalse(first["message_sent"])
        self.assertEqual(len(deliveries), 1)
        self.assertEqual(worker_reruns, [])
        self.assertEqual(deliveries[0]["saved_results"], 1)
        self.assertFalse(deliveries[0]["rerun_worker"])
        self.assertEqual(self.ledger.stat().st_mode & 0o777, 0o600)

        # Simulate full restart: fresh call reading only disk ledger + read-only DB.
        second = D.recover(self.home, "siso", now=self.now + 120, database=self.db_path,
                           ledger_path=self.ledger, owner="owner-runtime", deliver=deliver)
        self.assertEqual((second["recovered"], second["already_resolved"], second["reviews"]), (0, 1, []))
        self.assertEqual(len(deliveries), 1)

        # Delivery pulse respects durable ack and clears inspect/receiver_reviews.
        snap = D.record(self.home, "siso", now=self.now + 180, database=self.db_path, ledger_path=self.ledger)
        self.assertEqual(snap["inspect"], [])
        self.assertEqual(snap["receiver_reviews"], [])
        self.assertEqual(snap["inputs"]["return_recovered_acked"], 1)
        self.assertEqual(snap["thread_states"]["unresolved_receiver_reviews"], 0)

        # No transcripts or raw IDs leaked to ledger or delivery state.
        for text in (self.ledger.read_text(), D.state_path(self.home, "siso").read_text(), json.dumps(first)):
            self.assertNotIn(CANARY, text)

    def test_child_pointer_is_not_a_result_and_no_callback_ack_means_pending(self):
        self.inject_failed_receiver(has_result=False)
        result = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                           ledger_path=self.ledger, deliver=lambda _: True)
        self.assertEqual(result["recovered"], 0)
        self.assertEqual(result["reviews"][0]["reason"], "unresolved_review")

    def test_consumer_can_locate_durable_result_and_must_explicitly_accept(self):
        self.inject_failed_receiver()
        pending = []
        result = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                           ledger_path=self.ledger, deliver=lambda item: pending.append(item))
        self.assertEqual((result["pending"], result["recovered"]), (1, 0))
        code, = pending[0]["worker_keys"]
        located, _ = D.collect(self.home, "siso", self.now, {}, lookup=code, database=self.db_path)
        self.assertEqual(located["taskId"], "w-1")
        self.assertNotIn(CANARY, json.dumps(located))

    def test_missing_sibling_or_partial_successor_cannot_close_group(self):
        self.inject_failed_receiver()
        self.add_msg("more", "parent-1", "recv-fail-1", created_by="agent", when=self.at,
                     delegatedCompletion={"taskIds": ["unknown-worker"]})
        at = D.iso(self.now - 10)
        self.add_run("later", "parent-1", status="completed", when=at, end=at)
        self.add_msg("again", "parent-1", "later", created_by="agent", when=at,
                     delegatedCompletion={"taskIds": ["w-1"]})
        plan = D.recover(self.home, "siso", now=self.now, database=self.db_path, ledger_path=self.ledger)
        self.assertFalse(plan["candidates"][0]["successor_proven"])
        self.assertEqual(plan["reviews"][0]["reason"], "unresolved_review")

    def test_crash_between_claim_and_confirm_blocks_replay_until_explicit_release(self):
        self.inject_failed_receiver()
        attempts = []

        def crashing_deliver(item):
            attempts.append(item["claim_id"])
            raise ConnectionError("receiver crashed mid-delivery")

        crashed = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                            ledger_path=self.ledger, owner="owner-alpha", deliver=crashing_deliver)
        self.assertEqual((crashed["recovered"], crashed["pending"]), (0, 1))
        self.assertEqual(len(crashed["reviews"]), 1)
        self.assertEqual(crashed["reviews"][0]["owner"], "owner-alpha")
        first_claim = crashed["actions"][0]["claim_id"]
        self.assertEqual(attempts, [first_claim])

        # Restart after crash: pending claim stops automatic replay and produces exactly one review.
        restarted = D.recover(self.home, "siso", now=self.now + 60, database=self.db_path,
                              ledger_path=self.ledger, owner="owner-alpha", deliver=lambda item: attempts.append(item))
        self.assertEqual((restarted["recovered"], restarted["pending"]), (0, 1))
        self.assertEqual(len(restarted["reviews"]), 1)
        self.assertEqual(len(attempts), 1)

        # Wrong claim ID cannot confirm or release.
        with self.assertRaises(RR.LedgerError):
            RR.confirm_claim(self.ledger, "deadbeef")
        with self.assertRaises(RR.LedgerError):
            RR.release_claim(self.ledger, "deadbeef")

        # After verifying no effect occurred, explicit release allows one clean recovery.
        rel = D.recover(self.home, "siso", now=self.now + 90, ledger_path=self.ledger, release=first_claim)
        self.assertEqual(rel["status"], "released")

        recovered_items = []
        ok = D.recover(self.home, "siso", now=self.now + 120, database=self.db_path,
                       ledger_path=self.ledger, owner="owner-alpha", deliver=lambda item: recovered_items.append(item) or True)
        self.assertEqual((ok["recovered"], ok["pending"], ok["reviews"]), (1, 0, []))
        self.assertEqual(len(recovered_items), 1)
        self.assertNotEqual(recovered_items[0]["claim_id"], first_claim)

        # Stale confirm of the old claim ID fails closed.
        with self.assertRaises(RR.LedgerError):
            RR.confirm_claim(self.ledger, first_claim)

    def test_concurrent_cli_claims_win_exactly_once_and_confirm_durably(self):
        # Use current wall clock so CLI `siso-route pulse --recover` sees the injected failure inside its 24h window.
        import time
        now = time.time()
        at = D.iso(now - 600)
        self.now = now
        self.inject_failed_receiver(when=at)

        args = [str(CLI), "pulse", "--house", "siso", "--recover", "--claim",
                "--ledger", str(self.ledger), "--database", str(self.db_path), "--owner", "owner-runtime"]
        env = clean_env(HOME=str(self.home))
        procs = [subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
                 for _ in range(6)]
        outs = []
        for p in procs:
            out, err = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, err + out)
            outs.append(json.loads(out))

        self.assertEqual(sum(r["claimed"] for r in outs), 1)
        self.assertEqual(sum(r["pending"] for r in outs), 5)
        self.assertEqual(len(self.ledger.read_text().splitlines()), 1)

        winner = next(r for r in outs if r["claimed"] == 1)
        claim_id = winner["actions"][0]["claim_id"]

        conf = subprocess.run(
            [str(CLI), "pulse", "--house", "siso", "--recover", "--confirm", claim_id,
             "--ledger", str(self.ledger), "--owner", "owner-runtime"],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(conf.returncode, 0, conf.stderr + conf.stdout)
        self.assertEqual(json.loads(conf.stdout)["status"], "confirmed")

        after = subprocess.run(args, capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(after.returncode, 0, after.stderr + after.stdout)
        after_doc = json.loads(after.stdout)
        self.assertEqual((after_doc["claimed"], after_doc["already_resolved"], after_doc["reviews"]), (0, 1, []))
        self.assertNotIn(CANARY, after.stdout)

        # --claim without --recover fails closed (exit 2).
        bad = subprocess.run(
            [str(CLI), "pulse", "--house", "siso", "--claim", "--database", str(self.db_path)],
            capture_output=True, text=True, env=env, timeout=15,
        )
        self.assertEqual(bad.returncode, 2)

    def test_reuses_siso_route_return_ledger_format_without_conflict(self):
        import time
        now = time.time()
        self.now = now
        self.inject_failed_receiver(when=D.iso(now - 600))
        env = clean_env(HOME=str(self.home))

        # First write a route return claim+confirm into the shared ledger.
        ret = self.home / "ret.json"
        ret.write_text(json.dumps({
            "from": "thread:t-impl-01", "role": "implementer", "kind": "failure",
            "status": "build-red", "work_id": "wk-9", "attempt": 1,
        }))
        r1 = subprocess.run([str(CLI), "return", str(FX / "route-clean.json"), str(ret),
                             "--seen", str(self.ledger), "--claim"],
                            capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        cid_route = json.loads(r1.stdout)["claim_id"]
        r2 = subprocess.run([str(CLI), "return", str(FX / "route-clean.json"), str(ret),
                             "--seen", str(self.ledger), "--confirm", cid_route],
                            capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(r2.returncode, 0, r2.stderr)

        # Now recover into the SAME ledger file; both tools parse the combined ledger cleanly.
        rec = D.recover(self.home, "siso", now=now, database=self.db_path,
                        ledger_path=self.ledger, deliver=lambda item: True)
        self.assertEqual(rec["recovered"], 1)

        r3 = subprocess.run([str(CLI), "return", str(FX / "route-clean.json"), str(ret),
                             "--seen", str(self.ledger), "--claim"],
                            capture_output=True, text=True, env=env, timeout=15)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(json.loads(r3.stdout)["codes"], ["DUPLICATE"])

        # Corrupt / incomplete trailing line fails closed.
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write("claim broken-no-newline")
        with self.assertRaises(RR.LedgerError):
            RR.read_ledger(self.ledger)

    def test_timing_only_human_run_does_not_prove_rescue_but_proven_successor_does(self):
        self.inject_failed_receiver()
        # A human-initiated run happens 10 minutes later, with no delegatedCompletion or ack for w-1.
        later = D.iso(self.now - 1200)
        self.add_run("human-later", "parent-1", status="completed", user_msg="m-human", when=later, end=later)
        self.add_msg("m-human", "parent-1", "human-later", created_by="user", when=later)

        plan = D.recover(self.home, "siso", now=self.now, database=self.db_path, ledger_path=self.ledger)
        self.assertEqual(len(plan["candidates"]), 1)
        cand = plan["candidates"][0]
        self.assertTrue(cand["later_run_unproven"])
        self.assertFalse(cand["successor_proven"])
        self.assertEqual(cand["resolution"], "recoverable_saved_result")
        self.assertEqual(len(plan["reviews"]), 1)

        # Now a real successor run explicitly receives w-1 and completes.
        succ_at = D.iso(self.now - 600)
        self.add_run("recv-succ", "parent-1", status="completed", user_msg="m-succ", when=succ_at, end=succ_at)
        self.add_msg("m-succ", "parent-1", "recv-succ", created_by="agent", when=succ_at,
                     delegatedCompletion={"taskIds": ["w-1"]})

        after = D.recover(self.home, "siso", now=self.now, database=self.db_path, ledger_path=self.ledger)
        self.assertTrue(after["candidates"][0]["successor_proven"])
        self.assertEqual(after["candidates"][0]["resolution"], "resolved")
        self.assertEqual(after["reviews"], [])

    def test_unresolved_failed_receiver_without_saved_result_assigns_one_owner_one_review(self):
        # Worker failed with no saved result, and receiving run failed with 2 duplicate delivery messages.
        self.inject_failed_receiver(worker_status="failed", has_result=False)
        self.add_msg("msg-recv-dup", "parent-1", "recv-fail-1", created_by="agent", when=D.iso(self.now - 1790),
                     delegatedCompletion={"taskIds": ["w-1"]})

        delivered = []
        res = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                        ledger_path=self.ledger, owner="platform-owner",
                        deliver=lambda item: delivered.append(item) or True)
        self.assertEqual(delivered, [])
        self.assertEqual(res["recovered"], 0)
        self.assertEqual(len(res["reviews"]), 1)
        self.assertEqual(res["reviews"][0]["owner"], "platform-owner")
        self.assertEqual(res["reviews"][0]["reason"], "unresolved_review")
        self.assertFalse(res["reviews"][0]["rerun_worker"])

    def test_subagent_only_failed_receiver_without_message_row_recovers_once(self):
        self.add_thread("parent-no-msg", created_by="user")
        self.add_run("recv-dead", "parent-no-msg", status="failed", when=self.at, end=self.at)
        self.add_worker("w-a", "parent-no-msg", "spawn-0", status="completed", observed_run="recv-dead")
        self.add_worker("w-b", "parent-no-msg", "spawn-0", status="completed", observed_run="recv-dead")

        seen_calls = []
        res = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                        ledger_path=self.ledger, deliver=lambda item: seen_calls.append(item) or True)
        self.assertEqual(res["recovered"], 1)
        self.assertEqual(len(seen_calls), 1)
        self.assertEqual(seen_calls[0]["completed_workers"], 2)
        self.assertEqual(seen_calls[0]["saved_results"], 2)

    def test_partial_ack_plus_failed_sibling_does_not_re_recover_acked_worker(self):
        self.add_thread("parent-mix", created_by="user")
        self.add_run("recv-mix", "parent-mix", status="failed", user_msg="m-mix", when=self.at, end=self.at)
        self.add_worker("w-acked", "parent-mix", "spawn-0", status="completed",
                        delivery_state="acknowledged", observed_run="recv-mix", has_result=True)
        self.add_worker("w-failed", "parent-mix", "spawn-0", status="failed",
                        delivery_state="delivered", observed_run="recv-mix", has_result=False)
        self.add_msg("m-mix", "parent-mix", "recv-mix", created_by="agent", when=self.at,
                     delegatedCompletion={"taskIds": ["w-acked", "w-failed"]})
        delivered = []
        res = D.recover(self.home, "siso", now=self.now, database=self.db_path,
                        ledger_path=self.ledger, deliver=lambda item: delivered.append(item) or True)
        self.assertEqual(delivered, [])
        self.assertEqual(res["recovered"], 0)
        self.assertEqual(len(res["reviews"]), 1)
        self.assertEqual(res["reviews"][0]["reason"], "unresolved_review")

    def test_cli_pulse_recover_plan_works_via_symlink_from_unrelated_cwd(self):
        import time
        now = time.time()
        self.now = now
        self.inject_failed_receiver(when=D.iso(now - 600))
        link = self.home / "bin" / "siso-route"
        link.parent.mkdir()
        link.symlink_to(CLI)
        elsewhere = self.home / "elsewhere"
        elsewhere.mkdir()
        r = subprocess.run(
            [str(link), "pulse", "--house", "siso", "--recover",
             "--ledger", str(self.ledger), "--database", str(self.db_path)],
            capture_output=True, text=True, cwd=elsewhere, env=clean_env(HOME=str(self.home)), timeout=15,
        )
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        doc = json.loads(r.stdout)
        self.assertEqual(len(doc["candidates"]), 1)
        self.assertEqual(len(doc["reviews"]), 1)
        self.assertFalse(doc["rerun_worker"])
        self.assertFalse(doc["message_sent"])
        self.assertFalse(self.ledger.exists())  # read-only plan creates no ledger
        self.assertNotIn(CANARY, r.stdout)


class FD17AgentThreadSteering(SyntheticT3):
    def test_human_correction_after_tools_inside_agent_created_thread_appears(self):
        # Agent-created thread (with delegatedFrom + createdBy='agent').
        self.add_thread("agent-th", created_by="agent", delegatedFrom={"threadId": "boss-1"})
        self.add_run("r-agent", "agent-th", status="completed", user_msg="m-agent-0", when=D.iso(self.now - 1800))
        self.add_msg("m-agent-0", "agent-th", "r-agent", created_by="agent", when=D.iso(self.now - 1800))
        # Tool action occurs before human corrections.
        self.add("turn_items", "agent-th", "r-agent", "command_execution", "completed",
                 D.iso(self.now - 1750), "p1", json.dumps({"startedAt": D.iso(self.now - 1760), "input": CANARY}))

        # 1. Mid-run human correction AFTER the tool inside the agent-created thread.
        self.add_msg("m-mid-steer", "agent-th", "r-agent", created_by="user", when=D.iso(self.now - 1700))

        # 2. Follow-up human correction as a new run AFTER the tool inside the agent-created thread.
        self.add_run("r-human-2", "agent-th", status="completed", user_msg="m-follow-steer",
                     when=D.iso(self.now - 1500))
        self.add_msg("m-follow-steer", "agent-th", "r-human-2", created_by="user", when=D.iso(self.now - 1500))

        # 3. Control: normal user-created thread where human starts BEFORE any tool action.
        self.add_thread("user-th", created_by="user")
        self.add_run("r-user", "user-th", status="completed", user_msg="m-user-start", when=D.iso(self.now - 1800))
        self.add_msg("m-user-start", "user-th", "r-user", created_by="user", when=D.iso(self.now - 1800))
        self.add("turn_items", "user-th", "r-user", "file_change", "completed",
                 D.iso(self.now - 1700), "p2", json.dumps({"startedAt": D.iso(self.now - 1710)}))

        # 4. Control: excluded seat inside an agent-created thread must stay excluded.
        excluded = "other" + D.EXCLUDED_SEATS[0].title()
        self.add_thread("excluded-agent-th", created_by="agent", provider=excluded)
        self.add_run("r-excluded", "excluded-agent-th", status="completed", user_msg="m-excluded",
                     when=D.iso(self.now - 1600), provider=excluded)
        self.add_msg("m-excluded", "excluded-agent-th", "r-excluded", created_by="user", when=D.iso(self.now - 1600))

        doc, _ = D.collect(self.home, "siso", self.now, {}, keys=True, database=self.db_path)
        inp = doc["inputs"]
        self.assertEqual(inp["human_inputs"], 3)
        self.assertEqual(inp["starts"], 2)  # m-follow-steer + m-user-start
        self.assertEqual(inp["other_inputs"], 1)  # m-mid-steer
        self.assertEqual(inp["mid_run_corrections"], 1)
        self.assertEqual(inp["human_inputs_in_agent_threads"], 2)
        self.assertEqual(inp["starts_in_agent_threads"], 1)
        self.assertEqual(inp["corrections_after_tool"], 2)
        self.assertEqual(inp["corrections_in_agent_threads"], 2)

        k_mid = D.key("input", "agent-th", "m-mid-steer")
        k_follow = D.key("input", "agent-th", "m-follow-steer")
        k_start = D.key("input", "user-th", "m-user-start")

        corr_by_key = {c["key"]: c for c in doc["corrections"]}
        self.assertEqual(set(corr_by_key), {k_mid, k_follow})
        self.assertEqual(corr_by_key[k_mid]["kind"], "mid_run_correction")
        self.assertTrue(corr_by_key[k_mid]["agent_thread"])
        self.assertTrue(corr_by_key[k_mid]["after_tool"])
        self.assertEqual(corr_by_key[k_follow]["kind"], "followup_correction")
        self.assertTrue(corr_by_key[k_follow]["agent_thread"])
        self.assertTrue(corr_by_key[k_follow]["after_tool"])

        keys_by_code = {r["key"]: r for r in doc["intent_keys"]}
        self.assertEqual(set(keys_by_code), {k_mid, k_follow, k_start})
        self.assertEqual(keys_by_code[k_start]["kind"], "start")
        self.assertFalse(keys_by_code[k_start]["agent_thread"])
        self.assertFalse(keys_by_code[k_start]["after_tool"])

        # Local locate resolves the steering input cleanly.
        located, _ = D.collect(self.home, "siso", self.now, {}, lookup=k_mid, database=self.db_path)
        self.assertEqual(located, {"threadId": "agent-th", "runId": "r-agent", "messageId": "m-mid-steer"})

        # Recorded state carries zero transcripts or raw IDs.
        D.record(self.home, "siso", now=self.now, database=self.db_path)
        raw_state = D.state_path(self.home, "siso").read_text()
        for secret in (CANARY, "agent-th", "m-mid-steer", "m-follow-steer"):
            self.assertNotIn(secret, raw_state)


class FD29WaitingThreadClassification(SyntheticT3):
    def test_waiting_parent_with_runnable_children_no_escalation(self):
        self.add_thread("parent-busy", created_by="user")
        self.add_run("r-wait", "parent-busy", status="waiting", when=self.at, end=None)
        for i in range(5):
            self.add_worker(f"kid-run-{i}", "parent-busy", "r-wait", status="running",
                            child_tid=f"c-{i}", delivery_state=None, has_result=False)
        for i in range(3):
            self.add_worker(f"kid-q-{i}", "parent-busy", "r-wait", status="queued",
                            child_tid=f"cq-{i}", delivery_state=None, has_result=False)

        doc = D.record(self.home, "siso", now=self.now, database=self.db_path)
        ts = doc["thread_states"]
        self.assertEqual(ts["waiting_on_children"], 1)
        self.assertEqual(ts["human_escalations"], 0)
        self.assertEqual(ts["needs_human_decision"], 0)
        self.assertEqual(ts["failed"], 0)
        self.assertEqual(ts["unresolved_receiver_reviews"], 0)
        self.assertEqual(doc["inspect"], [])
        self.assertEqual(doc["receiver_reviews"], [])

    def test_distinguishes_all_five_states_and_emits_one_review_for_unresolved_receiver(self):
        # 1. Waiting parent with runnable children -> waiting_on_children (no escalation).
        self.add_thread("th-kids", created_by="user")
        self.add_run("r-kids", "th-kids", status="waiting", when=self.at, end=None)
        self.add_worker("kid-live", "th-kids", "r-kids", status="running", delivery_state=None, has_result=False)

        # 2. Deferred / snoozed thread -> deferred (no escalation).
        self.add_thread("th-defer", created_by="user", snoozedUntil=D.iso(self.now + 3600))
        self.add_run("r-defer", "th-defer", status="completed", when=self.at)

        # 3. Required human decision -> needs_human_decision (1 human escalation).
        self.add_thread("th-human", created_by="user")
        self.add_run("r-human", "th-human", status="waiting", when=self.at, end=None)
        self.add("runtime_requests", "req-1", "th-human", "node-1", "user_input", "pending",
                 self.at, None, json.dumps({"answers": CANARY}))

        # 4. Unresolved failed receiver (2 workers on 1 failed receiving run) -> failed + EXACTLY ONE review.
        self.inject_failed_receiver(tid="th-recv", worker_id="w-1", recv_run="recv-fail", msg_id="m-r1")
        self.add_worker("w-2", "th-recv", "spawn-1", status="completed", observed_run="recv-fail")
        self.add_msg("m-r2", "th-recv", "recv-fail", created_by="agent", when=D.iso(self.now - 1795),
                     delegatedCompletion={"taskIds": ["w-2"], "parentRunId": "spawn-1"})

        # 5. Idle completed thread -> idle_completed (no escalation).
        self.add_thread("th-idle", created_by="user", settledAt=self.at)
        self.add_run("r-idle", "th-idle", status="completed", when=self.at)

        # 6. Actively running thread -> running (no escalation).
        self.add_thread("th-run", created_by="user")
        self.add_run("r-run", "th-run", status="running", when=self.at, end=None)

        doc = D.record(self.home, "siso", now=self.now, database=self.db_path)
        ts = doc["thread_states"]
        self.assertEqual(ts["waiting_on_children"], 1)
        self.assertEqual(ts["deferred"], 1)
        self.assertEqual(ts["needs_human_decision"], 1)
        self.assertEqual(ts["failed"], 1)
        self.assertEqual(ts["idle_completed"], 1)
        self.assertEqual(ts["running"], 1)
        self.assertEqual(ts["human_escalations"], 1)
        self.assertEqual(ts["unresolved_receiver_reviews"], 1)
        self.assertEqual(len(doc["receiver_reviews"]), 1)
        self.assertEqual(len(doc["inspect"]), 1)
        self.assertEqual(doc["receiver_reviews"][0]["owner"], "owner-runtime")

        # Repeated poll does not multiply the review.
        again = D.record(self.home, "siso", now=self.now + 90, database=self.db_path)
        self.assertEqual(len(again["receiver_reviews"]), 1)
        self.assertEqual(again["new_inspections"], 0)
        self.assertEqual(again["thread_states"]["unresolved_receiver_reviews"], 1)

        # Canary never leaks into delivery.json.
        self.assertNotIn(CANARY, D.state_path(self.home, "siso").read_text())

    def test_idle_subagent_with_active_child_thread_counts_as_waiting_on_children(self):
        self.add_thread("parent-idle-kid", created_by="user")
        self.add_run("r-parent-wait", "parent-idle-kid", status="waiting", when=self.at, end=None)
        self.add_thread("child-active", created_by="agent", delegatedFrom={"threadId": "parent-idle-kid"})
        self.add_run("r-child-run", "child-active", status="running", when=self.at, end=None)
        self.add_worker("w-idle", "parent-idle-kid", "r-parent-wait", status="idle",
                        child_tid="child-active", delivery_state=None, has_result=False)

        doc = D.record(self.home, "siso", now=self.now, database=self.db_path)
        ts = doc["thread_states"]
        self.assertEqual(ts["waiting_on_children"], 1)
        self.assertEqual(ts["running"], 1)
        self.assertEqual(ts["human_escalations"], 0)
        self.assertEqual(ts["unresolved_receiver_reviews"], 0)


class ExcludedSeats(unittest.TestCase):
    def test_sql_and_python_leave_out_the_same_seats(self):
        seats = ("codex", "otherAlice", "client-a_2", "", None)
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        for excluded, kept in (((), ["codex", "otherAlice", "client-a_2", "", None]), (("alice", "client-a"), ["codex", "", None])):
            with mock.patch.object(RR, "EXCLUDED_SEATS", excluded):
                got = [s for s in seats if db.execute("SELECT 1 FROM (SELECT ? AS seat) WHERE 1=1" + RR._not_excluded("coalesce(seat,'')"), (s,)).fetchone()]
                self.assertEqual((got, [s for s in seats if not RR._is_excluded(s)]), (kept, kept))
        with mock.patch.object(RR, "EXCLUDED_SEATS", ("a'b",)), self.assertRaises(ValueError):
            RR._not_excluded("seat")


if __name__ == "__main__":
    unittest.main()
