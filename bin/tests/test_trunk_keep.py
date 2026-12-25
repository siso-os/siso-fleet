#!/usr/bin/env python3
"""Unit tests for bin/trunk-keep: detached sync, ff-only branch sync, dirty/ahead/feature-branch refusal, status."""
import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parent.parent / "trunk-keep"
REPO = BIN.parent.parent


def load_runtime_sync():
    loader = importlib.machinery.SourceFileLoader("siso_runtime_sync_for_trunks", str(REPO / "bin" / "siso-runtime-sync"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-c", "maintenance.auto=false", "-C", str(cwd), *args], text=True, stderr=subprocess.PIPE).strip()


class TrunkKeepTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        temp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temp.cleanup)
        cls.template = Path(temp.name)
        origin, writer = cls.template / "origin.git", cls.template / "writer"
        subprocess.run(["git", "init", "--bare", "-q", "-b", "acme/v2", str(origin)], check=True)
        with (origin / "config").open("a") as f:
            f.write("[receive]\n\tautogc = false\n")  # its lock file would come and go while setUp copies the repo
        subprocess.run(["git", "clone", "-q", str(origin), str(writer)], check=True, capture_output=True)
        git(writer, "config", "user.email", "test@example.com")
        git(writer, "config", "user.name", "Test")
        (writer / "file.txt").write_text("v1\n")
        (writer / "apps" / "platform").mkdir(parents=True)
        (writer / "apps" / "platform" / ".keep").write_text("1\n")
        git(writer, "add", "file.txt", "apps/platform/.keep")
        git(writer, "commit", "-q", "-m", "v1")
        git(writer, "push", "-q", "-u", "origin", "acme/v2")

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.origin = self.root / "origin.git"
        self.writer = self.root / "writer"
        self.state = self.root / "state"
        self.tsv = self.root / "trunks.tsv"

        shutil.copytree(self.template, self.root, dirs_exist_ok=True)
        config = self.writer / ".git" / "config"
        config.write_text(config.read_text().replace(str(self.template), str(self.root)))  # the origin URL

    def tearDown(self):
        self.td.cleanup()

    def push_v2(self) -> str:
        (self.writer / "file.txt").write_text("v2\n")
        git(self.writer, "add", "file.txt")
        git(self.writer, "commit", "-q", "-m", "v2")
        git(self.writer, "push", "-q", "origin", "acme/v2")
        return git(self.writer, "rev-parse", "--short", "HEAD")

    def run_keep(self, *extra: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(os.environ, HOME=str(self.root), SISO_AIRTIME_STATE=str(self.root / "no-airtime.json"))
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            ["bash", str(BIN), *extra, "--config", str(self.tsv), "--state-dir", str(self.state)],
            capture_output=True, text=True, check=True, env=env,
        )

    def test_detached_checkout_advances_and_tolerates_wrangler_cache(self):
        wt = self.root / "detached"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
        git(wt, "checkout", "-q", "--detach", "HEAD")
        # Ephemeral cache dir like apps/platform/.wrangler/ must not block sync
        (wt / "apps" / "platform" / ".wrangler").mkdir(parents=True)
        (wt / "apps" / "platform" / ".wrangler" / "state.db").write_text("cache")

        v2_sha = self.push_v2()
        # Use ~/ relative path via HOME override to exercise tilde expansion
        self.tsv.write_text("acme\t~/detached\torigin\tacme/v2\n")
        env = dict(os.environ, HOME=str(self.root), SISO_AIRTIME_STATE=str(self.root / "no-airtime.json"))
        subprocess.run(
            ["bash", str(BIN), "--config", str(self.tsv), "--state-dir", str(self.state)],
            capture_output=True, text=True, check=True, env=env,
        )

        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v2_sha)
        self.assertEqual((wt / "file.txt").read_text(), "v2\n")
        state_line = (self.state / "acme").read_text().strip()
        self.assertTrue(state_line.startswith(f"OK {v2_sha} "), state_line)
        self.assertTrue(state_line.endswith(" 1"), state_line)

        st = self.run_keep("status").stdout.strip()
        self.assertIn(f"acme={v2_sha} ✓", st)
        self.assertIn("DIRTY: none", st)

    def test_on_branch_ff_only_advances_but_ahead_refuses(self):
        wt = self.root / "branch"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
        git(wt, "config", "user.email", "test@example.com")
        git(wt, "config", "user.name", "Test")
        v2_sha = self.push_v2()
        self.tsv.write_text(f"acme\t{wt}\torigin\tacme/v2\n")
        self.run_keep()
        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v2_sha)

        # Now add a local unpushed commit: trunk-keep MUST refuse
        (wt / "local.txt").write_text("local\n")
        git(wt, "add", "local.txt")
        git(wt, "commit", "-q", "-m", "local unpushed")
        local_sha = git(wt, "rev-parse", "--short", "HEAD")
        self.run_keep()
        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), local_sha)
        state_line = (self.state / "acme").read_text().strip()
        self.assertIn("DIRTY", state_line)
        self.assertIn("ahead=1", state_line)

    def test_every_fetch_disables_gc_and_maintenance(self):
        """Regression: a bare fetch on a >50-pack repo spawns `gc --auto` -> repack, which the fetch timeout kills
        mid-repack every cycle, leaking multi-GiB tmp_pack_* files. run_fetch must pass both flags, on both the
        `timeout` and the no-`timeout` path."""
        real_git = subprocess.check_output(["bash", "-c", "command -v git"], text=True).strip()
        for with_timeout in (True, False):
            with self.subTest(with_timeout=with_timeout):
                shim = self.root / ("shim-%s" % with_timeout)
                shim.mkdir()
                log = shim / "fetch.log"
                (shim / "git").write_text(
                    '#!/usr/bin/env bash\n'
                    'for a in "$@"; do if [ "$a" = fetch ]; then printf "%%s\\n" "$*" >> %s; break; fi; done\n'
                    'exec %s "$@"\n' % (log, real_git))
                (shim / "git").chmod(0o755)
                if with_timeout:
                    (shim / "timeout").write_text('#!/usr/bin/env bash\nshift\nexec "$@"\n')
                    (shim / "timeout").chmod(0o755)
                wt = self.root / ("detached-%s" % with_timeout)
                subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
                git(wt, "checkout", "-q", "--detach", "HEAD")
                # Advance origin past wt HEAD so ls-remote fast-path triggers a real git fetch.
                (self.writer / "file.txt").write_text(f"v-fetch-{with_timeout}\n")
                git(self.writer, "add", "file.txt")
                git(self.writer, "commit", "-q", "-m", f"advance-{with_timeout}")
                git(self.writer, "push", "-q", "origin", "acme/v2")
                self.tsv.write_text("t\t%s\torigin\tacme/v2\n" % wt)
                if with_timeout:
                    path = "%s:%s" % (shim, os.environ["PATH"])
                else:
                    # Same tools, minus `timeout`/`gtimeout` (Linux ships timeout in /usr/bin): symlink every other
                    # executable on PATH into one dir so trunk-keep takes its no-timeout branch.
                    tools = self.root / "tools-no-timeout"
                    tools.mkdir(exist_ok=True)
                    for d in os.environ["PATH"].split(":"):
                        if not os.path.isdir(d):
                            continue
                        for name in os.listdir(d):
                            src = os.path.join(d, name)
                            if name in ("timeout", "gtimeout", "git") or (tools / name).exists() \
                                    or not os.access(src, os.X_OK):
                                continue
                            os.symlink(src, tools / name)
                    path = "%s:%s" % (shim, tools)
                    self.assertIsNone(shutil.which("timeout", path=path), "timeout leaked in")
                subprocess.run(
                    ["bash", str(BIN), "--config", str(self.tsv), "--state-dir", str(self.state)],
                    capture_output=True, text=True, check=True,
                    env={**os.environ, "HOME": str(self.root), "PATH": path, "SISO_AIRTIME_STATE": str(self.root / "no-airtime.json")})
                lines = log.read_text().splitlines()
                self.assertTrue(lines, "trunk-keep never fetched")
                for line in lines:
                    self.assertIn("-c gc.auto=0", line)
                    self.assertIn("-c maintenance.auto=false", line)
                    self.assertIn("-c protocol.version=2", line)
                    self.assertIn("-c fetch.negotiationAlgorithm=skipping", line)
                    self.assertLess(line.index("-c gc.auto=0"), line.index(" fetch "), line)

    def test_ls_remote_fast_path_skips_fetch_when_unchanged_and_still_detects_dirty(self):
        real_git = subprocess.check_output(["bash", "-c", "command -v git"], text=True).strip()
        shim = self.root / "shim-fastpath"
        shim.mkdir()
        fetch_log = shim / "fetch.log"
        ls_log = shim / "ls_remote.log"
        (shim / "git").write_text(
            '#!/usr/bin/env bash\n'
            'for a in "$@"; do\n'
            '  if [ "$a" = fetch ]; then printf "%%s\\n" "$*" >> %s; break; fi\n'
            '  if [ "$a" = ls-remote ]; then printf "%%s\\n" "$*" >> %s; break; fi\n'
            'done\n'
            'exec %s "$@"\n' % (fetch_log, ls_log, real_git))
        (shim / "git").chmod(0o755)
        wt = self.root / "fastpath-wt"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
        git(wt, "checkout", "-q", "--detach", "HEAD")
        v1_sha = git(wt, "rev-parse", "--short", "HEAD")
        self.tsv.write_text(f"fp\t{wt}\torigin\tacme/v2\n")
        env = {"PATH": f"{shim}:{os.environ['PATH']}"}
        self.run_keep(env_extra=env)
        self.assertTrue(ls_log.exists(), "expected protocol-v2 ls-remote check")
        self.assertFalse(fetch_log.exists(), "unchanged remote SHA must skip full git fetch")
        state_line = (self.state / "fp").read_text().strip()
        self.assertTrue(state_line.startswith(f"OK {v1_sha} ") and state_line.endswith(" 0"), state_line)

        # Dirty working tree on unchanged remote SHA must still report DIRTY without fetching
        (wt / "file.txt").write_text("dirty\n")
        self.run_keep(env_extra=env)
        self.assertFalse(fetch_log.exists())
        dirty_line = (self.state / "fp").read_text().strip()
        self.assertIn("DIRTY", dirty_line)
        self.assertIn("tracked-changes", dirty_line)

    def test_airtime_yield_skips_tick_unless_forced(self):
        wt = self.root / "airtime-wt"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
        git(wt, "checkout", "-q", "--detach", "HEAD")
        v1_sha = git(wt, "rev-parse", "--short", "HEAD")
        v2_sha = self.push_v2()
        self.tsv.write_text(f"air\t{wt}\torigin\tacme/v2\n")

        air_state = self.root / "airtime-state.json"
        air_state.write_text('{"yieldToHouse": true, "congestion": "none"}\n')
        self.run_keep(env_extra={"SISO_AIRTIME_STATE": str(air_state)})
        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v1_sha, "must yield when yieldToHouse=true")
        self.assertFalse((self.state / "air").exists())

        air_state.write_text('{"yieldToHouse": false, "congestion": "air"}\n')
        self.run_keep(env_extra={"SISO_AIRTIME_STATE": str(air_state)})
        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v1_sha, "must yield when congestion=air")

        # TRUNK_KEEP_FORCE=1 overrides airtime yield
        self.run_keep(env_extra={"SISO_AIRTIME_STATE": str(air_state), "TRUNK_KEEP_FORCE": "1"})
        self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v2_sha, "TRUNK_KEEP_FORCE=1 must sync")

    def test_optional_trunk_absent_here_records_nothing_present_one_still_syncs(self):
        present = self.root / "present"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(present)], check=True)
        git(present, "checkout", "-q", "--detach", "HEAD")
        gone = self.root / "not-on-this-machine"
        self.tsv.write_text(f"opt\t{gone}\torigin\tmain\toptional\n"
                            f"req\t{gone}\torigin\tmain\n"
                            f"here\t{present}\torigin\tacme/v2\toptional\n")
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "opt").write_text("OK abc1234 1 0\n")  # left from when the path existed
        v2 = self.push_v2()
        self.run_keep()
        self.assertFalse((self.state / "opt").exists(), "an optional trunk this machine lacks records nothing")
        self.assertTrue((self.state / "req").read_text().startswith("MISSING - "), "a required one still warns")
        self.assertEqual(git(present, "rev-parse", "--short", "HEAD"), v2, "optional only changes the missing case")
        self.assertTrue((self.state / "here").read_text().startswith(f"OK {v2} "))
        st = self.run_keep("status").stdout.strip()
        self.assertNotIn("opt=", st)
        self.assertIn("req=MISSING", st)
        self.assertIn(f"here={v2}", st)

    @unittest.skipUnless((REPO / "agents" / "trunks.tsv").exists(), "private repo file absent in public export")
    def test_repo_config_keeps_the_runtime_sync_source_current_but_not_the_commit_checkout(self):
        # 13 Dec: nothing merged after fcdec5d reached PATH. runtime-sync installs from _data/worktrees/siso-os/main,
        # which never fetched, because trunks.tsv left siso-os out (meant for ~/Projects/siso-os, where agents commit).
        rows = {}
        for line in (REPO / "agents" / "trunks.tsv").read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                cols = line.split("\t")
                rows[cols[1]] = cols
        rs = load_runtime_sync()
        home = self.root / "home"
        for rel in ("SISO_Workspace/_data/worktrees/siso-os/main", ".local/share/siso-os-live", "Projects/siso-os"):
            d = home / rel
            (d / "bin").mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(d)], check=True)
            git(d, "remote", "add", "origin", "https://github.com/sisodias/siso-omarchy.git")
        picked = rs.Env(home, home / "SISO_Workspace", home / "Projects").source()["path"]
        tilde = "~/" + str(Path(picked).resolve().relative_to(home.resolve()))
        self.assertEqual(tilde, "~/SISO_Workspace/_data/worktrees/siso-os/main", "runtime-sync's first source moved")
        for path in (tilde, "~/.local/share/siso-os-live"):
            self.assertIn(path, rows, f"{path} is a source runtime-sync installs from; trunk-keep must keep it current")
            self.assertEqual(rows[path][2:5], ["origin", "main", "optional"], path)
        self.assertNotIn("~/Projects/siso-os", rows, "agents commit in ~/Projects/siso-os; it is never auto-advanced")

    @unittest.skipUnless((REPO / "agents" / "trunks.tsv").exists(), "private repo file absent in public export")
    def test_repo_config_tracks_core_siso_checkouts_as_optional(self):
        # merged == live: the checkouts that serve wg, the library, the UI kit, the agent stack and the vault are kept
        # current too, optional so a machine without one records nothing.
        rows = {}
        for line in (REPO / "agents" / "trunks.tsv").read_text().splitlines():
            if line.strip() and not line.startswith("#"):
                cols = line.split("\t")
                rows[cols[0]] = cols
        for name in ("siso-world-graph", "siso-ui-bank", "siso-agent-stack", "siso-people-graph-data",
                     "siso-bedrock-vault"):
            self.assertIn(name, rows)
            self.assertEqual(rows[name][2:5], ["origin", "main", "optional"], name)
            self.assertTrue(rows[name][1].startswith("~/") and rows[name][1].rstrip("/").endswith(("/" + name, "/main")))

    def test_dirty_tracked_an_overwritten_file_and_feature_branch_refuse(self):
        wt1 = self.root / "dirty_tracked"
        wt2 = self.root / "untracked_in_the_way"
        wt3 = self.root / "feature_branch"
        for wt in (wt1, wt2, wt3):
            subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
            git(wt, "checkout", "-q", "--detach", "HEAD")

        (wt1 / "file.txt").write_text("edited\n")
        (self.writer / "in_the_way.ts").write_text("theirs\n")
        git(self.writer, "add", "in_the_way.ts")
        (wt2 / "in_the_way.ts").write_text("mine\n")
        git(wt3, "checkout", "-q", "-b", "feat/other")

        v1_sha = git(wt1, "rev-parse", "--short", "HEAD")
        self.push_v2()
        self.tsv.write_text(
            f"t1\t{wt1}\torigin\tacme/v2\n"
            f"t2\t{wt2}\torigin\tacme/v2\n"
            f"t3\t{wt3}\torigin\tacme/v2\n"
        )
        self.run_keep()

        for name, wt, reason in (("t1", wt1, "tracked-changes"), ("t2", wt2, "checkout-refused"), ("t3", wt3, "branch=feat/other")):
            self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v1_sha)
            s = (self.state / name).read_text().strip()
            self.assertTrue(s.startswith(f"DIRTY {v1_sha} "), f"{name}: {s}")
            self.assertIn(reason, s)
        self.assertEqual((wt2 / "in_the_way.ts").read_text(), "mine\n")

    def test_extra_files_do_not_keep_a_folder_behind(self):
        for branch in ("acme/v2", None):
            wt = self.root / f"extra-{branch is None}"
            subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
            if branch is None:
                git(wt, "checkout", "-q", "--detach", "HEAD")
            (wt / "notes.md").write_text("mine\n")
            v2_sha = self.push_v2() if branch else git(self.writer, "rev-parse", "--short", "HEAD")
            self.tsv.write_text(f"x\t{wt}\torigin\tacme/v2\n")
            self.run_keep()
            self.assertEqual(git(wt, "rev-parse", "--short", "HEAD"), v2_sha)
            self.assertTrue((self.state / "x").read_text().startswith(f"OK {v2_sha} "))
            self.assertEqual((wt / "notes.md").read_text(), "mine\n")

    def test_a_branch_nobody_touched_for_a_day_goes_back_to_the_trunk_and_keeps_its_commits(self):
        wt = self.root / "parked"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(wt)], check=True)
        git(wt, "checkout", "-q", "-b", "fix/finished")
        git(wt, "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty", "-m", "only here")
        mine = git(wt, "rev-parse", "fix/finished")
        v2_sha = self.push_v2()
        self.tsv.write_text(f"p\t{wt}\torigin\tacme/v2\n")
        log = wt / ".git" / "logs" / "HEAD"

        def after(hours: int) -> str:
            then = time.time() - hours * 3600
            os.utime(log, (then, then))
            self.run_keep()
            return (self.state / "p").read_text()

        self.assertIn("branch=fix/finished", after(23))
        (wt / "file.txt").write_text("unsaved\n")
        self.assertIn("tracked-changes", after(25))
        git(wt, "checkout", "-q", "--", "file.txt")
        self.assertTrue(after(25).startswith(f"OK {v2_sha} "))
        self.assertEqual((wt / "file.txt").read_text(), "v2\n")
        self.assertEqual(git(wt, "rev-parse", "fix/finished"), mine)


if __name__ == "__main__":
    unittest.main()
