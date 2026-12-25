"""Tests for kit/bin/siso-seats and kit/ static integrity (picked up by bin/ci-run)."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parents[2]
KIT_DIR = REPO_ROOT / "kit"
SISO_SEATS = KIT_DIR / "bin" / "siso-seats"


def _load_seats():
    loader = importlib.machinery.SourceFileLoader("siso_seats_cli", str(SISO_SEATS))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


_SEATS = _load_seats()


def run_cmd(cmd: list[str], cwd: Path | None = None, env: dict[str, str] | None = None, check: bool = False):
    full_env = {**os.environ, **(env or {})}
    r = subprocess.run(
        cmd,
        check=False,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        env=full_env,
        timeout=300,  # only there to end a hang
    )
    if check and r.returncode != 0:
        raise AssertionError(f"cmd failed ({r.returncode}): {cmd}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")
    return r


def git_in(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
    )
    r = subprocess.run(["git", "-c", "maintenance.auto=false", *args], cwd=repo, input=stdin, capture_output=True, env=env, timeout=300)
    if r.returncode != 0:
        raise AssertionError(f"git {args} failed ({r.returncode}): {r.stderr.decode()}")
    return r.stdout.decode().strip()


def snapshot_tree(root: Path, skip_prefix: str = ".siso/kit") -> dict[str, tuple]:
    snap: dict[str, tuple] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root).as_posix()
        if rel_dir == skip_prefix or rel_dir.startswith(skip_prefix + "/"):
            dirnames[:] = []
            continue
        for name in sorted(dirnames) + sorted(filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(root).as_posix()
            if rel == skip_prefix or rel.startswith(skip_prefix + "/"):
                continue
            if p.is_symlink():
                snap[rel] = ("symlink", os.readlink(p))
            elif p.is_dir():
                snap[rel] = ("dir",)
            else:
                snap[rel] = ("file", p.read_bytes())
    return snap


# A private overlay for another house, `acme`, whose seats this tool leaves alone.
OVERLAY = {
    "kit-hooks.json": json.dumps({"houses": {"seats": {"houses": [["acme", "claude-acme"]]},
        "fences": [{"house": "acme", "pattern": "Acme_Workspace/data", "what": "Acme's data"}]}}) + "\n",
    "kit-seats.json": json.dumps({"forbidden": "acme|ørn", "skill_homes": [".config/claude-extra/skills"]}) + "\n",
    "other.json": "{}\n",
}


# The parts of a kit that the public copy leaves out: a seat's text, a skill, an agent and the skills other repos own.
STAND_INS = {
    "text/core.md": "# How we work\nSay what you did.\n",
    "text/owner.md": "# Standing threads\nKeep a record.\n",
    **{f"text/machines/{m}.md": f"# This machine: the {m}\nIt has a clock.\n" for m in ("laptop", "mini", "worker")},
    "skills/siso-brief/SKILL.md": "---\nname: siso-brief\ndescription: Start work in a repo.\n---\nRead first.\n",
    "agents/claude/worker.md": "---\nname: worker\ndescription: Does one task.\n---\nDo it.\n",
    "agents/codex/worker.toml": 'name = "worker"\ndescription = "Does one task."\n',
    "skills-external.json": json.dumps({"skills": [{"name": "world-graph", "path": "~/Projects/siso-world-graph/skill"},
        {"name": "token-factory", "path": "~/Projects/token-factory/skill"}]}) + "\n",
}


class KitStaticTests(unittest.TestCase):
    def test_no_skill_md_names_missing_file(self):
        skills_dir = KIT_DIR / "skills"
        md_link = re.compile(r"\[[^\]]+\]\(([^)#\s]+)\)")
        agent_skill_ref = re.compile(r"~/\.agents/skills/([a-z0-9_-]+/[^\s`\"')>,;]+)")
        local_ref = re.compile(
            r"(?<![/\w.-])((?:scripts|references|templates)/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)?)"
        )
        repo_cmds = {"scripts/check-white-papers.mjs"}  # lives in agency/hq/site, not in siso-paper-video
        missing: list[str] = []
        for skill_md in sorted(skills_dir.glob("*/SKILL.md")):
            sdir = skill_md.parent
            text = skill_md.read_text("utf-8")
            for target in md_link.findall(text):
                if target.startswith(("http://", "https://", "mailto:", "/", "~/")):
                    continue
                if not (sdir / target).exists():
                    missing.append(f"{sdir.name}: link {target}")
            for ref in agent_skill_ref.findall(text):
                ref_clean = ref.rstrip(".:")
                if "<" in ref_clean or "*" in ref_clean:
                    continue
                if not (skills_dir / ref_clean).exists():
                    missing.append(f"{sdir.name}: ~/.agents/skills/{ref_clean}")
            for ref in local_ref.findall(text):
                if "<" in ref or "*" in ref or ref in repo_cmds:
                    continue
                if (sdir / ref.split("/")[0]).is_dir() and not (sdir / ref).exists():
                    missing.append(f"{sdir.name}: local {ref}")
        self.assertEqual(missing, [], f"SKILL.md references missing files: {missing}")


class MachineTests(unittest.TestCase):
    def test_the_worker_goes_by_the_overlays_name_and_by_worker_without_one(self):
        intel_mac = patch.multiple(_SEATS.platform, system=lambda: "Darwin", machine=lambda: "x86_64")
        with tempfile.TemporaryDirectory() as td, intel_mac, patch.dict(os.environ, SISO_OVERLAY=td):
            os.environ.pop("SISO_MACHINE", None)
            (Path(td) / "kit-seats.json").write_text(json.dumps({"worker_machine": "forge"}), "utf-8")
            self.assertEqual((_SEATS.detect_machine(None), _SEATS.detect_machine("forge")), ("forge", "forge"))
            with self.assertRaisesRegex(_SEATS.SeatsError, "unknown machine profile: worker"):
                _SEATS.detect_machine("worker")
            os.environ["SISO_OVERLAY"] = "0"
            self.assertEqual((_SEATS.detect_machine(None), _SEATS.detect_machine("mini")), ("worker", "mini"))
            with self.assertRaisesRegex(_SEATS.SeatsError, "unknown machine profile: forge"):
                _SEATS.detect_machine("forge")

    @unittest.skipUnless((KIT_DIR / "text/machines").is_dir(), "a public copy has no machine texts")
    def test_every_machine_text_belongs_to_a_machine(self):
        worker = json.loads((REPO_ROOT / "factory/overlay/kit-seats.json").read_text("utf-8"))["worker_machine"]
        self.assertEqual({p.stem for p in (KIT_DIR / "text/machines").glob("*.md")}, {"laptop", "mini", worker})


class SisoSeatsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmpl = Path(tempfile.mkdtemp(prefix="test-siso-seats-tmpl-"))
        co = cls._tmpl_checkout = cls._tmpl / "checkout"
        shutil.copytree(KIT_DIR, co / "kit", ignore=shutil.ignore_patterns("__pycache__", "tests"))
        for rel, text in {} if (co / "kit/text").is_dir() else STAND_INS.items():
            (co / "kit" / rel).parent.mkdir(parents=True, exist_ok=True)
            (co / "kit" / rel).write_text(text, "utf-8")
        (co / "factory/overlay").mkdir(parents=True)
        for name, text in OVERLAY.items():
            (co / "factory/overlay" / name).write_text(text, "utf-8")
        git_in(co, "init", "-q", "-b", "main")
        git_in(co, "add", "kit", "factory")
        git_in(co, "commit", "-q", "-m", "v1")
        git_in(co, "update-ref", "refs/remotes/origin/main", "HEAD")
        git_in(co, "repack", "-adq")
        cls._tmpl_sha1 = git_in(co, "rev-parse", "HEAD")
        shutil.rmtree(co / "kit")  # the tool reads Git's objects, never the files beside them
        shutil.rmtree(co / "factory")
        cls._overlay = cls._tmpl / "overlay"  # what the tool itself goes by, whatever overlay this machine has
        cls._overlay.mkdir()
        (cls._overlay / "kit-seats.json").write_text(OVERLAY["kit-seats.json"], "utf-8")
        cls._fast_node = shutil.which("true")  # a node that finds nothing wrong

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls._tmpl)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-siso-seats-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.sha1 = self._tmpl_sha1
        self.checkout = self._tmpl_checkout  # shared, until a test changes it

    def own_checkout(self) -> Path:
        if self.checkout == self._tmpl_checkout:
            self.checkout = self.tmp / "checkout"
            shutil.copytree(self._tmpl_checkout, self.checkout)
        return self.checkout

    def tearDown(self):
        _SEATS.rmtree_readonly(self.tmp)  # an installed release is read-only: a plain rmtree leaves it
        self.assertFalse(self.tmp.exists())

    def push_change(self, rel_path: str, content: str, msg: str = "update", branch: str = "main", gone: str = "") -> str:
        """Put one more commit on origin's branch, and take main forward with it, as a push and a pull would."""
        ref, body = f"refs/remotes/origin/{branch}", content.encode()
        steps = f"commit {ref}\ncommitter Test <t@t> {int(time.time())} +0000\ndata {len(msg)}\n{msg}\n"
        steps += f"from refs/remotes/origin/main^0\nM 100644 inline {rel_path}\ndata {len(body)}\n"
        pull = f"D {gone}\n" if gone else ""
        pull += f"reset refs/heads/main\nfrom {ref}\n\n" if branch == "main" else ""
        git_in(self.own_checkout(), "fast-import", "--quiet", stdin=steps.encode() + body + b"\n" + pull.encode())
        return (self.checkout / ".git" / ref).read_text("utf-8").strip()

    def kit_text(self, rel: str) -> str:
        return git_in(self._tmpl_checkout, "show", f"{self._tmpl_sha1}:kit/{rel}").strip()

    def installed(self, link: str = "current") -> str:
        """The commit the linked release was built from."""
        return (self.home / ".siso/kit" / link / ".commit").read_text("utf-8").strip()

    def releases(self) -> set[str]:
        return {d.name for d in (self.home / ".siso/kit/releases").iterdir() if d.is_dir()}

    def seats(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = False,
        real_node: bool = False,
        subproc: bool = False,
        own_overlay: bool = False,  # as on a machine: SISO_OVERLAY is not set, and the hooks read what lies beside them
    ):
        argv = [*args, "--home", str(self.home), "--machine", "laptop"]
        if args and args[0] in ("install", "update") and "--source" not in args:
            argv += ["--source", str(self.checkout)]
        # Only a test about slowness sets a short limit; the rest must give the same answer on a busy machine.
        run_env = {"SISO_SEATS_CHECK_TIMEOUT": "60", "SISO_OVERLAY": str(self._overlay), **(env or {})}
        if not real_node and "SISO_SEATS_NODE" not in run_env:
            run_env["SISO_SEATS_NODE"] = str(self._fast_node)
        if subproc:
            return run_cmd([sys.executable, str(SISO_SEATS), *argv], env=run_env, check=check)
        out, err = io.StringIO(), io.StringIO()
        old_env = dict(os.environ)
        try:
            os.environ.update(run_env)
            if own_overlay:
                del os.environ["SISO_OVERLAY"]
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    rc = _SEATS.main(argv)
                except _SEATS.CouldNotTell as exc:
                    print(f"siso-seats: could-not-tell: {exc}", file=sys.stderr)
                    rc = 2
                except _SEATS.SeatsError as exc:
                    print(f"siso-seats: {exc}", file=sys.stderr)
                    rc = 1
                except SystemExit as exc:
                    rc = exc.code if isinstance(exc.code, int) else 1
        finally:
            os.environ.clear()
            os.environ.update(old_env)
        r = SimpleNamespace(returncode=int(rc or 0), stdout=out.getvalue(), stderr=err.getvalue())
        if check and r.returncode != 0:
            raise AssertionError(f"seats failed ({r.returncode}): {argv}\nSTDOUT:\n{r.stdout}\nSTDERR:\n{r.stderr}")
        return r

    def test_sizes_shows_each_models_file_now_and_before_the_kit(self):
        old = self.home / ".codex/AGENTS.md"
        old.parent.mkdir(parents=True, exist_ok=True)
        old.write_text("one\ntwo\n")
        self.seats("install", check=True)
        now = (self.home / ".claude/CLAUDE.md").read_bytes()
        rows = {line.split()[0]: line for line in self.seats("sizes", check=True).stdout.splitlines()}
        self.assertIn(f"{len(now.splitlines())} lines, {len(now):,} bytes", rows["~/.codex/AGENTS.md"])
        self.assertTrue(rows["~/.codex/AGENTS.md"].endswith("2 lines, 8 bytes"), rows["~/.codex/AGENTS.md"])
        self.assertTrue(rows["~/.gemini/GEMINI.md"].endswith("no file"), "nothing was there before")

    def test_clean_install_idempotent_and_noop_update_stays_local(self):
        r1 = self.seats("install", check=True, real_node=True, subproc=True)
        self.assertIn("(laptop, ok)", r1.stdout)
        self.assertEqual(self.installed(), self.sha1)
        seat_md = (self.home / ".claude/CLAUDE.md").read_text("utf-8")
        for part in ("text/core.md", "text/machines/laptop.md"):
            self.assertIn(self.kit_text(part), seat_md)
        self.assertTrue((self.home / ".siso/agent-hooks/0.1.0/hooks/merge-guard.mjs").is_file())
        self.assertEqual(self.seats("status", check=True).returncode, 0)
        guards = self.home / ".siso/seat-hooks"
        link = os.readlink(guards)
        guards.unlink()
        guards.mkdir()
        self.assertIn("DRIFT: ~/.siso/seat-hooks", self.seats("status").stdout)
        guards.rmdir()
        guards.symlink_to(link)

        r2 = self.seats("install", check=True)
        self.assertIn("0 link(s) updated", r2.stdout)

        # A no-op update never touches the network
        log_file = self.tmp / "git-calls.log"
        bin_dir = self.tmp / "wrapbin"
        bin_dir.mkdir()
        wrapper = bin_dir / "git"
        wrapper.write_text(f'#!/bin/sh\necho "$*" >> {log_file}\nexec {shutil.which("git")} "$@"\n', "utf-8")
        wrapper.chmod(0o755)
        r3 = self.seats("update", env={"PATH": f"{bin_dir}:{os.environ['PATH']}"}, check=True)
        self.assertIn("up to date", r3.stdout)
        calls = log_file.read_text("utf-8")
        for word in ("ls-remote", "fetch", "clone", "archive"):
            self.assertNotIn(word, calls)

    def test_non_main_commit_refused(self):
        feat_sha = self.push_change(
            "kit/text/core.md", "# Feature branch\n", msg="feat", branch="feat/unmerged"
        )
        r = self.seats("install", "--commit", feat_sha)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("not on main", r.stderr)

    def test_interrupted_mid_install_recovers_and_uninstalls_cleanly(self):
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude/CLAUDE.md").write_text("my-human-claude-md\n", "utf-8")
        (self.home / ".codex").mkdir(parents=True)
        (self.home / ".codex/AGENTS.md").write_text("my-human-agents-md\n", "utf-8")
        before = snapshot_tree(self.home)

        r_fail = self.seats("install", env={"SISO_SEATS_FAIL_AFTER_N_LINKS": "2"})
        self.assertNotEqual(r_fail.returncode, 0)
        self.assertIn("simulated mid-install interruption", r_fail.stderr)
        self.assertTrue((self.home / ".siso/kit/manifest.json").is_file())

        # Option 1: uninstall right after interruption restores byte-for-byte
        self.seats("uninstall", check=True)
        self.assertEqual({k: v for k, v in snapshot_tree(self.home).items() if k != ".siso"}, before)

        # Option 2: interrupt again, then re-run install to completion
        self.assertNotEqual(self.seats("install", env={"SISO_SEATS_FAIL_AFTER_N_LINKS": "2"}).returncode, 0)
        self.seats("install", check=True)
        self.assertEqual(self.seats("status", check=True).returncode, 0)
        self.seats("uninstall", check=True)
        self.assertEqual({k: v for k, v in snapshot_tree(self.home).items() if k != ".siso"}, before)

    def test_two_installs_at_once(self):
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude/CLAUDE.md").write_text("preexisting\n", "utf-8")
        cmd = [
            sys.executable,
            str(SISO_SEATS),
            "install",
            "--home",
            str(self.home),
            "--machine",
            "laptop",
            "--source",
            str(self.checkout),
        ]
        fast_env = {**os.environ, "SISO_SEATS_NODE": str(self._fast_node)}
        p1 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=fast_env)
        p2 = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=fast_env)
        o1, e1 = p1.communicate(timeout=300)
        o2, e2 = p2.communicate(timeout=300)
        self.assertEqual(p1.returncode, 0, f"p1 failed: {o1}\n{e1}")
        self.assertEqual(p2.returncode, 0, f"p2 failed: {o2}\n{e2}")
        self.assertEqual(self.seats("status", check=True).returncode, 0)

    def test_uninstall_restores_byte_for_byte_and_protects_configs(self):
        # Populate messy layout with protected files, custom skills, codex .system, T3 seats, symlinks
        for rel, body in {
            ".claude/CLAUDE.md": "custom-claude\n",
            ".claude/settings.json": '{"hooks":{"PreToolUse":[]},"secret_sentinel":"keep"}\n',
            ".claude/.credentials.json": '{"token":"DO-NOT-TOUCH"}\n',
            ".claude/agents/custom.md": "custom agent\n",
            ".claude/skills/siso-brief/SKILL.md": "old brief\n",
            ".claude/skills/my-custom/SKILL.md": "handwritten skill\n",
            ".codex/AGENTS.md": "custom-codex\n",
            ".codex/config.toml": "[features]\nhooks = true\n",
            ".codex/hooks.json": '{"hooks":{}}\n',
            ".codex/auth.json": '{"auth":"DO-NOT-TOUCH"}\n',
            ".codex/skills/.system/sys.md": "codex-system\n",
            ".codex/skills/codex-custom/SKILL.md": "codex-custom-skill\n",
            ".agents/skills/user-extra/SKILL.md": "user-extra\n",
            ".siso/agent-hooks/0.1.0/hooks/old.mjs": "// old hook\n",
            ".siso/seat-hooks/merge-guard.mjs": "// a copy from 4 December\n",
            ".config/siso-seat-hub/t3-claude-drifted/CLAUDE.md": "drifted-t3\n",
            ".config/siso-seat-hub/t3-codex-1/AGENTS.md": "drifted-codex-t3\n",
            ".t3/userdata/providers/antigravity/abc/GEMINI.md": "old-agy\n",
        }.items():
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, "utf-8")
        # Chained T3 symlink
        t3_ok = self.home / ".config/siso-seat-hub/t3-claude-ok"
        t3_ok.mkdir(parents=True)
        os.symlink(str(self.home / ".claude/CLAUDE.md"), str(t3_ok / "CLAUDE.md"))

        protected = [
            ".claude/settings.json",
            ".claude/.credentials.json",
            ".codex/config.toml",
            ".codex/hooks.json",
            ".codex/auth.json",
        ]
        prot_bytes = {p: (self.home / p).read_bytes() for p in protected}
        before = snapshot_tree(self.home)

        r = self.seats("install", check=True)
        # Seats wired to an old copy of a guard now run the kit's, and status fails if a copy comes back
        guard = self.home / ".siso/seat-hooks/merge-guard.mjs"
        self.assertEqual(guard.read_bytes(), (KIT_DIR / "hooks/hooks/merge-guard.mjs").read_bytes())
        # Unknown skills reported by name
        self.assertIn("UNKNOWN SKILL", r.stdout)
        self.assertIn("my-custom", r.stdout)
        self.assertIn("codex-custom", r.stdout)
        self.assertIn("user-extra", r.stdout)
        # Protected files untouched & not symlinks
        for p, expected in prot_bytes.items():
            fp = self.home / p
            self.assertFalse(fp.is_symlink(), f"{p} must never be a symlink")
            self.assertEqual(fp.read_bytes(), expected, f"{p} was mutated")
        # .codex/skills/.system preserved intact
        self.assertEqual((self.home / ".codex/skills/.system/sys.md").read_text("utf-8"), "codex-system\n")
        # Uninstall restores exact byte-for-byte state
        self.seats("uninstall", check=True)
        self.assertEqual(snapshot_tree(self.home), before)

    def test_a_merged_hook_is_switched_on_and_everything_else_stays(self):
        """23 Dec 2026: a hook was merged and on every machine, and no agent ran it: the last program that wrote it into a
        seat's settings had been deleted. A hook deleted that month was still called on every command."""
        def put(rel, data):
            path = self.home / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data if isinstance(data, str) else json.dumps(data), "utf-8")
            return path

        def lines(path, section="hooks"):
            events = json.loads(path.read_text("utf-8"))[section]
            return [(event, line["command"]) for event, groups in events.items() for g in groups for line in g.get("hooks", [g])]

        kit = f"node '{self.home}/.siso/agent-hooks/0.1.0/hooks"
        mine = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": "node /mine/guard.mjs"}]}
        dead = {"matcher": "^Bash$", "hooks": [{"type": "command", "command": f"{kit}/long-gone.mjs'"}]}
        both = {"hooks": [{"type": "command", "command": "mine-too"}, {"type": "command", "command": "node ~/.siso/agent-hooks/0.1.0/hooks/lead-memory.mjs"}]}
        warm = f"{self.home}/.siso/agent-hooks/0.1.0/mods/siso-warm"
        old = {"model": "opus", "env": {"MINE": "1", "CLAUDE_CODE_PLUGIN_DIRS": "/mine/mod"}, "hooks": {"PreToolUse": [mine, dead], "PostToolUse": [dead], "SessionStart": [both]}, "note": "ø"}
        main = put(".claude/settings.json", old)
        main.chmod(0o600)
        put(".config/siso-seat-hub/t3-claude-1/CLAUDE.md", "seat\n")
        broken = put(".config/siso-seat-hub/t3-claude-1/settings.json", "{not json")
        put(".config/claude-acme/CLAUDE.md", "acme\n")
        acme = put(".config/claude-acme/settings.json", {"hooks": {}})
        codex = put(".codex/hooks.json", {"hooks": {}})
        agy = put(".gemini/config/hooks.json", {"other": {"Stop": [{"type": "command", "command": "theirs"}]}})
        still = {f: f.read_bytes() for f in (broken, acme, codex)}

        self.seats("install", check=True)
        self.assertEqual(json.loads(main.read_text("utf-8")), old, "installing is not what writes settings")
        self.assertIn("DRIFT: ~/.claude/settings.json", self.seats("status").stdout)
        self.assertIn("SWITCHED HOOKS: ~/.claude/settings.json", self.seats("update", check=True).stdout)

        manifest = json.loads((KIT_DIR / "hooks/hooks.manifest.json").read_text("utf-8"))
        now, got = json.loads(main.read_text("utf-8")), lines(main)
        for event, rows in manifest["profiles"]["claude"]["events"].items():
            for row in rows:
                self.assertEqual(got.count((event, f"{kit}/{row['hook']}.mjs'")), sum(r["hook"] == row["hook"] for r in rows))
        self.assertEqual(now["hooks"]["PreToolUse"][0], mine)
        self.assertIn(("SessionStart", "mine-too"), got)
        self.assertNotIn("long-gone", main.read_text("utf-8"))
        self.assertEqual(now["env"], {"MINE": "1", "CLAUDE_CODE_PLUGIN_DIRS": f"/mine/mod:{warm}"})
        self.assertTrue(Path(warm, ".claude-plugin/plugin.json").is_file())
        self.assertEqual((now["model"], now["note"], main.stat().st_mode & 0o777), ("opus", "ø", 0o600))
        self.assertIn(("Stop", f"{kit}/ask-check.mjs' '--agy'"), lines(agy, "siso-agent-hooks"))
        self.assertEqual(lines(agy, "other"), [("Stop", "theirs")])
        self.assertEqual({f: f.read_bytes() for f in still}, still)
        kept = next((self.home / ".siso/kit/backups").glob("hooks-*/.claude/settings.json"))
        self.assertEqual(json.loads(kept.read_text("utf-8")), old)

        before = main.read_bytes()
        self.assertNotIn("SWITCHED", self.seats("update", check=True).stdout)
        self.assertEqual(main.read_bytes(), before)
        self.assertNotIn("hooks differ", self.seats("status").stdout)
        # A hook that leaves the kit leaves the settings in the same update, and comes back with a rollback
        manifest["hooks"] = [h for h in manifest["hooks"] if h["id"] != "ask-check"]
        manifest["profiles"]["claude"]["mods"] = []
        for profile in manifest["profiles"].values():
            for event, rows in profile["events"].items():
                profile["events"][event] = [r for r in rows if r["hook"] != "ask-check"]
        self.push_change("kit/hooks/hooks.manifest.json", json.dumps(manifest), gone="kit/hooks/hooks/ask-check.mjs")
        self.seats("update", check=True)
        self.assertNotIn("ask-check", main.read_text("utf-8") + agy.read_text("utf-8"))
        self.assertNotIn("siso-warm", main.read_text("utf-8"))
        self.seats("rollback", check=True)
        self.assertIn("ask-check", main.read_text("utf-8"))
        self.assertIn(warm, main.read_text("utf-8"))
        # Without the kit nothing calls a file of its
        self.seats("uninstall", check=True)
        self.assertNotIn(".siso/agent-hooks", main.read_text("utf-8"))
        self.assertIn("mine-too", main.read_text("utf-8"))
        self.assertEqual(json.loads(main.read_text("utf-8"))["env"], old["env"])

    def test_another_houses_seats_are_refused_and_untouched(self):
        for rel in (
            ".config/claude-acme/CLAUDE.md",
            ".config/claude-ørn/CLAUDE.md",
            ".config/codex-acme/AGENTS.md",
            ".config/siso-seat-hub/t3-claudeAcme/CLAUDE.md",
        ):
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"untouched-{rel}\n", "utf-8")
        for bad in (
            "~/.config/claude-acme",
            "~/.config/codex-acme",
            str(self.home / ".config/claude-ørn"),
        ):
            r = self.seats("install", "--seat", bad)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("forbidden", r.stderr)
        self.seats("install", check=True)
        for rel in (
            ".config/claude-acme/CLAUDE.md",
            ".config/claude-ørn/CLAUDE.md",
            ".config/codex-acme/AGENTS.md",
            ".config/siso-seat-hub/t3-claudeAcme/CLAUDE.md",
        ):
            p = self.home / rel
            self.assertFalse(p.is_symlink(), f"{rel} must not be symlinked")
            self.assertEqual(p.read_text("utf-8"), f"untouched-{rel}\n")

    def test_without_an_overlay_no_seat_is_another_houses_and_one_that_cannot_be_read_stops_the_tool(self):
        seat = self.home / ".config/claude-acme"
        seat.mkdir(parents=True)
        (seat / "CLAUDE.md").write_text("mine\n", "utf-8")
        bad = self.tmp / "bad"
        bad.mkdir()
        for text in ("", "{", "[]", "null", '{"forbidden": "("}', '{"forbidden": 7}'):
            (bad / "kit-seats.json").write_text(text, "utf-8")
            r = self.seats("install", env={"SISO_OVERLAY": str(bad)})
            self.assertEqual(r.returncode, 1, text)
            self.assertIn("kit-seats.json cannot be read", r.stderr)
            self.assertEqual((seat / "CLAUDE.md").read_text("utf-8"), "mine\n", text)
        self.seats("install", check=True, env={"SISO_OVERLAY": "0"})
        self.assertTrue((seat / "CLAUDE.md").is_symlink())

    def test_the_overlay_in_force_here_names_the_seats_it_should(self):
        """The cases stand in the overlay beside the rules. The public copy has neither, and there nothing is forbidden."""
        rules = _SEATS.seat_rules()
        off = os.environ.get("SISO_OVERLAY", "on").strip().lower() in _SEATS.OVERLAY_OFF
        cases = REPO_ROOT / "factory/overlay/kit-hooks-cases.json"
        want = json.loads(cases.read_text("utf-8"))["seats"] if cases.is_file() and not off else {}
        self.assertEqual(rules.get("skill_homes", []), want.get("skill_homes", []))
        self.assertEqual([s for s in want.get("forbidden", []) if not _SEATS.is_forbidden(self.home / s)], [])
        for ours in (".claude", ".config/siso-seat-hub/t3-claude-1", ".codex", *want.get("skill_homes", [])):
            self.assertFalse(_SEATS.is_forbidden(self.home / ours), ours)

    def test_a_release_carries_the_overlay_its_hooks_read(self):
        """The hooks run from the release, where the repo is not: without the files beside them every wall between houses is gone."""
        def said(command):
            env = {k: v for k, v in os.environ.items() if k != "SISO_OVERLAY"}
            env.update(HOME=str(self.home), CLAUDE_CONFIG_DIR=str(self.home / ".claude"), CODEX_HOME="")
            asked = json.dumps({"tool_name": "Bash", "cwd": str(self.home), "tool_input": {"command": command}})
            hook = self.home / ".siso/agent-hooks/0.1.0/hooks/merge-guard.mjs"
            r = subprocess.run(["node", str(hook)], input=asked, capture_output=True, text=True, env=env, timeout=300, check=True)
            return r.stdout

        self.seats("install", check=True)
        first = os.readlink(self.home / ".siso/kit/current")
        self.assertEqual(sorted(p.name for p in Path(first, "overlay").iterdir()), ["kit-hooks.json", "kit-seats.json"])
        self.assertIn("Acme's data", said("cat ~/Acme_Workspace/data/x"))
        self.assertEqual(said("ls"), "")
        # A changed overlay is a new release, and nothing else in factory/ is
        self.push_change("factory/overlay/other.json", '{"a": 1}\n')
        self.assertIn("up to date", self.seats("update", check=True).stdout)
        rules = json.loads(OVERLAY["kit-hooks.json"])
        rules["houses"]["fences"][0]["what"] = "Acme's books"
        self.push_change("factory/overlay/kit-hooks.json", json.dumps(rules))
        self.seats("update", check=True, real_node=True, own_overlay=True)
        good = os.readlink(self.home / ".siso/kit/current")
        self.assertNotEqual(good, first)
        self.assertIn("Acme's books", said("cat ~/Acme_Workspace/data/x"))
        # One that its hooks cannot read would stop every command on the machine, so it never gets there
        rules["houses"]["fences"][0]["pattern"] = "("
        for text, why in (("{", "invalid overlay/kit-hooks.json"), (json.dumps(rules), "refuses a harmless command")):
            self.push_change("factory/overlay/kit-hooks.json", text)
            r = self.seats("update", real_node=True, own_overlay=True)
            self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
            self.assertIn(why, r.stdout)
            self.assertEqual(os.readlink(self.home / ".siso/kit/current"), good)
        # A hook only the overlay names is checked as the manifest's are
        rules["houses"]["fences"] = []
        rules["manifest_hooks"] = [{"id": "gone", "file": "hooks/gone.mjs"}]
        self.push_change("factory/overlay/kit-hooks.json", json.dumps(rules))
        self.assertIn("missing or unreadable hook hooks/gone.mjs", self.seats("update").stdout)

    def test_external_skills_missing_skipped_existing_linked(self):
        # Create only one external skill path (world-graph); leave all other home-relative ones missing
        wg = self.home / "Projects/siso-world-graph/skill"
        wg.mkdir(parents=True)
        (wg / "SKILL.md").write_text("# World Graph\n", "utf-8")
        self.seats("install", check=True)
        rel_skills = self.home / ".siso/kit/current/skills"
        self.assertTrue((rel_skills / "world-graph").is_symlink())
        self.assertEqual((rel_skills / "world-graph").resolve(), wg.resolve())
        self.assertFalse(os.path.lexists(rel_skills / "siso-formal-audit"), "missing external skill must be skipped")
        self.assertFalse(
            os.path.lexists(rel_skills / "token-factory"), "missing external skill must be skipped"
        )

    def slow_node(self, times: int = 99, limit: float = 0.05) -> dict:
        """The environment for a machine whose `node` hangs the first `times` it runs, then finds nothing wrong."""
        node, count = self.tmp / "slow-node", self.tmp / "slow-count"
        count.write_text("0\n", "utf-8")
        node.write_text(
            f'#!/bin/sh\nread n < {count}; echo $((n + 1)) > {count}\n[ "$n" -ge {times} ] || exec sleep 30\n', "utf-8"
        )
        node.chmod(0o755)
        return {"SISO_SEATS_NODE": str(node), "SISO_SEATS_CHECK_TIMEOUT": str(limit)}

    def test_a_check_that_cannot_finish_leaves_agents_on_the_old_release(self):
        self.seats("install", check=True)
        sha2 = self.push_change("kit/text/machines/laptop.md", "# Laptop v2\n", msg="v2")
        slow = self.slow_node()
        r = self.seats("update", env=slow, check=True)
        self.assertIn("could-not-tell: hook check timed out", r.stdout)
        self.assertEqual(self.installed(), self.sha1)
        self.assertIn("check: could-not-tell", self.seats("status", check=True).stdout)

        # Still unsure half an hour later: the updater must hear about it, and agents still stay where they are.
        state = self.home / ".siso/kit/state.json"
        st = json.loads(state.read_text("utf-8"))
        state.write_text(json.dumps({**st, "unsure_since": st["unsure_since"] - 1900}), "utf-8")
        self.assertEqual(self.seats("update", env=slow).returncode, 1)
        self.assertEqual(self.installed(), self.sha1)

        # The machine answers again: the release goes live and nothing is left over.
        self.assertRegex( self.seats("update", check=True, real_node=True).stdout, r"updated \w+ -> \w+ \(ok\)")
        self.assertEqual(self.installed(), sha2)
        self.assertIn("check: ok", self.seats("status", check=True).stdout)
        self.assertNotIn("unsure_since", json.loads(state.read_text("utf-8")))

    def test_one_slow_answer_gets_a_longer_second_try(self):
        self.seats("install", check=True)
        sha2 = self.push_change("kit/text/machines/laptop.md", "# Laptop v2\n", msg="v2")
        self.seats("update", env=self.slow_node(times=1, limit=0.5), check=True)
        self.assertEqual(self.installed(), sha2)

    def test_proven_fault_rolls_back_and_newer_release_succeeds(self):
        self.seats("install", check=True)
        # Broken commit B: hook exits non-zero on self-check (proven fault)
        self.push_change("kit/hooks/hooks/model-guard.mjs", "process.exit(2);\n", msg="broken hook")
        r_bad = self.seats("update", real_node=True)
        self.assertEqual(r_bad.returncode, 1)
        self.assertIn("broken:", r_bad.stdout)
        self.assertIn("staying on", r_bad.stdout)
        self.assertEqual(self.installed(), self.sha1)

        # status shows WHY it was rolled back
        st = self.seats("status", check=True)
        self.assertIn("last rollback:", st.stdout)
        self.assertIn("model-guard.mjs", st.stdout)

        # Next timer run holds cleanly with one-command manual retry hint
        r_hold = self.seats("update", check=True, real_node=True)
        self.assertIn("holding", r_hold.stdout)
        self.assertIn("--retry", r_hold.stdout)

        # Manual retry by hand is allowed (no permanent bad list)
        r_retry = self.seats("update", "--retry", real_node=True)
        self.assertEqual(r_retry.returncode, 1)
        self.assertIn("broken:", r_retry.stdout)

        # Newer fixed commit C arrives -> installs cleanly and clears rollback
        good_hook = (KIT_DIR / "hooks/hooks/model-guard.mjs").read_text("utf-8")
        sha_good = self.push_change(
            "kit/hooks/hooks/model-guard.mjs", good_hook + "\n// fixed\n", msg="fix hook"
        )
        r_good = self.seats("update", check=True, real_node=True)
        self.assertRegex(r_good.stdout, r"updated \w+ -> \w+ \(ok\)")
        self.assertEqual(self.installed(), sha_good)
        st_good = self.seats("status", check=True)
        self.assertNotIn("last rollback:", st_good.stdout)
        self.assertIn("check: ok", st_good.stdout)

    def test_a_broken_release_never_goes_live_on_a_slow_machine(self):
        self.seats("install", check=True)
        self.push_change("kit/hooks/hooks/merge-guard.mjs", "process.exit(3);\n", msg="broken merge-guard")
        slow = self.slow_node()
        self.seats("update", env=slow, check=True)
        self.assertEqual(self.installed(), self.sha1)
        # The machine answers again: now the fault is proven and the release is refused.
        r = self.seats("update", real_node=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("staying on", r.stdout)
        self.assertEqual(self.installed(), self.sha1)

    def test_retention_keeps_last_5_plus_current_and_previous(self):
        self.seats("install", check=True)
        # Releases are read-only; pruning across 6 more releases also proves read-only dirs prune cleanly
        with self.assertRaises(PermissionError):
            (self.home / ".claude/CLAUDE.md").write_text("tampered\n", "utf-8")
        shas = [self.sha1]
        for i in range(2, 8):
            shas.append(self.push_change("kit/text/machines/laptop.md", f"# Laptop v{i}\n", msg=f"v{i}"))
            self.seats("update", check=True)
            time.sleep(0.02)
        self.assertEqual(len(self.releases()), 5)
        self.assertEqual((self.installed(), self.installed("previous")), (shas[-1], shas[-2]))
        self.seats("rollback", check=True)
        self.assertEqual(self.installed(), shas[-2])
        # A manual rollback holds until something newer arrives
        self.assertIn("holding", self.seats("update", check=True).stdout)

    def test_commits_that_leave_the_kit_alone_make_no_release(self):
        self.seats("install", check=True)
        first = self.releases()
        for i in range(2):
            self.push_change("unrelated.txt", f"{i}\n")
            self.assertIn("up to date", self.seats("update", check=True).stdout)
        self.assertEqual(self.releases(), first)
        sha = self.push_change("kit/text/machines/laptop.md", "# Laptop v2\n")
        self.seats("update", check=True)
        self.push_change("unrelated.txt", "again\n")
        self.seats("update", check=True)
        self.assertEqual((self.installed(), self.installed("previous")), (sha, self.sha1))

    def test_agents_never_see_a_broken_release(self):
        self.seats("install", check=True)
        self.push_change("kit/hooks/hooks/subagent-no-ask.mjs", "export const = 1;\n")  # does not parse
        # The check runs `node`: record which release agents are on while it judges the new one.
        seen = self.tmp / "seen"
        node = self.tmp / "node"
        node.write_text(
            f'#!/bin/sh\ncat {self.home}/.siso/kit/current/.commit >> {seen}\nexec {shutil.which("node")} "$@"\n'
        )
        node.chmod(0o755)
        r = self.seats("update", env={"SISO_SEATS_NODE": str(node)})
        self.assertEqual(r.returncode, 1)
        self.assertIn("subagent-no-ask.mjs (exit 1): SyntaxError", r.stdout)
        self.assertEqual(set(seen.read_text("utf-8").split()), {self.sha1})
        self.assertEqual(self.installed(), self.sha1)

    def test_update_killed_during_the_check_leaves_agents_on_the_old_release(self):
        self.seats("install", check=True)
        self.push_change("kit/hooks/hooks/subagent-no-ask.mjs", "process.exit(1);\n")
        node = self.tmp / "node"
        node.write_text("#!/bin/sh\nkill -9 $PPID\n")
        node.chmod(0o755)
        self.assertLess(self.seats("update", env={"SISO_SEATS_NODE": str(node)}, subproc=True).returncode, 0)
        self.assertEqual(self.installed(), self.sha1)
        self.assertEqual(self.seats("update", real_node=True).returncode, 1)
        self.assertEqual(self.installed(), self.sha1)

    def test_outside_skill_follows_its_own_repo(self):
        self.seats("install", check=True)
        link = self.home / ".claude/skills/world-graph"
        self.assertFalse(os.path.lexists(link))
        folder = self.home / "Projects/siso-world-graph/skill"
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("# World Graph\n", "utf-8")
        self.seats("update", check=True)
        self.assertTrue((link / "SKILL.md").is_file())
        shutil.rmtree(folder)
        self.seats("update", check=True)
        self.assertFalse(os.path.lexists(link), "no dead link may stay behind")

    def test_status_codex_warnings_pure_file_no_harness(self):
        self.seats("install", check=True)
        codex_dir = self.home / ".codex"
        hj = codex_dir / "hooks.json"
        hj.write_text(
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {
                                "matcher": "Bash",
                                "hooks": [
                                    {
                                        "type": "command",
                                        "command": "node ~/.siso/agent-hooks/0.1.0/hooks/merge-guard.mjs",
                                    }
                                ],
                            }
                        ]
                    }
                }
            ),
            "utf-8",
        )
        # 1. features.hooks off
        (codex_dir / "config.toml").write_text("[features]\nhooks = false\n", "utf-8")
        empty_bin = self.tmp / "emptybin"
        empty_bin.mkdir()
        r1 = self.seats("status", env={"PATH": str(empty_bin)}, check=True)
        self.assertIn("CODEX WARN: features.hooks is off", r1.stdout)
        self.assertIn("codex features enable hooks", r1.stdout)
        # 2. features.hooks on, hook untrusted
        (codex_dir / "config.toml").write_text("[features]\nhooks = true\n", "utf-8")
        r2 = self.seats("status", env={"PATH": str(empty_bin)}, check=True)
        self.assertIn("CODEX WARN: untrusted hook(s)", r2.stdout)
        # 2b. 22 Dec 2026: no features.hooks line means on. It was reported as off, which hid a worker's unapproved hooks.
        for config in ("", "[features]\nplugins = false\n"):
            (codex_dir / "config.toml").write_text(config, "utf-8")
            r2b = self.seats("status", env={"PATH": str(empty_bin)}, check=True)
            self.assertIn("CODEX WARN: untrusted hook(s)", r2b.stdout)
            self.assertNotIn("features.hooks is off", r2b.stdout)
        # 3. features.hooks on, hook trusted in [hooks.state]
        key = f"{hj.resolve()}:pre_tool_use:0:0"
        (codex_dir / "config.toml").write_text(
            f'[features]\nhooks = true\n\n[hooks.state."{key}"]\ntrusted_hash = "sha256:abc"\n', "utf-8"
        )
        r3 = self.seats("status", env={"PATH": str(empty_bin)}, check=True)
        self.assertNotIn("CODEX WARN", r3.stdout)

    def test_checkout_uncommitted_edits_do_not_ship(self):
        # Default source is ~/Projects/siso-os (NO --source flag needed!)
        co = self.home / "Projects/siso-os"
        co.parent.mkdir(parents=True, exist_ok=True)
        git_in(self.tmp, "clone", "-q", "-b", "main", str(self.own_checkout()), str(co))
        # Leave BOTH unstaged and staged edits in checkout
        (co / "kit/text/machines/laptop.md").write_text("# DIRTY UNSTAGED\n", "utf-8")
        (co / "kit/text/core.md").write_text("# DIRTY STAGED\n", "utf-8")
        git_in(co, "add", "kit/text/core.md")
        r = run_cmd(
            [sys.executable, str(SISO_SEATS), "install", "--home", str(self.home), "--machine", "laptop"],
            env={"SISO_SEATS_NODE": str(self._fast_node)},
        )
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        seat = (self.home / ".claude/CLAUDE.md").read_text("utf-8")
        self.assertNotIn("DIRTY UNSTAGED", seat)
        self.assertNotIn("DIRTY STAGED", seat)
        self.assertIn(self.kit_text("text/core.md").splitlines()[0], seat)
        self.assertEqual(self.installed(), self.sha1)

    def test_checkout_behind_ahead_or_other_branch(self):
        co = self.tmp / "checkout-states"
        git_in(self.tmp, "clone", "-q", "-b", "main", str(self.own_checkout()), str(co))
        # Advance origin/main to sha2 while checkout stays behind at sha1 (the tested green commit)
        sha2 = self.push_change("kit/text/machines/laptop.md", "# UNTESTED V2\n", msg="v2")
        git_in(co, "fetch", "-q", "origin", "main")
        # 1. Behind origin/main: MUST ship checkout HEAD (sha1), never untested origin/main (sha2)
        self.seats("install", "--source", str(co), check=True)
        self.assertEqual(self.installed(), self.sha1)
        self.assertNotIn("UNTESTED V2", (self.home / ".claude/CLAUDE.md").read_text("utf-8"))
        # 2. Ahead of origin/main: MUST refuse unpushed local commit
        git_in(co, "merge", "-q", "--ff-only", "origin/main")
        (co / "kit/text/machines/laptop.md").write_text("# LOCAL AHEAD\n", "utf-8")
        git_in(co, "commit", "-qam", "local ahead")
        r_ahead = self.seats("update", "--source", str(co))
        self.assertNotEqual(r_ahead.returncode, 0)
        self.assertIn("ahead", r_ahead.stderr.lower())
        # 3. On another branch: MUST refuse
        git_in(co, "checkout", "-q", "-b", "feat/other", sha2)
        r_branch = self.seats("update", "--source", str(co))
        self.assertNotEqual(r_branch.returncode, 0)
        self.assertIn("branch", r_branch.stderr.lower())

    def test_readonly_release_blocks_writes_and_prunes_and_uninstalls(self):
        self.seats("install", check=True)
        with self.assertRaises(PermissionError):
            (self.home / ".claude/CLAUDE.md").write_text("tampered\n", "utf-8")
        with self.assertRaises(PermissionError):
            (self.home / ".siso/agent-hooks/0.1.0/hooks/merge-guard.mjs").write_text("// tampered\n", "utf-8")
        # Updating over a read-only release and uninstalling read-only releases both succeed cleanly
        self.push_change("kit/text/machines/laptop.md", "# Laptop v2\n", msg="v2")
        self.seats("update", check=True)
        self.assertEqual(len(self.releases()), 2)
        self.seats("uninstall", check=True)
        self.assertFalse((self.home / ".siso/kit/releases").exists())

    def test_update_repairs_drift_when_link_replaced_by_real_file(self):
        (self.home / ".claude").mkdir(parents=True)
        (self.home / ".claude/CLAUDE.md").write_text("original-human\n", "utf-8")
        self.seats("install", check=True)
        # Another tool replaces symlink with a real file
        (self.home / ".claude/CLAUDE.md").unlink()
        (self.home / ".claude/CLAUDE.md").write_text("drifted-real-file\n", "utf-8")
        r = self.seats("update", check=True)
        self.assertIn("REPAIRED DRIFT", r.stdout)
        self.assertIn(".claude/CLAUDE.md", r.stdout)
        self.assertTrue((self.home / ".claude/CLAUDE.md").is_symlink())
        # Uninstall still restores the ORIGINAL human file, not the drifted copy
        self.seats("uninstall", check=True)
        self.assertEqual((self.home / ".claude/CLAUDE.md").read_text("utf-8"), "original-human\n")

    def test_update_links_new_seat_between_updates(self):
        self.seats("install", check=True)
        # Brand new seats appear after install
        new_claude = self.home / ".config/claude-new-seat"
        new_claude.mkdir(parents=True)
        (new_claude / "CLAUDE.md").write_text("seeded-copy\n", "utf-8")
        new_hub = self.home / ".config/siso-seat-hub/t3-claude-fresh"
        new_hub.mkdir(parents=True)
        self.seats("update", check=True)
        self.assertTrue((new_claude / "CLAUDE.md").is_symlink())
        self.assertTrue((new_hub / "CLAUDE.md").is_symlink())
        self.assertEqual(self.seats("status", check=True).returncode, 0)
        # Uninstall cleans up new seat and restores its seeded file
        self.seats("uninstall", check=True)
        self.assertFalse((new_claude / "CLAUDE.md").is_symlink())
        self.assertEqual((new_claude / "CLAUDE.md").read_text("utf-8"), "seeded-copy\n")
        self.assertFalse((new_hub / "CLAUDE.md").exists())

    def test_replaced_agent_files_reported_by_name(self):
        for rel, body in {
            ".claude/agents/worker.md": self.kit_text("agents/claude/worker.md") + "\n",
            ".claude/agents/senior-engineer.md": "# extra claude agent\n",
            ".claude/agents/Explore.md": "# extra explore\n",
            ".codex/agents/luna_worker.toml": "name = 'luna'\n",
        }.items():
            p = self.home / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body, "utf-8")
        r = self.seats("install", check=True)
        self.assertIn("REPLACED AGENT", r.stdout)
        self.assertIn("senior-engineer.md", r.stdout)
        self.assertIn("Explore.md", r.stdout)
        self.assertIn("luna_worker.toml", r.stdout)
        self.seats("uninstall", check=True)
        self.assertEqual(
            (self.home / ".claude/agents/senior-engineer.md").read_text("utf-8"), "# extra claude agent\n"
        )
        self.assertEqual((self.home / ".codex/agents/luna_worker.toml").read_text("utf-8"), "name = 'luna'\n")

    def test_seat_limits_links_green_checkout_and_restores_on_uninstall(self):
        legacy_dir = self.home / ".siso/agent-stack/seat-limits"
        legacy_dir.mkdir(parents=True)
        (legacy_dir / "seat-limits.mjs").write_text("// legacy copy\n", "utf-8")
        # Before the green siso checkout has agents/harness/seat-limits, legacy copy stays intact.
        self.seats("install", check=True)
        self.assertFalse(legacy_dir.is_symlink())
        self.assertEqual((legacy_dir / "seat-limits.mjs").read_text("utf-8"), "// legacy copy\n")
        # Once the green checkout has seat-limits.mjs, update atomically links it without touching settings.
        green_dir = self.home / "Projects/siso/agents/harness/seat-limits"
        green_dir.mkdir(parents=True)
        (green_dir / "seat-limits.mjs").write_text("// green checkout\n", "utf-8")
        self.seats("update", check=True)
        self.assertTrue(legacy_dir.is_symlink())
        self.assertEqual(legacy_dir.resolve(), green_dir.resolve())
        self.assertEqual((legacy_dir / "seat-limits.mjs").read_text("utf-8"), "// green checkout\n")
        self.assertEqual(self.seats("status", check=True).returncode, 0)
        # Uninstall restores the backed-up legacy copy byte-for-byte.
        self.seats("uninstall", check=True)
        self.assertFalse(legacy_dir.is_symlink())
        self.assertEqual((legacy_dir / "seat-limits.mjs").read_text("utf-8"), "// legacy copy\n")


if __name__ == "__main__":
    unittest.main()
