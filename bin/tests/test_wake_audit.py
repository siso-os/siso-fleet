"""bin/wake-audit on planted launchd fixtures (offline: --launchd-dir + --launchctl-file). RED on each planted fault,
GREEN on the clean twin. Never touches a real launchd, never SSHes."""
import importlib.machinery, json, os, plistlib, subprocess, tempfile, unittest

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "wake-audit")
wa = importlib.machinery.SourceFileLoader("wake_audit", BIN).load_module()

GUARDED = "#!/bin/bash\nnew=$(curl -s x); cmp -s <(echo \"$new\") state || claude -p --model haiku \"$new\"\n"
UNGUARDED = "#!/bin/bash\nclaude -p --model claude-haiku-5-5 'summarise the inbox'\n"


def write(path, text):
    with open(path, "w") as fh:
        fh.write(text)


class Fixture:
    def __init__(self):
        self.root = tempfile.mkdtemp(prefix="wake-audit-")
        self.agents = os.path.join(self.root, "LaunchAgents")
        os.makedirs(self.agents)
        self.rows = ["PID\tStatus\tLabel"]

    def job(self, label, status=0, pid="-", script=None, interval=None, calendar=False, **keys):
        args = ["/bin/bash"]
        if script is not None:
            path = os.path.join(self.root, "bin", label.split(".")[-1] + ".sh")
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write(path, script)
            args.append(path)
        p = {"Label": label, "ProgramArguments": args + keys.pop("extra_args", []),
             "StandardErrorPath": f"/Users/user/Library/Logs/siso/{label}.err", **keys}
        if interval is not None:
            p["StartInterval"] = interval
        if calendar:
            p["StartCalendarInterval"] = {"Hour": 3, "Minute": 0}
        with open(os.path.join(self.agents, label + ".plist"), "wb") as fh:
            plistlib.dump(p, fh)
        self.rows.append(f"{pid}\t{status}\t{label}")
        return self

    def run(self, *extra):
        lc = os.path.join(self.root, "launchctl.txt")
        write(lc, "\n".join(self.rows) + "\n")
        r = subprocess.run([BIN, "--launchd-dir", self.agents, "--launchctl-file", lc, *extra],
                           capture_output=True, text=True, timeout=30)
        return r.returncode, r.stdout + r.stderr


def clean():
    return (Fixture()
            .job("com.siso.backup", calendar=True, script="#!/bin/bash\nrsync -a a b\n")
            .job("com.siso.pager", interval=3600, script=GUARDED)
            .job("com.siso.renewals", calendar=True, script="# warns before the claude and codex plans renew\nplans = {'claude': 1}\n")
            .job("com.siso.claude-autoupdate", interval=14400, script="#!/bin/bash\nclaude update\n")
            .job("com.siso.daemon", pid="812", KeepAlive=True))


class WakeAudit(unittest.TestCase):
    def test_green_on_clean_fixtures(self):
        code, out = clean().run()
        self.assertEqual(code, 0, out)
        self.assertIn("PASS wake-audit", out)
        self.assertNotIn("FAIL ", out)

    def test_red_on_the_three_planted_faults(self):
        f = clean()
        f.job("com.siso.t3-db-backup", status=78, calendar=True, script="#!/bin/bash\ncp db x\n",
              EnvironmentVariables={"T3_DB_BACKUP_DIR": "/Volumes/VAULT/backups/t3-db", "API_TOKEN": "s3cr3t-never-printed"})
        f.job("com.siso.mini-state-backup", status=1, calendar=True, StandardOutPath="/Volumes/VAULT/logs/msb.out")
        f.job("com.siso.inbox-brief", interval=300, script=UNGUARDED)
        code, out = f.run()
        self.assertEqual(code, 1, out)
        self.assertRegex(out, r"FAIL exit\s+com\.siso\.t3-db-backup exit 78!: EX_CONFIG.*writes to /Volumes/VAULT/backups/t3-db")
        self.assertRegex(out, r"FAIL exit\s+com\.siso\.mini-state-backup exit 1!")
        self.assertRegex(out, r"FAIL volume-log com\.siso\.mini-state-backup: StandardOutPath /Volumes/VAULT/logs/msb\.out")
        self.assertRegex(out, r"FAIL model-wake com\.siso\.inbox-brief: .*inbox-brief\.sh:2 runs a model with no edge/state-diff guard \(StartInterval 300s\)")
        self.assertIn("4 fail", out)
        self.assertNotIn("s3cr3t", out)  # environment values are never printed

    def test_each_fault_alone_is_red(self):
        for kw in ({"status": 78}, {"status": -9, "pid": "77"}, {"StandardErrorPath": "/Volumes/V/x.err"},
                   {"interval": 300, "script": UNGUARDED}, {"calendar": True, "script": UNGUARDED}):
            with self.subTest(kw=kw):
                code, out = clean().job("com.siso.planted", **kw).run()
                self.assertEqual(code, 1, out)
                self.assertIn("com.siso.planted", out)

    def test_guarded_probe_faster_than_hourly_warns_but_passes(self):
        code, out = clean().job("com.siso.fast-pager", interval=120, script=GUARDED).run()
        self.assertEqual(code, 0, out)
        self.assertRegex(out, r"WARN model-fast com\.siso\.fast-pager: .*every 120s")

    def test_signal_exits_are_highlighted_and_running_noted(self):
        code, out = clean().job("com.siso.proxy", status=-9, pid="96596").run("--json")
        self.assertEqual(code, 1)
        f = json.loads(out)["findings"][0]
        self.assertEqual((f["kind"], f["exit"], f["highlight"], f["running"]), ("exit", -9, True, True))

    def test_rows_without_a_plist_are_ignored_unless_all(self):
        f = clean()
        f.rows.append("96496\t-9\tcom.apple.cfprefsd.xpc.agent")
        self.assertEqual(f.run()[0], 0)
        code, out = f.run("--all")
        self.assertEqual(code, 1)
        self.assertIn("com.apple.cfprefsd.xpc.agent", out)

    def test_secret_paths_are_never_read_as_scripts(self):
        f = clean()
        key = os.path.join(f.root, ".ssh", "id_ed25519")
        os.makedirs(os.path.dirname(key))
        write(key, UNGUARDED)
        env = os.path.join(f.root, ".credentials", "bin", "a.env")
        os.makedirs(os.path.dirname(env))
        write(env, UNGUARDED)
        f.job("com.siso.tunnel", interval=300, extra_args=["-i", key, env, "/usr/bin/ssh"])
        self.assertEqual(wa.script_paths({"ProgramArguments": ["/usr/bin/ssh", "-i", key, env]}), [])
        self.assertEqual(f.run()[0], 0)

    def test_quoted_script_inside_one_argument_is_found(self):
        self.assertEqual(wa.script_paths({"ProgramArguments": ["/bin/bash '/Volumes/V/a b/nightly.sh' acme"]}),
                         ["/Volumes/V/a b/nightly.sh"])

    def test_bad_input_exits_2(self):
        r = subprocess.run([BIN, "--launchd-dir", "/nonexistent/dir", "--launchctl-file", os.devnull],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)


if __name__ == "__main__":
    unittest.main()
