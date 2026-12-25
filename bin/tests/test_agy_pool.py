"""agy-pool: many agents share one agy, and nothing of one agent's reaches another. A fake agy speaks ACP."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest

SLOW = 90  # seconds; every wait ends as soon as the thing happens, and a starved CI machine needs the rest
POOL = Path(__file__).resolve().parents[1] / "agy-pool"
AGY = '''import json, os, sys, threading
def say(m): print(json.dumps(m), flush=True)
def log(*what): open(os.environ["FAKE_LOG"], "a").write(json.dumps([os.getpid(), *what]) + "\\n")
log("start", sorted(os.environ))
n = 0
for line in sys.stdin:
    m = json.loads(line); method, i, p = m.get("method"), m.get("id"), m.get("params") or {}
    s = p.get("sessionId")
    if method is None:
        log("answered", i, m.get("result"))
        if "result" in m: say({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": m["result"]["for"], "text": "allowed"}})
    elif method == "initialize": say({"id": i, "result": {"hello": p}})
    elif method == "session/new":
        n += 1; s = f"{os.getpid()}-{n}"
        say({"method": "session/update", "params": {"sessionId": s, "text": "before the answer"}})
        say({"id": i, "result": {"sessionId": s}})
    elif method == "session/resume": say({"method": "session/update", "params": {"sessionId": s, "text": "history"}}); say({"id": i, "result": {}})
    elif method == "session/prompt":
        if p["text"] == "die": os._exit(1)
        if p["text"] == "stay": continue
        if p["text"] == "ask for a stranger": say({"id": "perm-2", "method": "session/request_permission", "params": {"sessionId": "gone"}})
        if p["text"] == "ask": say({"id": "perm-1", "method": "session/request_permission", "params": {"sessionId": s}})
        say({"method": "session/update", "params": {"sessionId": s, "text": "echo " + p["text"]}})
        say({"id": i, "result": {"stopReason": "end_turn"}})
    else: log(method, s or p.get("requestId")); i is not None and say({"id": i, "result": {}})
'''


class Agent:
    """T3's side of one agent, on the pool's socket."""

    def __init__(self, sock):
        self.s = socket.socket(socket.AF_UNIX)
        self.s.settimeout(SLOW)
        self.s.connect(str(sock))
        self.lines = self.s.makefile("r")

    def send(self, **m):
        self.s.sendall(json.dumps(m).encode() + b"\n")

    def ask(self, method, i=1, **params):
        """The answer, and what arrived before it. Every agent uses the same ids, as T3 does."""
        self.send(id=i, method=method, params=params)
        seen = []
        while line := self.lines.readline():
            m = json.loads(line)
            if m.get("id") == i and "method" not in m:
                return m.get("result"), seen
            seen.append(m)
        return None, seen

    def open(self, hello="t3"):
        self.ask("initialize", 0, client=hello)
        answer, before = self.ask("session/new", cwd="/tmp")
        self.session, self.early = answer["sessionId"], before or [json.loads(self.lines.readline())]
        return self

    def close(self):
        self.lines.close()
        self.s.close()


class AgyPool(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory(dir="/tmp" if sys.platform == "darwin" else None)  # a socket path holds 104 characters
        self.addCleanup(home.cleanup)
        self.home, self.log = Path(home.name), Path(home.name, "log")
        Path(home.name, "agy.py").write_text(AGY)
        self.serve()

    def serve(self, per=3, idle=30):
        self.sock = self.home / f"{per}.sock"
        self.server = subprocess.Popen(
            [sys.executable, str(POOL), "serve", str(self.sock), sys.executable, str(self.home / "agy.py")],
            env={**os.environ, "FAKE_LOG": str(self.log), "AGY_POOL_PER": str(per), "AGY_POOL_IDLE": str(idle)})
        self.addCleanup(self.server.wait, 10)
        self.addCleanup(self.server.send_signal, signal.SIGKILL)
        self.until(self.listening)

    def listening(self):
        with socket.socket(socket.AF_UNIX) as s:
            return s.connect_ex(str(self.sock)) == 0

    def until(self, true, within=SLOW):
        end = time.monotonic() + within
        while not true():
            self.assertLess(time.monotonic(), end, "waited too long")
            time.sleep(.02)

    def agent(self, **kw):
        a = Agent(self.sock)
        self.addCleanup(a.close)
        return a.open(**kw)

    def logged(self, what):
        rows = [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
        return [r for r in rows if r[1] == what]

    def test_agents_share_a_process_until_it_is_full(self):
        four = [self.agent() for _ in range(4)]
        self.assertEqual([len({a.session.split("-")[0] for a in four[:3]}), len(self.logged("start"))], [1, 2])
        self.assertEqual(len({a.session for a in four}), 4)

    def test_each_agent_hears_only_its_own_session_though_the_ids_are_the_same(self):
        agents = [self.agent() for _ in range(3)]
        for a in agents:
            a.send(id=7, method="session/prompt", params={"sessionId": a.session, "text": a.session})
        for a in agents:
            update, answer = json.loads(a.lines.readline()), json.loads(a.lines.readline())
            self.assertEqual(update["params"], {"sessionId": a.session, "text": "echo " + a.session})
            self.assertEqual((answer["id"], answer["result"]["stopReason"]), (7, "end_turn"))

    def test_an_update_sent_before_the_session_is_known_still_arrives(self):
        for a in (self.agent(), self.agent()):
            self.assertEqual([m["params"] for m in a.early], [{"sessionId": a.session, "text": "before the answer"}])

    def test_a_resumed_session_sends_its_history_to_the_agent_that_resumed_it(self):
        self.agent()
        b = Agent(self.sock)
        self.addCleanup(b.close)
        b.ask("initialize", 0, client="t3")
        self.assertEqual([m["params"]["text"] for m in b.ask("session/resume", sessionId="old")[1]], ["history"])

    def test_a_permission_question_goes_to_its_agent_and_the_answer_back(self):
        a, b = self.agent(), self.agent()
        _, seen = b.ask("session/prompt", sessionId=b.session, text="ask")
        self.assertIn("perm-1", [m.get("id") for m in seen])
        b.send(id="perm-1", result={"for": b.session})
        self.assertEqual(json.loads(b.lines.readline())["params"]["text"], "allowed")
        self.assertEqual(a.ask("session/prompt", sessionId=a.session, text="x")[1][-1]["params"]["text"], "echo x")

    def test_a_question_nobody_can_answer_is_refused(self):
        self.agent()
        b = self.agent()
        b.ask("session/prompt", sessionId=b.session, text="ask for a stranger")
        self.until(lambda: self.logged("answered"))
        self.assertEqual(self.logged("answered")[0][2:], ["perm-2", None])

    def test_cancelling_a_request_cancels_that_agents_request(self):
        a, b = self.agent(), self.agent()
        for x in (a, b):
            x.send(id=7, method="session/prompt", params={"sessionId": x.session, "text": "stay"})
        b.send(method="$/cancel_request", params={"requestId": 7})
        self.until(lambda: self.logged("$/cancel_request"))
        a.send(method="$/cancel_request", params={"requestId": 7})
        self.until(lambda: len(self.logged("$/cancel_request")) == 2)
        first, second = (r[2] for r in self.logged("$/cancel_request"))
        self.assertNotEqual(first, second)
        self.assertNotIn(7, (first, second))

    def test_a_leaving_agent_closes_its_sessions_and_nobody_elses(self):
        a, b = self.agent(), self.agent()
        a.close()
        self.until(lambda: self.logged("session/close"))
        self.assertEqual([[r[1], r[2]] for m in ("session/cancel", "session/close") for r in self.logged(m)],
                         [["session/cancel", a.session], ["session/close", a.session]])
        self.assertEqual(b.ask("session/prompt", sessionId=b.session, text="on")[0], {"stopReason": "end_turn"})

    def test_when_the_shared_process_dies_its_agents_are_told_and_the_next_one_works(self):
        a, b = self.agent(), self.agent()
        a.send(id=3, method="session/prompt", params={"sessionId": a.session, "text": "die"})
        self.assertEqual([a.lines.readline(), b.lines.readline()], ["", ""])
        self.assertTrue(self.agent().session)

    def test_agents_that_introduce_themselves_differently_do_not_share(self):
        self.assertNotEqual(*(self.agent(hello=h).session.split("-")[0] for h in ("t3", "other")))

    def test_the_server_ends_when_nobody_is_left(self):
        self.serve(per=2, idle=.5)
        self.agent().close()
        self.assertEqual(self.server.wait(SLOW), 0)
        self.assertFalse(self.sock.exists())

    @unittest.skipUnless(sys.platform == "darwin", "launchd and its nc are a Mac's")
    def test_t3s_command_joins_a_pool_that_never_sees_the_threads_login(self):
        fake = self.home / "fake-agy"
        fake.write_text(f"#!/bin/sh\nFAKE_LOG={self.log} exec {sys.executable} {self.home}/agy.py\n")
        fake.chmod(0o755)
        env = {**os.environ, "AGY_POOL_HOME": str(self.home / "p"), "AGY_POOL_IDLE": "1", "AGY_X": "1", "T3CODE_THREAD_ID": "first",
               "T3_ACP_MCP_AUTHORIZATION": "secret-1", "SOME_TOKEN": "secret-2"}
        t3 = subprocess.Popen([str(POOL), str(fake), "acp", "--stdio"], env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, text=True)
        try:
            t3.stdin.write('{"id": 0, "method": "initialize", "params": {}}\n')
            t3.stdin.flush()
            self.assertEqual(json.loads(t3.stdout.readline()), {"id": 0, "result": {"hello": {}}})
            seen = self.logged("start")[0][2]
            self.assertIn("AGY_X", seen)
            self.assertFalse({"T3CODE_THREAD_ID", "T3_ACP_MCP_AUTHORIZATION", "SOME_TOKEN"} & set(seen))
            job = next((self.home / "p").glob("*.plist"))
            self.assertNotIn("secret-", job.read_text())
            self.assertEqual(subprocess.run(["ps", "-o", "comm=", "-p", str(t3.pid)], capture_output=True,
                                            text=True).stdout.strip().split("/")[-1], "nc")
            t3.kill()  # and with its last agent the pool goes, leaving no job or file behind
            self.until(lambda: not list((self.home / "p").iterdir()))
            self.until(lambda: subprocess.run(["launchctl", "print", f"gui/{os.getuid()}/com.siso.agy-pool.{job.stem}"],
                                              capture_output=True).returncode)
        finally:
            for job in (self.home / "p").glob("*.plist"):
                subprocess.run(["launchctl", "bootout", f"gui/{os.getuid()}/com.siso.agy-pool.{job.stem}"])
            t3.kill()
            t3.communicate()

    def test_anything_but_acp_runs_the_real_agy(self):
        real = self.home / "real"
        real.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
        real.chmod(0o755)
        for args in (["--version"], ["acp", "--help"]):
            out = subprocess.run([str(POOL), str(real), *args], capture_output=True, text=True, timeout=SLOW)
            self.assertEqual(out.stdout.split(), args)


if __name__ == "__main__":
    unittest.main()
