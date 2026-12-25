"""Offline tests for personal fleet reconciliation."""
import datetime
import json
import os
import plistlib
import runpy
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

BIN = Path(__file__).resolve().parents[1]
SHA = "abcdef12" + "0" * 32


class FleetUpdate(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        h = self.home = Path(tmp.name).resolve()
        self.m = runpy.run_path(str(BIN / "siso-fleet-update"))["main"].__globals__
        self.m.update(HOME=h, STATE=h / ".local/state/siso-fleet-update",
                      APP=h / ".local/share/siso-fleet-update", OS=h / "Projects/siso-os",
                      WT=h / "SISO_Workspace/_data/worktrees")
        self.m["STATE"].mkdir(parents=True)
        self.real_run = self.m["run"]
        self.m["run"] = Mock(side_effect=AssertionError("unexpected command"))

    def test_no_change_checks_once_across_worktrees_and_never_fetches(self):
        m = self.m
        m["checkout"] = Mock(return_value=("main", SHA))
        def git(path, action, *args):
            if action == "rev-parse":
                return "/example/common"
            self.assertEqual(action, "ls-remote")
            return f"{SHA}\trefs/heads/main"
        m["git"] = Mock(side_effect=git)
        tips = {}
        for path in ("primary", "secondary"):
            self.assertEqual(m["advance"](path, ["siso-os"], tips), SHA)
        self.assertEqual(m["checkout"].call_count, 2)
        self.assertEqual(sum(c.args[1] == "ls-remote" for c in m["git"].call_args_list), 1)

    def test_git_fast_forward_and_offline_retry(self):
        m = self.m
        src, dest = self.home / "upstream", self.home / "main"
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                   GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        def local(path, *args):
            return subprocess.check_output(["git", "-C", str(path), *args], env=env,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        local(self.home, "init", "-q", "-b", "main", str(src))
        def commit(value):
            (src / "file").write_text(value)
            local(src, "add", "file")
            local(src, "commit", "-qm", value)
            return local(src, "rev-parse", "HEAD")
        old = commit("v1")
        local(self.home, "clone", "-q", str(src), str(dest))
        new = commit("v2")
        def route(path, *args):
            if args[0] == "remote":
                return m["REPO"]
            return local(path, *args)
        m["git"] = route
        offline = src.with_name("offline")
        src.rename(offline)
        with self.assertRaises(subprocess.CalledProcessError):
            m["advance"](dest, ["siso"])
        self.assertEqual(local(dest, "rev-parse", "HEAD"), old)
        offline.rename(src)
        self.assertEqual(m["advance"](dest, ["siso"]), new)
        self.assertEqual((dest / "file").read_text(), "v2")
        (dest / "file").write_text("my changes")
        commit("v3")
        with self.assertRaisesRegex(m["Hold"], "tracked changes"):
            m["advance"](dest, ["siso"])
        self.assertEqual((dest / "file").read_text(), "my changes")


    def test_another_fetch_that_moved_main_first_does_not_hold_the_update_up(self):
        # 23 Dec 2026: every worktree shares origin/main. For 12 minutes each run met "cannot lock ref" or a main that was
        # already further, and no machine got anything.
        m, Hold = self.m, self.m["Hold"]
        src, dest = self.home / "upstream", self.home / "main"
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                   GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_EMAIL="fixture@example.invalid")

        def local(path, *args):
            r = subprocess.run(["git", "-C", str(path), *args], env=env, capture_output=True, text=True)
            if r.returncode:
                raise Hold(f"git {args[0]} exit {r.returncode}")
            return r.stdout.strip()

        def commit(value):
            (src / "file").write_text(value)
            local(src, "add", "file")
            local(src, "commit", "-qm", value)
            return local(src, "rev-parse", "HEAD")

        def update(before_fetch, refused=False):
            def route(path, *args):
                if args[0] == "remote":
                    return m["REPO"]
                if args[0] == "fetch":
                    before_fetch()
                    if refused:
                        raise Hold("git fetch exit 1: error: cannot lock ref 'refs/remotes/origin/main'")
                return local(path, *args)
            m["git"] = route
            return m["advance"](dest, ["siso"])

        local(self.home, "init", "-q", "-b", "main", str(src))
        commit("v1")
        local(self.home, "clone", "-q", str(src), str(dest))
        second = commit("v2")
        self.assertEqual(update(lambda: commit("v3")), second, "main went on: this run takes the commit it had checked")
        third = local(src, "rev-parse", "HEAD")
        self.assertEqual(update(lambda: local(dest, "fetch", "-q", "origin"), refused=True), third)
        self.assertEqual((dest / "file").read_text(), "v3")
        commit("v4")
        with self.assertRaises(Hold):  # refused, and the commit is not here
            update(lambda: None, refused=True)
        with self.assertRaises(Hold):  # main was replaced meanwhile, without the commit that was checked
            update(lambda: (local(src, "reset", "-q", "--hard", third), commit("another v4")))
        self.assertEqual(local(dest, "rev-parse", "HEAD"), third)

    def test_a_dead_index_lock_is_moved_aside_and_one_with_work_in_it_stays(self):
        m = self.m
        src, dest = self.home / "upstream", self.home / "main"
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                   GIT_AUTHOR_NAME="Fixture", GIT_COMMITTER_NAME="Fixture",
                   GIT_AUTHOR_EMAIL="fixture@example.invalid", GIT_COMMITTER_EMAIL="fixture@example.invalid")
        def local(path, *args):
            return subprocess.check_output(["git", "-C", str(path), *args], env=env,
                                           stderr=subprocess.DEVNULL, text=True).strip()
        local(self.home, "init", "-q", "-b", "main", str(src))
        (src / "file").write_text("v1")
        local(src, "add", "file")
        local(src, "commit", "-qm", "v1")
        local(self.home, "clone", "-q", str(src), str(dest))
        (src / "file").write_text("v2")
        local(src, "add", "file")
        local(src, "commit", "-qm", "v2")
        new = local(src, "rev-parse", "HEAD")

        m["run"] = self.real_run
        lock, index = dest / ".git/index.lock", dest / ".git/index"
        (dest / "extra").write_text("staged by somebody")
        def put(body, age=900):
            lock.write_bytes(body)
            os.utime(lock, (time.time() - age,) * 2)
        def stays(why):
            before = lock.read_bytes()
            self.assertEqual(m["clear_stale_index_lock"](dest), why)
            self.assertEqual(lock.read_bytes(), before)
        same = index.read_bytes()
        local(dest, "add", "extra")
        more = index.read_bytes()
        index.write_bytes(same)
        self.assertNotEqual(same, more)

        for body in (b"", same):
            put(body, age=300)
            stays("it is new")
            put(body)
            with lock.open("rb"):
                stays("a process holds it")
            # Its editor is open: `git commit` has closed the lock, and nobody holds it.
            editor = subprocess.Popen(["git", "-C", str(dest), "-c", "alias.wait=!sleep 60", "wait"], start_new_session=True)
            try:
                deadline = time.time() + 5
                while not m["git_at_work"](dest) and time.time() < deadline:
                    time.sleep(0.02)
                stays("git is at work here")
            finally:
                os.killpg(editor.pid, 9)
                editor.wait()
        for left in (more, more[:-30], same[:40]):  # git reads a cut-off file as far as it goes
            put(left)
            stays("its entries are not those of the index")
        put(b"active")
        stays("it cannot be read")

        def route(path, *args):
            return m["REPO"] if args[0] == "remote" else local(path, *args)
        m["git"] = route
        put(more)
        (dest / "extra").unlink()
        with self.assertRaisesRegex(m["Hold"], "index.lock stays: its entries are not"):
            m["advance"](dest, ["siso"])
        kept = lambda: sorted((m["STATE"] / "backups").glob("*.index.lock.*"))
        self.assertEqual(kept(), [])

        # A full one that adds nothing is moved, whole, and the checkout goes on. So is an empty one.
        put(same)
        self.assertEqual(m["advance"](dest, ["siso"]), new)
        self.assertFalse(lock.exists())
        self.assertEqual([k.read_bytes() for k in kept()], [same])
        self.assertEqual((dest / "file").read_text(), "v2")
        put(b"")
        self.assertEqual(m["clear_stale_index_lock"](dest), "")
        self.assertFalse(lock.exists())
        self.assertEqual(len(kept()), 2)

    def test_an_error_that_stands_for_30_minutes_is_told_once(self):
        m, sent, down = self.m, [], [False]
        start = datetime.datetime(2026, 12, 24, 15, 35, tzinfo=datetime.timezone.utc)
        def fake(*args, **_):
            if "--owner" in args:
                return "a-chat"
            if down[0]:
                raise m["Hold"]("t3 thread exit 1")
            sent.append(args)
        m["run"] = fake
        rows = {}
        def at(minutes, **errors):
            nonlocal rows
            rows = m["standing"](errors, json.loads(json.dumps(rows)), start + datetime.timedelta(minutes=minutes))
            return len(sent)
        self.assertEqual([at(0, os="lock"), at(2, os="lock"), at(30, os="lock")], [0, 0, 0])
        down[0] = True
        self.assertEqual(at(32, os="lock"), 0)
        self.assertFalse(rows["os"]["told"])
        down[0] = False
        self.assertEqual([at(34, os="lock"), at(36, os="lock"), at(300, os="lock")], [1, 1, 1])
        self.assertEqual(sent[0][:4], ("t3", "thread", "send", "a-chat"))
        self.assertIn("`os` since 2026-12-24T15:35Z", sent[0][4])
        self.assertEqual([at(302, os="other"), at(320, os="other"), at(333, os="other")], [1, 1, 2])
        self.assertEqual([at(335), at(337, os="other"), at(360, os="other")], [2, 2, 2])

    def test_a_run_carries_what_stands_and_leaves_out_what_waits(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=40)).isoformat()
        (m["STATE"] / "latest.json").write_text(json.dumps({"standing": {
            "runtime": {"error": "drift", "since": old, "told": False},
            "seats": {"error": "waiting: checks running", "since": old, "told": False}}}))
        sent = []
        def fake(*args, **_):
            if args[:3] == ("t3", "thread", "send"):
                sent.append(args)
            return "a-chat" if "--owner" in args else f"{SHA}\trefs/heads/main"
        m.update(run=fake, git=lambda *a: "", advance=Mock(return_value=SHA),
                 update_seats=Mock(side_effect=m["Hold"]("waiting: checks running")),
                 sync_runtime=Mock(side_effect=m["Hold"]("drift")))
        for _ in range(2):
            self.assertEqual(m["reconcile"](False), 1)
        report = json.loads((m["STATE"] / "latest.json").read_text())
        self.assertEqual(report["standing"], {"runtime": {"error": "drift", "since": old, "told": True}})
        self.assertEqual(len(sent), 1)

    def test_git_error_keeps_subcommand_and_last_stderr_line(self):
        real_run = runpy.run_path(str(BIN / "siso-fleet-update"))
        repo = self.home / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], check=True)
        with self.assertRaises(real_run["Hold"]) as ctx:
            real_run["git"](repo, "merge", "--ff-only", "nonexistent-ref-12345")
        msg = str(ctx.exception)
        self.assertTrue(msg.startswith("git merge exit "), msg)
        self.assertNotIn("git -C", msg)
        self.assertIn("nonexistent-ref-12345", msg)
        # Credentials inside error URLs are scrubbed.
        fake = subprocess.CompletedProcess(["git", "-C", str(repo), "fetch"], 128, "",
                                           "fatal: unable to access 'https://user:secret@example.invalid/r.git/': 403\n")
        with patch.object(real_run["subprocess"], "run", return_value=fake):
            with self.assertRaises(real_run["Hold"]) as ctx2:
                real_run["git"](repo, "fetch", "origin")
        self.assertIn("git fetch exit 128:", str(ctx2.exception))
        self.assertNotIn("secret", str(ctx2.exception))
        self.assertIn("https://<redacted>@example.invalid", str(ctx2.exception))

    def test_tf_cache_expires_and_never_masks_local_drift(self):
        m = self.m
        root = self.home / "tf"
        version = root / "versions" / SHA
        (version / "bin").mkdir(parents=True)
        (version / ".agent-install").write_text(SHA)
        (version / "bin/tf.ts").touch()
        cur = root / "current"
        cur.symlink_to(version)
        record = self.home / "check"
        m["save"](record, {"rev": SHA, "at": 100})
        with patch.object(m["time"], "time", return_value=14500):
            self.assertIsNone(m["tf_fresh"](cur, record))
        with patch.object(m["time"], "time", return_value=110):
            self.assertEqual(m["tf_fresh"](cur, record), SHA)
            (version / "bin/tf.ts").unlink()
            self.assertIsNone(m["tf_fresh"](cur, record))

    def test_main_tip_parses_advertisement(self):
        m = self.m
        self.assertEqual(m["main_tip"](f"{'1'*40}\trefs/heads/main"), "1" * 40)
        with self.assertRaises(m["Hold"]):
            m["main_tip"](f"{SHA}\trefs/heads/another")

    def test_symlink_escape(self):
        outside = self.home / "elsewhere"
        outside.mkdir()
        (self.home / "test").symlink_to(outside)
        with self.assertRaises(self.m["Hold"]):
            self.m["deploy"](self.home / "test/x", b"foo")
        self.assertFalse((outside / "x").exists())

    def test_schedules(self):
        mac = plistlib.loads(next(iter(self.m["scheduler"]("Darwin").values())))
        self.assertTrue(mac["RunAtLoad"])
        self.assertEqual(mac["StartInterval"], 1800)
        linux = self.m["scheduler"]("Linux")
        self.assertIn(b"Persistent=true", next(v for k, v in linux.items() if k.suffix == ".timer"))

    def test_no_trigger_required_and_failure_visible(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        m.update(run=Mock(return_value=f"{SHA}\trefs/heads/main"), git=lambda *a: "",
                 advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 sync_runtime=Mock(side_effect=[m["Hold"]("drift"), {}]))
        self.assertEqual(m["reconcile"](False), 1)
        self.assertFalse((m["STATE"] / "last-good.json").exists())
        self.assertEqual(m["reconcile"](False), 0)
        self.assertEqual(m["sync_runtime"].call_count, 2)
        self.assertTrue((m["STATE"] / "last-good.json").exists())

    def test_scp_origin(self):
        (self.home / ".git").touch()
        self.m["git"] = Mock(side_effect=["git@github.com:sisodias/siso.git", f"# branch.oid {SHA}\n# branch.head main"])
        self.assertEqual(self.m["checkout"](self.home, ("siso",))[0], "main")

    def test_separate_cli_upgrade_repeat_and_failure(self):
        m = self.m
        cli = self.home / ".local/bin/tf"
        cli.parent.mkdir(parents=True)
        cli.write_text("checkout")
        root = self.home / ".local/share/siso/token-factory"
        old = root / "versions" / ("a" * 40)
        old.mkdir(parents=True)
        (old / ".agent-install").write_text(old.name)
        current = root / "current"
        current.symlink_to(old)
        rt = runpy.run_path(str(BIN / "siso-runtime-sync"))
        def stage(env, rev, dry, backup):
            self.assertNotEqual(env.home, self.home)
            out = rt["tf_root"](env) / "versions" / rev
            (out / "bin").mkdir(parents=True)
            (out / "bin/tf.ts").write_text("staged")
            (out / ".agent-install").write_text(rev)
            return {"status": "promoted"}
        rt.update(tf_main_rev=lambda: SHA, sync_tf=Mock(side_effect=stage))
        with patch.object(runpy, "run_path", return_value=rt):
            for _ in range(2):
                self.assertEqual(m["independent_tf"](None, current), SHA)
            self.assertEqual(rt["sync_tf"].call_count, 1)
            rt.update(tf_main_rev=lambda: "b" * 40, sync_tf=Mock(side_effect=OSError))
            with self.assertRaises(OSError):
                m["independent_tf"](None, current)
        self.assertEqual(current.resolve().name, SHA)
        self.assertEqual(cli.read_text(), "checkout")
        self.assertTrue(old.is_dir())

    def test_wrong_origin_dirty_and_feature_held(self):
        m = self.m
        for answers in (["https://example.org/sisodias/siso.git"], [m["REPO"], " M file"],
                        [m["REPO"], f"# branch.oid {SHA}\n# branch.head feature"]):
            (self.home / ".git").touch()
            m["git"] = Mock(side_effect=answers)
            with self.assertRaises(m["Hold"]):
                m["advance"](self.home, ("siso",))

    def test_pull_mode_schedules_and_default_off(self):
        m = self.m
        mac = plistlib.loads(next(iter(self.m["scheduler"]("Darwin", True).values())))
        self.assertEqual((mac["StartInterval"], mac["ProcessType"]), (120, "Standard"))
        timer = lambda pull: next(v for k, v in m["scheduler"]("Linux", pull).items() if k.suffix == ".timer")
        self.assertIn(b"OnCalendar=*:0/2\n", timer(True))
        self.assertIn(b"OnCalendar=*-*-* *:00,30:00\nOnStartupSec=2min\n", timer(False))
        self.assertEqual(m["scheduler"]("Linux"), m["scheduler"]("Linux", False))
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        m.update(run=Mock(return_value=f"{SHA}\trefs/heads/main"), git=lambda *a: "",
                 advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 sync_runtime=Mock(return_value={}))
        audit = m["OS"] / "bin/t3-fleet-audit"
        audit.parent.mkdir(parents=True)
        audit.write_text("print('invalid output')")
        m["git"] = lambda _, cmd, *args: SHA if cmd in ("hash-object", "rev-parse") else ""
        self.assertEqual(m["reconcile"](False, False, None), 0)
        self.assertEqual(json.loads((m["STATE"] / "latest.json").read_text())["t3"], {"visibility": "unverified"})
        self.assertEqual((m["update_seats"].call_count, m["sync_runtime"].call_count), (1, 1))
        self.assertFalse((m["STATE"] / "probe.json").exists())

    def test_probe_skips_unchanged_and_runs_on_change(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        tip = [f"{SHA}\trefs/heads/main"]
        m.update(run=lambda *a, **k: tip[0], git=lambda *a: "os-tip" if "ls-remote" in a else "",
                 advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 sync_runtime=Mock(return_value={}), reschedule=Mock(return_value=False))
        self.assertEqual(m["reconcile"](False, True, None), 0)
        self.assertEqual((m["update_seats"].call_count, m["sync_runtime"].call_count), (1, 1))
        self.assertEqual(m["reconcile"](False, True, None), 0)
        self.assertEqual((m["update_seats"].call_count, m["sync_runtime"].call_count), (1, 1))
        tip[0] = f"{'1' * 40}\trefs/heads/main"
        self.assertEqual(m["reconcile"](False, True, None), 0)
        self.assertEqual(m["update_seats"].call_count, 2)

    def test_profile_step_runs_on_each_full_run_with_a_disk_profile_and_a_failure_never_stops_the_run(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        files = Mock(side_effect=[json.dumps({"profile_files": [{"file": "a.plist", "status": "written"}]}), m["Hold"]("exit 1")])
        m.update(run=lambda *a, **k: files(*a) if "files" in a else f"{SHA}\trefs/heads/main", git=lambda *a: "",
                 advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 sync_runtime=Mock(return_value={}), reschedule=Mock(return_value=False))
        for profile, rc, step, errors in ((None, 0, None, {}), ("mac-server", 0, {"a.plist": "written"}, {}),
                                          ("mac-server", 1, None, {"profile": "exit 1"})):
            (m["STATE"] / "probe.json").unlink(missing_ok=True)
            self.assertEqual(m["reconcile"](False, True, profile), rc)
            report = json.loads((m["STATE"] / "latest.json").read_text())
            self.assertEqual((report.get("profile"), report["errors"]), (step, errors))
        self.assertEqual(files.call_args.args[1:], (str(m["OS"] / "bin/siso-resource-deploy"), "files", "--profile", "mac-server"))
        self.assertEqual((m["update_seats"].call_count, m["sync_runtime"].call_count), (3, 3))

    def test_a_cancelled_run_is_red_only_when_that_check_never_passed_here(self):
        ok, stop, bad = ["ci", "success"], ["ci", "cancelled"], ["ci", "failure"]
        for runs, held in (([ok, stop], None), ([stop, ok], None), ([stop], "red: ci"), ([ok, bad], "red: ci"),
                           ([["lint", "success"], stop], "red: ci"),
                           ([ok, ["revert", "skipped"], ["revert", "cancelled"]], None),
                           ([ok, ["revert", "skipped"], ["revert", "failure"]], "red: revert")):
            self.m["run"] = Mock(return_value=json.dumps(runs))
            try:
                self.assertEqual((self.m["gate"]("sisodias/siso", SHA), held), (None, None), runs)
            except self.m["Hold"] as exc:
                self.assertEqual(str(exc), held, runs)

    def test_a_merge_of_a_branch_that_passed_does_not_wait_for_mains_own_run(self):
        m, base, branch = self.m, "a" * 40, "b" * 40
        merged, moved = ["T", [base, "old"], [branch, "T"]], ["T", [base, "old"], [branch, "U"]]
        ok, going, bad, skip = ["ci", "success"], ["ci", None], ["ci", "failure"], ["lint", "skipped"]
        wait, none = "waiting: checks running", "waiting: no checks yet"
        for why, here, commit, there, before, held in (
                ("same files, passed", [going], merged, [ok], [bad], None),
                ("main moved and is fine", [going], moved, [ok], [ok], None),
                ("main moved and is still running", [going], moved, [ok], [going], None),
                ("main moved and is red", [going], moved, [ok], [bad], wait),
                ("not a merge", [going], ["T", [branch, "T"]], [ok], [ok], wait),
                ("the branch never passed", [going], merged, [bad], [ok], wait),
                ("passed once and failed once", [going], merged, [ok, bad], [ok], wait),
                ("main runs a check the branch never had", [going, ["deploy", None]], merged, [ok], [ok], wait),
                ("still running on both", [going], merged, [going], [ok], wait),
                ("red on main wins", [bad, ["lint", None]], merged, [["lint", "success"]], [ok], "red: ci"),
                ("GitHub does not answer", [going], None, [ok], [ok], wait),
                ("main's run has not started", [], merged, [ok, skip], [ok], None),
                ("not started, and a branch check is not done", [], merged, [ok, ["lint", None]], [ok], none),
                ("not started, and the branch failed one", [], merged, [["lint", "success"], bad], [ok], none),
                ("not started, and the branch had only skips", [], merged, [skip], [ok], none),
                ("not started, and the branch had no checks", [], merged, [], [ok], none)):
            def run(*a, **k):
                if a[2] == "graphql":
                    if commit is None:
                        raise m["Hold"]("exit 1")
                    return json.dumps(commit)
                if "/check-runs" not in a[2]:
                    return datetime.datetime.now(datetime.timezone.utc).isoformat()
                return json.dumps({SHA: here, branch: there, base: before}[a[2].split("/")[4]])
            m["run"] = run
            with self.subTest(why):
                try:
                    self.assertEqual((m["gate"]("sisodias/siso", SHA), held), (None, None))
                except m["Hold"] as exc:
                    self.assertEqual(str(exc), held)

    def test_a_run_that_waits_its_turn_is_not_a_commit_without_checks(self):
        m, unstarted = self.m, "waiting: checks have not started"
        for why, runs, held in (("no workflow at all", [], None), ("its run waits for the one before it", [None], unstarted),
                                ("cancelled before it began", ["cancelled"], unstarted),
                                ("one had nothing to do, one waits", ["skipped", None], unstarted),
                                ("nothing to do", ["skipped"], None)):
            def run(*a, **k):
                if a[2] == "graphql":  # not a merge
                    return '["T"]'
                return json.dumps(runs) if "/actions/runs" in a[2] else "[]" if "/check-runs" in a[2] else "2020-01-01T00:00:00Z"
            m["run"] = run
            with self.subTest(why):
                try:
                    self.assertEqual((m["gate"]("sisodias/siso", SHA), held), (None, None))
                except m["Hold"] as exc:
                    self.assertEqual(str(exc), held)

    def test_projects_fast_forward_clean_siso_main_checkouts_only(self):
        m, h = self.m, self.home
        sh = lambda *a, cwd=h: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True,
                                              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()
        urls = {"siso-x": "git@github.com:sisodias/siso-x.git", "siso-dirty": "https://github.com/siso-os/siso-dirty",
                "siso-off": "git@github.com:sisodias/siso-off.git", "acme-web": "git@github.com:acme/acme-web.git",
                "siso-os": "git@github.com:sisodias/siso-omarchy.git", "siso-red": "git@github.com:sisodias/siso-red",
                "siso-run": "git@github.com:sisodias/siso-run", "siso-new": "git@github.com:sisodias/siso-new",
                "siso-noci": "git@github.com:sisodias/siso-noci", "siso-div": "git@github.com:sisodias/siso-div",
                "siso-rw": "git@github.com:sisodias/siso-rw"}
        checks = {"siso-x": '[["ci","success"],["lint","skipped"]]', "siso-red": '[["ci","failure"],["lint",null]]',
                  "siso-run": '[["ci","success"],["lint",null]]', "siso-new": "[]", "siso-noci": "[]",
                  "siso-div": '[["ci","success"]]', "siso-rw": '[["ci","success"]]'}
        made = {"siso-new": "2999-01-01T00:00:00Z", "siso-noci": "2020-01-01T00:00:00Z"}
        sh("git", "init", "-q", "-b", "main", "seed")
        sh("git", "commit", "-q", "--allow-empty", "-m", "one", cwd=h / "seed")
        sh("git", "clone", "-q", "--bare", "seed", "origin.git")
        for name in urls:
            sh("git", "clone", "-q", "origin.git", f"Projects/{name}")
        sh("git", "-C", "seed", "commit", "-q", "--allow-empty", "-m", "two")
        sh("git", "-C", "seed", "push", "-q", str(h / "origin.git"), "main")
        new = sh("git", "-C", "seed", "rev-parse", "HEAD")
        (h / "Projects/siso-dirty/f").write_text("x")
        sh("git", "-C", "Projects/siso-dirty", "add", "f")
        sh("git", "-C", "Projects/siso-off", "switch", "-q", "-c", "feature")
        sh("git", "-C", "Projects/siso-div", "commit", "-q", "--allow-empty", "-m", "local only")
        sh("git", "init", "-q", "--bare", "-b", "main", "rewritten.git")
        sh("git", "init", "-q", "-b", "main", "fresh")
        sh("git", "-C", "fresh", "commit", "-q", "--allow-empty", "-m", "new root")
        sh("git", "-C", "fresh", "push", "-q", str(h / "rewritten.git"), "main")
        sh("git", "-C", "Projects/siso-rw", "remote", "set-url", "origin", str(h / "rewritten.git"))
        rewritten = sh("git", "-C", "fresh", "rev-parse", "HEAD")
        real = runpy.run_path(str(BIN / "siso-fleet-update"))["run"]
        real.__globals__["Hold"] = m["Hold"]
        def run(*a, **k):
            if a[0] == "gh":
                if a[2] == "graphql":  # none of these commits is a merge
                    return '["T"]'
                if "/actions/runs?head_sha=" in a[2]:  # siso-noci has no workflow
                    return "[]"
                repo, sha = a[2].split("/")[2], a[2].split("/")[4].split("?")[0]
                self.assertIn(sha, (new, rewritten))
                return checks[repo] if "check-runs" in a[2] else made[repo]
            return urls[Path(a[2]).name] if a[3:5] == ("remote", "get-url") else real(*a, **k)
        m["run"] = run
        found = m["projects"]()
        self.assertEqual(sorted(name for _, name, _ in found.values()),
                         ["siso-os/siso-dirty", "sisodias/siso-div", "sisodias/siso-new", "sisodias/siso-noci",
                          "sisodias/siso-off", "sisodias/siso-red", "sisodias/siso-run", "sisodias/siso-rw",
                          "sisodias/siso-x"])
        self.assertEqual(m["advance_projects"](found),
                         {"siso-dirty": "tracked changes", "siso-off": "not on main", "siso-x": new[:12],
                          "siso-red": "red: ci", "siso-run": "waiting: checks running",
                          "siso-new": "waiting: no checks yet", "siso-noci": new[:12],
                          "siso-div": "diverged", "siso-rw": "remote rewritten"})
        self.assertEqual(sh("git", "-C", "Projects/siso-x", "rev-parse", "HEAD"), new)
        self.assertNotEqual(sh("git", "-C", "Projects/siso-red", "rev-parse", "HEAD"), new)
        checks["siso-x"] = "gh fails if asked again"
        self.assertEqual(m["advance_projects"](found)["siso-x"], new[:12])

    def test_a_running_or_red_tip_still_lets_a_machine_reach_the_newest_commit_that_passed(self):
        m, h = self.m, self.home
        sh = lambda *a, cwd=h: subprocess.run(a, cwd=cwd, check=True, capture_output=True, text=True,
                                              env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
                                                   "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}).stdout.strip()
        sh("git", "init", "-q", "-b", "main", "seed")
        shas = []
        for n in range(6):
            sh("git", "commit", "-q", "--allow-empty", "-m", str(n), cwd=h / "seed")
            shas.append(sh("git", "rev-parse", "HEAD", cwd=h / "seed"))
        start, green, cancelled, untested, running, tip = shas
        sh("git", "clone", "-q", "--bare", "seed", "origin.git")
        path = h / "Projects/siso"
        sh("git", "clone", "-q", "origin.git", str(path))
        real = runpy.run_path(str(BIN / "siso-fleet-update"))["run"]
        real.__globals__["Hold"] = m["Hold"]
        runs = [[tip, None], [running, "success"], [running, None], [cancelled, "success"], [cancelled, "cancelled"],
                [green, "success"], [green, "skipped"], [start, "success"]]
        asked = []
        def run(*a, **k):
            if a[0] != "gh":
                return "git@github.com:sisodias/siso.git" if a[3:5] == ("remote", "get-url") else real(*a, **k)
            asked.append(a[2])
            if a[2] == "graphql":  # nor these
                return '["T"]'
            return json.dumps(runs) if "/actions/runs" in a[2] else checks
        m["run"] = run
        rows = f"{tip}\trefs/heads/main"
        at = lambda: sh("git", "rev-parse", "HEAD", cwd=path)
        for checks, why in (('[["ci",null]]', "waiting: checks running"), ('[["ci","failure"]]', "red: ci")):
            sh("git", "reset", "-q", "--hard", start, cwd=path)
            behind = {}
            with self.assertRaisesRegex(m["Hold"], why):  # without `behind`, only the tip will do
                m["advance"](path, ("siso",), advertised=rows, gated="sisodias/siso")
            self.assertEqual(at(), start)
            self.assertEqual(m["advance"](path, ("siso",), advertised=rows, gated="sisodias/siso", behind=behind), green)
            self.assertEqual((at(), behind), (green, {"sisodias/siso": why}))
            with self.assertRaisesRegex(m["Hold"], why):  # nothing newer has passed: stay, never go back
                m["advance"](path, ("siso",), advertised=rows, gated="sisodias/siso", behind={})
            self.assertEqual(at(), green)
        checks, asked[:] = '[["ci","success"]]', []
        self.assertEqual(m["advance"](path, ("siso",), advertised=rows, gated="sisodias/siso", behind={}), tip)
        self.assertEqual(len(asked), 1)

    def test_a_machine_that_stopped_short_of_the_tip_says_so_and_looks_again(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        for why, rc in (("waiting: checks running", 0), ("red: ci", 1)):
            (m["STATE"] / "probe.json").unlink(missing_ok=True)
            def advance(*a, behind, why=why, **k):
                behind["sisodias/siso-omarchy"] = why
                return SHA
            m.update(run=lambda *a, **k: f"{SHA}\trefs/heads/main", git=lambda *a: "", advance=advance,
                     update_seats=Mock(return_value="ok"), sync_runtime=Mock(return_value={}),
                     reschedule=Mock(return_value=False))
            self.assertEqual(m["reconcile"](False, True), rc)
            report = json.loads((m["STATE"] / "latest.json").read_text())
            self.assertEqual((report["os"], report["errors"], report["ok"]), (SHA, {"os": why}, not rc))
            m["sync_runtime"].assert_called_once()
            self.assertEqual((m["STATE"] / "probe.json").exists(), bool(rc))

    def test_pull_runner_rewrites_and_reloads_a_stale_schedule_once(self):
        m = self.m
        for system, reload in (("Darwin", "launchctl bootout"), ("Linux", "daemon-reload")):
            m["platform"] = Mock(system=Mock(return_value=system))
            units = m["scheduler"](system, True)
            for path in units:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"installed by an older runner")
            m["run"] = Mock(return_value="")
            self.assertTrue(m["reschedule"]())
            self.assertEqual({p: p.read_bytes() for p in units}, units)
            calls = " ".join(" ".join(c.args) for c in m["run"].call_args_list)
            self.assertIn(reload, calls)
            if system == "Darwin":
                self.assertEqual(m["run"].call_args.kwargs, {"detach": True})
                self.assertIn(str(os.getpid()), m["run"].call_args.args)
            m["run"].reset_mock()
            self.assertFalse(m["reschedule"]())
            m["run"].assert_not_called()

    def test_the_os_tree_waits_for_its_checks_without_failing_the_run(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        advance = Mock(side_effect=m["Hold"]("waiting: checks running"))
        m.update(run=lambda *a, **k: f"{SHA}\trefs/heads/main", git=lambda *a: "os-tip" if "ls-remote" in a else "",
                 advance=advance, update_seats=Mock(return_value="ok"), sync_runtime=Mock())
        self.assertEqual(m["reconcile"](False, True), 0)
        self.assertEqual(advance.call_args.kwargs["gated"], "sisodias/siso-omarchy")
        report = json.loads((m["STATE"] / "latest.json").read_text())
        self.assertEqual((report["errors"]["os"], report["ok"]), ("waiting: checks running", True))
        m["sync_runtime"].assert_not_called()
        self.assertFalse((m["STATE"] / "probe.json").exists())

    def test_outcome_receipt_schema_tamper_detection_and_waiting_status(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        m.update(run=Mock(return_value=f"{SHA}\trefs/heads/main"), git=lambda *a: "",
                 advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 sync_runtime=Mock(return_value={}))
        self.assertEqual(m["reconcile"](False), 0)
        latest = json.loads((m["STATE"] / "latest.json").read_text())
        receipt = latest["outcome_receipt"]
        self.assertEqual(receipt["schema"], "siso-fleet-outcome-receipt/1")
        self.assertEqual(receipt["status"], "ok")
        self.assertEqual(m["verify_outcome_receipt"](receipt), (True, "ok"))
        tampered = {**receipt, "status": "failed"}
        self.assertFalse(m["verify_outcome_receipt"](tampered)[0])
        waiting = m["build_outcome_receipt"](
            {"role": "consumer", "ok": True, "errors": {"os": "waiting: checks running"},
             "t3": {"turns": {"status": "attention", "counts": {"zombie_unclosed": 1}}}},
            waiting=("os",),
        )
        self.assertEqual(waiting["status"], "waiting")
        self.assertEqual(waiting["checks"]["os"]["status"], "waiting")
        self.assertEqual(waiting["turn_health"]["counts"]["zombie_unclosed"], 1)
        self.assertEqual(m["verify_outcome_receipt"](waiting), (True, "ok"))

    def test_verify_receipt_cli(self):
        m = self.m
        receipt = m["build_outcome_receipt"]({"role": "consumer", "ok": True, "errors": {}})
        path = self.home / "latest.json"
        path.write_text(json.dumps({"ok": True, "outcome_receipt": receipt}))
        r_ok = subprocess.run(["python3", str(BIN / "siso-fleet-update"), "verify-receipt", str(path)],
                              capture_output=True, text=True)
        self.assertEqual(r_ok.returncode, 0, r_ok.stdout + r_ok.stderr)
        self.assertTrue(json.loads(r_ok.stdout)["ok"])
        path.write_text(json.dumps({"ok": True, "outcome_receipt": {**receipt, "ok": False}}))
        r_bad = subprocess.run(["python3", str(BIN / "siso-fleet-update"), "verify-receipt", str(path)],
                               capture_output=True, text=True)
        self.assertEqual(r_bad.returncode, 1)
        self.assertFalse(json.loads(r_bad.stdout)["ok"])

    def test_audit_turns_timeout_preserves_visibility_and_updater_nightly(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        audit = m["OS"] / "bin/t3-fleet-audit"
        audit.parent.mkdir(parents=True)
        audit.write_text("print('{}')")
        m.update(
            run=Mock(return_value=f"{SHA}\trefs/heads/main"),
            git=lambda _, cmd, *args: SHA if cmd in ("hash-object", "rev-parse") else "",
            advance=Mock(return_value=SHA),
            update_seats=Mock(return_value="ok"),
            sync_runtime=Mock(return_value={}),
        )
        base_doc = {
            "version": "0.1.17-nightly.20261218.6431",
            "visibility": "compatible",
            "updater": "patch_broke",
            "updater_nightly": {
                "outcome": "patch_broke",
                "offered": "0.1.18-nightly.20261220.6533",
                "nightly": "v0.1.18-nightly.20261220.6533",
                "active": "0.1.17-nightly.20261218.6431",
                "applies_to_active": False,
                "finished": "2026-12-20T18:46:31Z",
            },
        }
        calls = []

        def fake_check_output(cmd, timeout=None, stderr=None):
            calls.append((cmd, timeout))
            if "--turns" in cmd:
                raise subprocess.TimeoutExpired(cmd, timeout)
            return json.dumps(base_doc).encode()

        with patch.object(m["subprocess"], "check_output", side_effect=fake_check_output):
            self.assertEqual(m["reconcile"](False), 0)
        self.assertEqual(len(calls), 2)
        self.assertIn("-I", calls[0][0])
        self.assertIn("--turns", calls[0][0])
        self.assertEqual(calls[0][1], 15)
        self.assertIn("-I", calls[1][0])
        self.assertNotIn("--turns", calls[1][0])
        latest = json.loads((m["STATE"] / "latest.json").read_text())
        self.assertEqual(latest["t3"]["visibility"], "compatible")
        self.assertEqual(latest["t3"]["version"], "0.1.17-nightly.20261218.6431")
        self.assertFalse(latest["t3"]["updater_nightly"]["applies_to_active"])
        self.assertEqual(latest["t3"]["turns"]["status"], "timeout")
        receipt = latest["outcome_receipt"]
        self.assertEqual(receipt["schema"], "siso-fleet-outcome-receipt/1")
        self.assertEqual(receipt["turn_health"], {"status": "timeout", "counts": {}})
        self.assertEqual(m["verify_outcome_receipt"](receipt), (True, "ok"))

    def test_a_command_that_left_the_repository_takes_its_link_with_it(self):
        m, bin_dir = self.m, self.home / ".local/bin"
        real, link_path = self.home / "worktrees/main", self.home / "Projects/siso-os"
        (real / "bin").mkdir(parents=True)
        bin_dir.mkdir(parents=True)
        link_path.parent.mkdir(parents=True)
        link_path.symlink_to(real)
        (real / "bin/kept").write_text("x")
        for name, target in {"kept": link_path / "bin/kept", "left": link_path / "bin/left", "left-too": real / "bin/left-too",
                             "not-checked-out": real / "bin/sparse", "somebody-elses": self.home / "other/tool"}.items():
            (bin_dir / name).symlink_to(target)
        (bin_dir / "a-file").write_text("x")
        m["git"] = Mock(side_effect=lambda path, *a: a[-1] if a[-1] == "bin/sparse" else "")
        self.assertEqual({"left", "left-too"}, set(m["drop_dead_links"]([link_path])))
        self.assertEqual({"kept", "not-checked-out", "somebody-elses", "a-file"}, {p.name for p in bin_dir.iterdir()})
        self.assertEqual(2, len((m["STATE"] / "dropped-links.tsv").read_text().splitlines()))
        self.assertEqual({}, m["drop_dead_links"]([link_path]))

    def test_the_installed_guard_follows_the_newest_release_and_is_never_installed_from_here(self):
        m, version = self.m, self.home / ".local/share/siso-bedrock/guard/VERSION"
        (self.home / "Projects/siso-ecosystem/.git").mkdir(parents=True)
        m["git"] = Mock(side_effect=lambda path, *a: "v3.20.0" if a[0] == "describe" else "")
        m["run"] = Mock(side_effect=lambda *a: version.write_text("3.20.0\n"))
        self.assertEqual(m["renew_guard"](), "not installed")
        m["git"].assert_not_called()
        version.parent.mkdir(parents=True)
        version.write_text("3.19.0\n")
        self.assertEqual(m["renew_guard"](), "3.20.0")
        self.assertEqual(m["run"].call_args.args[2:], ("deliver", "--machine"))
        self.assertEqual((m["renew_guard"](), m["run"].call_count), ("3.20.0", 1))  # current: nothing to run

    def test_git_is_told_to_name_the_copies_of_a_mended_fault_unless_somebody_turned_it_off(self):
        m, source, said = self.m, self.home / "Projects/siso", {"version": "git version 2.56.1", "enabled": ""}
        m["run"] = Mock(side_effect=lambda *a, **k: said["version"] if a[1] == "version" else said["enabled"] if a[1] == "config" else "")
        self.assertEqual((m["copies_note"](None), m["copies_note"](source)), ("not here", "not here"))
        (source / "bin").mkdir(parents=True)
        (source / "bin/siso_copies.py").touch()
        (self.home / ".local/bin").mkdir(parents=True)
        (self.home / ".local/bin/siso").touch()
        self.assertEqual(m["copies_note"](source), "on")
        self.assertEqual(m["run"].call_args.args[1:], (str(source / "bin/siso_copies.py"), "--on"))
        for change, answer in (({"enabled": "false"}, "off"), ({"version": "git version 2.39.5 (Apple Git-154)"}, "git too old")):
            said.update(change)
            m["run"].reset_mock()
            self.assertEqual(m["copies_note"](source), answer)
            self.assertNotIn("--on", [arg for call in m["run"].call_args_list for arg in call.args])

    @patch.dict(os.environ, SISO_OVERLAY="0")
    def test_the_mini_joins_the_prompt_records_once_a_day_and_a_sleeping_machine_is_no_fault(self):
        m, record = self.m, self.m["STATE"] / "prompts-sync.json"
        self.assertEqual(m["prompts_sync"]("mac-client-local-only"), "the Mini does this")
        m["run"] = Mock(side_effect=["not json", json.dumps({"ok": False, "steps": [], "sources": {
            "worker": {"ok": True}, "laptop": {"ok": False, "error": "no route"}}})])
        self.assertEqual(m["prompts_sync"]("mac-server"), "no answer: JSONDecodeError")
        record.unlink()
        self.assertEqual([m["prompts_sync"]("mac-server") for _ in range(2)], ["laptop: no route"] * 2)
        self.assertEqual(m["run"].call_count, 2)  # the hour is not over
        record.write_text(json.dumps({**json.loads(record.read_text()), "at": 0}))
        m["run"] = Mock(return_value='{"ok": true, "steps": [], "sources": {}}')
        self.assertEqual([m["prompts_sync"]("mac-server") for _ in range(2)], ["every machine"] * 2)
        self.assertEqual(m["run"].call_count, 1)
        self.assertEqual(m["run"].call_args.args[1:], (str(m["OS"] / "bin/siso-prompts-sync"), "--hosts", "worker,laptop", "--push", "--json"))
        file = self.home / "overlay/factory/overlay/bin-siso-fleet-update.json"
        file.parent.mkdir(parents=True)
        file.write_text('{"prompt_hosts": ["acme"]}')
        record.unlink()
        with patch.dict(os.environ, SISO_OVERLAY=str(self.home / "overlay")):
            m["prompts_sync"]("mac-server")
        self.assertEqual(m["run"].call_args.args[2:4], ("--hosts", "acme"))

    def test_the_folder_agents_run_from_moves_before_anything_slower(self):
        m, order = self.m, []
        live = self.home / ".local/share/siso-os-live"
        (live / ".git").mkdir(parents=True)
        audit = m["OS"] / "bin/t3-fleet-audit"
        audit.parent.mkdir(parents=True)
        audit.write_text("print('{}')")
        step = lambda name, result: lambda *a, **k: (order.append(name), result)[1]
        m.update(run=Mock(return_value=f"{SHA}\trefs/heads/main"),
                 git=lambda _, cmd, *args: SHA if cmd in ("hash-object", "rev-parse") else "",
                 advance=lambda path, *a, **k: (order.append(path.name), SHA)[1], reschedule=Mock(return_value="ok"),
                 update_seats=step("seats", "ok"), sync_runtime=step("runtime", {}),
                 projects=lambda: {"p": (self.home, "siso-ecosystem", SHA)}, advance_projects=step("projects", {}))
        with patch.object(m["subprocess"], "check_output", side_effect=step("t3", b"{}")):
            m["reconcile"](False, True)
        self.assertEqual(order, ["siso-os", "siso-os-live", "seats", "runtime", "projects", "t3"])

    def test_reconcile_runs_seats_other_jobs_and_deploys_disk_os_on_tree_change(self):
        m = self.m
        m["APP"].mkdir(parents=True)
        (m["APP"] / "run").write_text("test")
        kit_bin = m["OS"] / "kit/bin/siso-seats"
        kit_bin.parent.mkdir(parents=True)
        kit_bin.write_text("#!/bin/sh\nexit 0\n")
        kit_bin.chmod(0o755)
        (self.home / ".siso/kit/releases/r1").mkdir(parents=True)
        (self.home / ".siso/kit/current").symlink_to(self.home / ".siso/kit/releases/r1")
        siso_co = m["WT"] / "siso/main"
        (siso_co / ".git").mkdir(parents=True)
        (siso_co / "agents/harness/disk-os").mkdir(parents=True)
        calls = []
        tree_id = ["1" * 40]

        def fake_run(*a, **k):
            calls.append(a)
            if any("siso-stack" in str(x) for x in a):
                raise AssertionError(f"must never call siso-stack: {a}")
            if "ls-remote" in a:
                return f"{SHA}\trefs/heads/main"
            if "siso-resource-deploy" in str(a[1] if len(a) > 1 else "") and "files" in a:
                return '{"profile_files": []}'
            if "siso-resource-deploy" in str(a[1] if len(a) > 1 else "") and "verify" in a:
                return '{"status": "ok"}'
            return "updated ok"

        def fake_git(path, *a):
            if a[:2] == ("rev-parse", "HEAD:agents/harness/disk-os"):
                return tree_id[0]
            return ""

        sync_runtime = Mock(return_value={"changed": 0})
        m.update(run=fake_run, git=fake_git, advance=Mock(return_value=SHA), reschedule=Mock(return_value="ok"),
                 projects=lambda: {}, sync_runtime=sync_runtime)

        # First run: calls siso-seats update, sync_runtime, deploys Disk OS for tree_id[0]
        self.assertEqual(m["reconcile"](False, True, "mac-client-local-only"), 0)
        self.assertTrue(any("siso-seats" in str(x) and "update" in c for c in calls for x in c))
        self.assertEqual(sync_runtime.call_count, 1)
        disk_deploys = [c for c in calls if any("siso-resource-deploy" in str(x) for x in c) and "deploy" in c]
        self.assertEqual(len(disk_deploys), 1)
        self.assertIn(str(siso_co / "agents/harness/disk-os"), disk_deploys[0])

        # Second run with same disk-os git tree id: skips Disk OS deploy
        (self.home / ".local/share/siso-disk").mkdir(parents=True, exist_ok=True)
        (m["STATE"] / "probe.json").unlink(missing_ok=True)
        calls.clear()
        self.assertEqual(m["reconcile"](False, True, "mac-client-local-only"), 0)
        disk_deploys2 = [c for c in calls if any("siso-resource-deploy" in str(x) for x in c) and "deploy" in c]
        self.assertEqual(len(disk_deploys2), 0, "must skip Disk OS deploy when tree id unchanged")

        # Third run when disk-os git tree id changes: redeploys Disk OS
        tree_id[0] = "2" * 40
        (m["STATE"] / "probe.json").unlink(missing_ok=True)
        calls.clear()
        self.assertEqual(m["reconcile"](False, True, "mac-client-local-only"), 0)
        disk_deploys3 = [c for c in calls if any("siso-resource-deploy" in str(x) for x in c) and "deploy" in c]
        self.assertEqual(len(disk_deploys3), 1)


class DiskOsSource(unittest.TestCase):
    """Real repositories and the real manifest; only GitHub and the installing `deploy` and `verify` calls are stood in for."""
    HOUSE = '{"save_never": ["github.com/acme/"]}\n'
    PROFILE = "mac-client-local-only"

    def setUp(self):
        FleetUpdate.setUp(self)
        self.deploys, self.checks = [], {}
        self.deployer = runpy.run_path(str(BIN / "siso-resource-deploy"))
        self.disk, self.tasks = (self.home / "Projects" / n for n in ("siso-disk-os", "siso-task-os"))
        self.siso = self.m["WT"] / "siso/live"
        self.m["run"] = self.route

    def sh(self, *a):
        ident = {f"GIT_{who}_{what}": "t@t" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}
        return subprocess.run(["git", *map(str, a)], cwd=self.home, check=True, capture_output=True, text=True,
                              env={**os.environ, **ident}).stdout.strip()

    def commit(self, repo, files):
        for name, text in files.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        self.sh("-C", repo, "add", ".")
        self.sh("-C", repo, "commit", "-q", "-m", "change")
        return self.sh("-C", repo, "rev-parse", "HEAD")

    def clone(self, path, files):
        """A clone at `path` and the bare repository it came from, which stands in for GitHub."""
        seed = self.home / "seeds" / path.name
        self.sh("init", "-q", "-b", "main", seed)
        self.commit(seed, files)
        self.sh("clone", "-q", "--bare", seed, f"{seed}.git")
        self.sh("-C", seed, "remote", "add", "origin", f"{seed}.git")
        self.sh("clone", "-q", f"{seed}.git", path)
        return seed

    def public(self):
        return self.clone(self.disk, {"bin/siso-disk": "public 1\n", "disk_os/house.py": "engine\n"})

    def monorepo(self, house=HOUSE):
        files = {"agents/harness/disk-os/bin/siso-disk": "monorepo\n"}
        self.clone(self.siso, {**files, **({"agents/harness/disk-os/house.json": house} if house else {})})

    def route(self, *a, **k):
        if a[0] == "gh":
            return self.checks[a[2].split("/")[2]]
        if a[0] == "git" and a[3:5] == ("remote", "get-url"):
            return f"https://github.com/siso-os/{Path(a[2]).name}.git"
        if "siso-resource-deploy" not in str(a[1]):
            return self.real_run(*a, **k)
        if a[2] == "manifest":
            return self.real_run(a[0], str(BIN / "siso-resource-deploy"), *a[2:], **k)
        if a[2] == "verify":
            return '{"status": "ok"}'
        self.assertEqual(a[2:5], ("deploy", "--profile", self.PROFILE))
        source = Path(a[a.index("--source") + 1])
        listed = source / "release-manifest.json"
        files = None
        if listed.is_file():
            files = self.deployer["load_manifest"](listed)["files"]
            self.assertEqual(self.deployer["verify_tree"](source, files), [])
        self.deploys.append((source, {n: (source / n).read_text() for n in files} if files else None))
        installed = self.home / ".local/share/siso-disk"
        installed.mkdir(parents=True, exist_ok=True)
        if files and "house.json" in files:
            (installed / "house.json").write_bytes((source / "house.json").read_bytes())
        return "{}"

    def deploy(self, last=None, source=None):
        report = dict(last or {})
        return self.m["deploy_disk_os"](source, self.PROFILE, dict(last or {}), report), report

    def test_the_public_clone_is_deployed_by_its_own_tree_without_any_monorepo(self):
        seed = self.public()
        tree = self.sh("-C", self.disk, "rev-parse", "HEAD^{tree}")
        said, last = self.deploy()
        self.assertEqual((said, last), ({"tree": tree[:12], "deployed": True}, {"disk_os_tree": tree}))
        self.assertEqual(self.deploys, [(self.disk, None)])
        self.assertEqual(self.deploy(last), ({"tree": tree[:12], "kept": True}, last))
        self.assertEqual(len(self.deploys), 1)
        self.commit(seed, {"bin/siso-disk": "public 2\n"})
        self.sh("-C", seed, "push", "-q", "origin", "main")
        self.sh("-C", self.disk, "pull", "-q", "--ff-only")
        said, report = self.deploy(last)
        self.assertTrue(said["deployed"])
        self.assertEqual(report["disk_os_tree"], self.sh("-C", self.disk, "rev-parse", "HEAD^{tree}"))

    def test_the_public_engine_keeps_our_own_house_file(self):
        self.public()
        self.monorepo()
        said, last = self.deploy(source=self.siso)
        self.assertTrue(said["deployed"])
        self.assertEqual(self.deploys[0][1], {"bin/siso-disk": "public 1\n", "disk_os/house.py": "engine\n",
                                              "house.json": self.HOUSE})
        self.assertFalse((self.disk / "house.json").exists(), "a private file must never enter the public clone")
        self.assertEqual(list(self.m["STATE"].glob("disk-os-*")), [])
        # The monorepo is gone, or no longer has the file: the installed one counts, and nothing changed.
        self.assertTrue(self.deploy(last)[0]["kept"])
        # A new name on the list is installed though the engine is the same.
        self.commit(self.siso, {"agents/harness/disk-os/house.json": '{"save_never": []}\n'})
        self.assertTrue(self.deploy(last, self.siso)[0]["deployed"])
        self.assertEqual(self.deploys[1][1]["house.json"], '{"save_never": []}\n')

    def test_unfinished_work_in_the_public_clone_is_never_deployed(self):
        self.public()
        with self.assertRaisesRegex(self.m["Hold"], "untracked files"):
            (self.disk / "new.py").write_text("x")
            self.deploy()
        (self.disk / "new.py").unlink()
        _, last = self.deploy()
        (self.disk / "bin/siso-disk").write_text("half done\n")
        self.assertEqual(self.deploy(last), ({"kept": True, "held": "tracked changes"}, last))
        self.commit(self.disk, {})
        self.assertEqual(self.deploy(last), ({"kept": True, "held": "commits that origin does not have"}, last))
        self.sh("-C", self.disk, "switch", "-q", "-c", "feature")
        self.assertEqual(self.deploy(last), ({"kept": True, "held": "not on main"}, last))
        self.assertEqual(len(self.deploys), 1)

    def test_a_machine_without_the_public_clone_deploys_from_the_monorepo(self):
        self.monorepo()
        tree = self.sh("-C", self.siso, "rev-parse", "HEAD:agents/harness/disk-os")
        said, last = self.deploy(source=self.siso)
        self.assertEqual((said, last), ({"tree": tree[:12], "deployed": True}, {"disk_os_tree": tree}))
        self.assertEqual(self.deploys, [(self.siso / "agents/harness/disk-os", None)])
        self.assertTrue(self.deploy(last, self.siso)[0]["kept"])
        self.public()  # the clone arrives: the next run moves over to it
        self.assertTrue(self.deploy(last, self.siso)[0]["deployed"])
        self.assertEqual(self.deploys[1][1]["bin/siso-disk"], "public 1\n")

    def test_a_full_run_deploys_the_public_clone_when_there_is_no_monorepo(self):
        m = self.m
        real_git = m["git"]
        m.update(projects=lambda: {}, advance=Mock(return_value=SHA), update_seats=Mock(return_value="ok"),
                 git=lambda path, *a: real_git(path, *a) if path == self.disk else "", reschedule=Mock(return_value="ok"),
                 build_native=Mock(return_value={}), sync_runtime=Mock(return_value={}))
        route = self.route
        m["run"] = lambda *a, **k: (f"{SHA}\trefs/heads/main" if a[:2] == ("git", "ls-remote") else
                                    '{"profile_files": []}' if "files" in a else route(*a, **k))
        for with_clone in (False, True):
            if with_clone:
                self.public()
            (m["STATE"] / "probe.json").unlink(missing_ok=True)
            m["reconcile"](False, True, self.PROFILE)
            report = json.loads((m["STATE"] / "latest.json").read_text())
            self.assertNotIn("release", report["errors"])
            self.assertEqual("deployed" in report["release"], with_clone, report["release"])
        self.assertEqual(self.deploys, [(self.disk, None)])

    def test_public_clones_are_found_and_follow_green_checks_and_absent_ones_are_skipped(self):
        m = self.m
        self.sh("init", "-q", self.home / "Projects/siso-os")
        self.assertEqual(m["projects"](), {})
        green, red = '[["ci","success"]]', '[["ci","failure"]]'
        seeds = {self.disk: self.public()}
        self.assertEqual([name for _, name, _ in m["projects"]().values()], ["siso-os/siso-disk-os"])
        seeds[self.tasks] = self.clone(self.tasks, {"bin/task-os.mjs": "1\n"})
        old = self.sh("-C", self.tasks, "rev-parse", "HEAD")
        new = {}
        for path, seed in seeds.items():
            new[path] = self.commit(seed, {"README.md": "2\n"})
            self.sh("-C", seed, "push", "-q", "origin", "main")
        found = m["projects"]()
        self.assertEqual(sorted(name for _, name, _ in found.values()), ["siso-os/siso-disk-os", "siso-os/siso-task-os"])
        self.checks = {"siso-disk-os": green, "siso-task-os": red}
        m["passed_before_merge"] = lambda *a: False
        self.assertEqual(m["advance_projects"](found), {"siso-disk-os": new[self.disk][:12], "siso-task-os": "red: ci"})
        self.assertEqual(self.sh("-C", self.tasks, "rev-parse", "HEAD"), old)
        self.checks["siso-task-os"] = green
        self.assertEqual(m["advance_projects"](found)["siso-task-os"], new[self.tasks][:12])
        self.assertEqual(self.sh("-C", self.tasks, "rev-parse", "HEAD"), new[self.tasks])


if __name__ == "__main__":
    unittest.main()
