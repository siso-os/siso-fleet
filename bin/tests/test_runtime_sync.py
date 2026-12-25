#!/usr/bin/env python3
"""Unit tests for bin/siso-runtime-sync: drift audit, atomic promotion with backups, shim, idempotency,
linked control-plane tools, Linux paths and daemons, and the Token Factory promotion (gh and node mocked: no network)."""
import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import itertools
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

BIN = Path(__file__).resolve().parent.parent / "siso-runtime-sync"
REPO = BIN.parent.parent
loader = importlib.machinery.SourceFileLoader("siso_runtime_sync", str(BIN))
spec = importlib.util.spec_from_loader("siso_runtime_sync", loader)
rs = importlib.util.module_from_spec(spec)
loader.exec_module(rs)

GIT_ENV = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
OMARCHY = "https://github.com/sisodias/siso-omarchy.git"
BRIEF_V1 = "#!/usr/bin/env python3\nprint('brief v1')\n"
BRIEF_V2 = "#!/usr/bin/env python3\nprint('brief v2 with #140')\n"
# The shape of bin/siso-lease-plane on main: it imports the checkout's tools/ package, so a copy cannot run.
LEASE = ("#!/usr/bin/env python3\nimport os\nimport sys\n\n"
         "sys.path.insert(0, os.path.join(os.path.dirname(os.path.realpath(__file__)), \"..\", \"tools\"))\n"
         "from control_plane.lease_cli import main  # noqa: E402\n")
# Commands managed before automatic discovery at 608c463.
PINNED_TODAY = ("siso-brief", "siso-find", "siso-capabilities", "siso-overlap", "siso-resume",
                "quiet-pass", "siso-runtime-sync", "siso-codegraph", "siso-codegraph-mcp", "siso-lease-plane",
                "siso-friction", "siso-control-mcp", "siso-bets", "siso-leverage", "siso-route",
                "siso-leverage-ingest", "siso-chain", "siso-orient", "siso-diet-hook",
                "siso-session-guard")
PLAIN = "#!/usr/bin/env python3\nprint('no tools/ here')\n"
TF_OLD, TF_NEW = "1" * 40, "2" * 40
INSTALLER = b"#!/usr/bin/env node\n// fake tf-install-agent.ts\n"
RULES = """<!-- GENERATED -->
Intro line kept verbatim.

<!-- siso-search-os:start -->
- Live state: `siso-map --brief`. Locate: `siso-find where <q>`.
<!-- siso-search-os:end -->

<!-- BEGIN SISO TOKEN FACTORY -->
Use tf.
<!-- END SISO TOKEN FACTORY -->

Middle text that must survive.

<!-- BEGIN SISO TOKEN FACTORY -->
Use tf.
<!-- END SISO TOKEN FACTORY -->


<!-- BEGIN SISO OWNER CONTINUATION -->
Follow the skill.
<!-- END SISO OWNER CONTINUATION -->

<!-- BEGIN SISO OWNER CONTINUATION -->
Follow the skill.
<!-- END SISO OWNER CONTINUATION -->
Tail text.
"""


def git(cwd, *args):
    # maintenance.auto: a commit's background tidy-up doubles its cost, and its lock file vanishes while a repo is copied
    return subprocess.run(["git", "-c", "maintenance.auto=false", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=GIT_ENV).stdout.strip()


TEMPLATES = {}


def make_repo(path: Path, files: dict, url: str, commits: int = 1) -> list:
    """A copy of the repo with this content; Git builds each distinct one only once."""
    key = (tuple(files.items()), url, commits)
    if key not in TEMPLATES:
        temp = tempfile.TemporaryDirectory()
        unittest.addModuleCleanup(temp.cleanup)
        unittest.addModuleCleanup(TEMPLATES.pop, key, None)
        TEMPLATES[key] = temp.name, build_repo(Path(temp.name), files, url, commits)
    template, shas = TEMPLATES[key]
    shutil.copytree(template, path, dirs_exist_ok=True)
    return list(shas)


def build_repo(path: Path, files: dict, url: str, commits: int) -> list:
    git(path, "init", "-q", "-b", "main")
    git(path, "remote", "add", "origin", url)
    shas = []
    for n in range(commits):
        for rel, text in files.items():
            f = path / rel
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(text if n == 0 else f"{text}# rev {n}\n")
            if rel.startswith("bin/"):
                f.chmod(0o755)
        git(path, "add", "-A")
        git(path, "commit", "-q", "-m", f"c{n}")
        shas.append(git(path, "rev-parse", "HEAD"))
    git(path, "update-ref", "refs/remotes/origin/main", shas[-1])
    return shas


def snapshot(root: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        if "/.git" in dirpath:
            continue
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                out[str(p)] = ("link", os.readlink(p))
            elif p.is_file():
                st = p.stat()
                out[str(p)] = ("file", hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mode, st.st_mtime_ns)
            else:
                out[str(p)] = ("dir",)
    return out


class Fixture:
    """A fake home with a clean siso-os main checkout, one stale managed copy and duplicated rule blocks."""

    def __init__(self, td: str):
        self.home = Path(td) / "home"
        self.ws = self.home / "SISO_Workspace"
        self.projects = self.home / "Projects"
        self.bin = self.home / ".local" / "bin"
        self.share = self.home / ".local" / "share"
        self.bin.mkdir(parents=True)
        self.projects.mkdir(parents=True)
        self.src = self.ws / "_data" / "worktrees" / "siso-os" / "main"
        make_repo(self.src, {
            "bin/siso-brief": BRIEF_V2,
            "bin/siso-find": "#!/usr/bin/env python3\nprint('find')\n",
            "bin/siso-map.mjs": "#!/usr/bin/env node\nconsole.log('map')\n",
        }, OMARCHY)
        # Managed copy layout written by agents/install-brief.sh, with the sidecar siso-brief reads.
        root = self.share / "siso-brief"
        (root / "scripts").mkdir(parents=True)
        (root / rs.MARKER).touch()
        self.copy = root / "scripts" / "siso-brief"
        self.copy.write_text(BRIEF_V1)
        self.copy.chmod(0o755)
        (root / "scripts" / "bedrock-harness.json").write_text("{}")
        (self.bin / "siso-brief").symlink_to(self.copy)
        (self.bin / "siso-find").symlink_to(self.src / "bin" / "siso-find")
        for name in ("CLAUDE.md",):
            (self.home / ".claude").mkdir()
            (self.home / ".claude" / name).write_text(RULES)
        (self.home / ".codex").mkdir()
        (self.home / ".codex" / "AGENTS.md").write_text("Codex rules: `siso-find docs <q>`.\n")

    def env(self, **kw):
        kw.setdefault("skip", ("daemon", "disk"))
        return rs.Env(self.home, self.ws, self.projects, real_home=Path("/nonexistent-real-home"), **kw)

    def ids(self, env=None):
        return {i["id"] for i in rs.collect(env or self.env())}


class RuntimeSyncTests(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self._path = patch.dict(os.environ, {"PATH": "/usr/bin:/bin"})
        self._path.start()
        self.addCleanup(self._path.stop)
        # No test may reach GitHub or start node: every process runtime-sync starts goes through rs.run.
        self.calls = []
        self._run = patch.object(rs, "run", side_effect=self.no_network)
        self._run.start()
        self.addCleanup(self._run.stop)
        self.fx = Fixture(os.path.realpath(self._td.name))  # macOS temp dirs sit under the /var -> /private/var link

    def no_network(self, argv, **kw):
        self.calls.append(list(argv))
        raise AssertionError(f"unexpected process in a test: {argv}")

    # ---- binary drift ----
    def test_stale_managed_copy_detected_by_sha_and_promoted_with_manifest(self):
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        stale = items["bin.stale.siso-brief"]
        self.assertEqual(stale["severity"], "error")
        self.assertTrue(stale["auto_fix"])
        self.assertEqual(stale["detail"]["live_sha256"], hashlib.sha256(BRIEF_V1.encode()).hexdigest())
        self.assertEqual(stale["detail"]["main_sha256"], hashlib.sha256(BRIEF_V2.encode()).hexdigest())
        self.assertNotIn("bin.stale.siso-find", items, "a link into the canonical checkout is current")

        res = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(res["failed"], [])
        self.assertEqual(self.fx.copy.read_text(), BRIEF_V2)
        self.assertTrue(os.access(self.fx.copy, os.X_OK))
        self.assertEqual(os.readlink(self.fx.bin / "siso-brief"), str(self.fx.copy), "link left as installed")
        self.assertTrue((self.fx.copy.parent / "bedrock-harness.json").exists(), "sidecar kept beside the copy")
        manifest = json.loads((Path(res["backup_dir"]) / "MANIFEST.json").read_text())
        entry = next(e for e in manifest["entries"] if e["target"] == str(self.fx.copy))
        self.assertEqual(entry["old_sha256"], hashlib.sha256(BRIEF_V1.encode()).hexdigest())
        self.assertEqual(entry["new_sha256"], hashlib.sha256(BRIEF_V2.encode()).hexdigest())
        self.assertEqual(Path(entry["backup"]).read_text(), BRIEF_V1)
        self.assertIn("cp -p", entry["restore"])
        # The restore command really restores.
        subprocess.run(entry["restore"], shell=True, check=True)
        self.assertEqual(self.fx.copy.read_text(), BRIEF_V1)

    def test_missing_tool_installed_in_managed_layout(self):
        (self.fx.bin / "siso-find").unlink()
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertEqual(items["bin.missing.siso-find"]["severity"], "warn")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        dest = self.fx.share / "siso-find" / "scripts" / "siso-find"
        self.assertEqual(os.readlink(self.fx.bin / "siso-find"), str(dest))
        self.assertTrue((self.fx.share / "siso-find" / rs.MARKER).is_file())
        self.assertEqual(dest.read_bytes(), (self.fx.src / "bin" / "siso-find").read_bytes())
        self.assertNotIn("bin.missing.siso-find", self.fx.ids())

    def test_missing_siso_command_links_to_the_siso_checkout_and_a_wrapper_is_left_alone(self):
        src = self.fx.projects / "siso" / "bin" / "siso"
        self.assertNotIn("bin.missing.siso", self.fx.ids(), "no siso checkout, nothing to link")
        src.parent.mkdir(parents=True)
        src.write_text("#!/usr/bin/env python3\n")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso"), str(src))
        (self.fx.bin / "siso").unlink()
        (self.fx.bin / "siso").write_text("#!/bin/sh\n# the Mini's wrapper\n")
        self.assertNotIn("bin.missing.siso", self.fx.ids())

    def test_unmanaged_share_folder_is_left_alone(self):
        (self.fx.bin / "siso-find").unlink()
        (self.fx.share / "siso-find").mkdir()
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertFalse(items["bin.missing.siso-find"]["auto_fix"])
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-find"))

    def test_not_yet_merged_tool_is_info_only(self):
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertEqual(items["bin.not-on-main.siso-overlap"]["severity"], "info")
        self.assertFalse(items["bin.not-on-main.siso-overlap"]["auto_fix"])
        # A tools-backed tool is managed only once main has it, so there is nothing to report before that.
        self.assertFalse({i for i in items if i.endswith("siso-lease-plane")})

    def test_dangling_link_is_reinstalled(self):
        (self.fx.bin / "siso-find").unlink()
        (self.fx.bin / "siso-find").symlink_to(self.fx.home / "gone" / "siso-find")
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertEqual(items["bin.dangling.siso-find"]["severity"], "error")
        res = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertTrue((self.fx.bin / "siso-find").exists())
        entry = next(e for e in res["actions"] if e["action"] == "install")
        self.assertEqual(entry["old_link"], str(self.fx.home / "gone" / "siso-find"))

    def test_link_into_other_checkout_is_relinked_to_canonical(self):
        other = self.fx.home / "old-clone"
        make_repo(other, {"bin/siso-find": "#!/usr/bin/env python3\nprint('old find')\n"}, OMARCHY)
        (self.fx.bin / "siso-find").unlink()
        (self.fx.bin / "siso-find").symlink_to(other / "bin" / "siso-find")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso-find"), str(self.fx.src.resolve() / "bin" / "siso-find"))

    def test_dirty_or_off_main_source_is_never_promoted(self):
        (self.fx.src / "bin" / "siso-brief").write_text(BRIEF_V2 + "# local edit\n")
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertFalse(items["bin.stale.siso-brief"]["auto_fix"])
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(self.fx.copy.read_text(), BRIEF_V1)
        git(self.fx.src, "checkout", "-q", "--", "bin/siso-brief")
        git(self.fx.src, "switch", "-q", "-c", "feature")
        env = self.fx.env()
        self.assertIn("not main", env.source()["why"])
        self.assertFalse({i["id"]: i for i in rs.collect(env)}["bin.stale.siso-brief"]["auto_fix"])

    def test_wrapper_into_empty_map_folder_and_missing_exec_target(self):
        harness = self.fx.ws / "SISO_Agents" / "siso-harness-lab"
        harness.mkdir(parents=True)
        (self.fx.bin / "siso-task").write_text(
            "#!/bin/sh\n"
            f'export SPEND_LEDGER_DIR="${{SPEND_LEDGER_DIR:-{harness}/.agents/efficiency}}"\n'
            f'exec {self.fx.home}/gone/siso-task "$@"\n')
        (self.fx.bin / "siso-task").chmod(0o755)
        items = [i for i in rs.collect(self.fx.env()) if i["subject"].endswith("siso-task")]
        kinds = {i["id"]: i for i in items}
        self.assertEqual(kinds["bin.wrapper-empty.siso-task"]["severity"], "error")
        self.assertIn("siso-harness-lab", kinds["bin.wrapper-empty.siso-task"]["message"])
        self.assertEqual(kinds["bin.wrapper-missing.siso-task"]["severity"], "error", "exec target")

    def test_tf_release_pinned_behind_local_main(self):
        pinned = "a" * 40
        rel = self.fx.share / "siso" / "token-factory" / "versions" / pinned / "bin"
        rel.mkdir(parents=True)
        (rel / "tf.ts").write_text("// tf\n")
        (self.fx.share / "siso" / "token-factory" / "current").symlink_to(rel.parent)
        (self.fx.bin / "tf").symlink_to(self.fx.share / "siso" / "token-factory" / "current" / "bin" / "tf.ts")
        tfrepo = self.fx.ws / "_data" / "worktrees" / "siso-token-factory" / "main"
        main_sha = make_repo(tfrepo, {"bin/tf.ts": "// tf main\n"}, "https://github.com/sisodias/siso-token-factory.git")[-1]
        item = {i["id"]: i for i in rs.collect(self.fx.env())}["bin.tf-pinned"]
        self.assertEqual(item["detail"], {"pinned": pinned, "main": main_sha,
                                          "compared_with": "~/SISO_Workspace/_data/worktrees/siso-token-factory/main"})


    # ---- the narrow-waist / control-plane tools ----
    def test_managed_set_pins_what_is_installed_today(self):
        tools = rs.managed_tools(REPO)
        self.assertEqual(tools, rs.SISO_OS_TOOLS, "the importable value is the set derived from this checkout")
        self.assertEqual(len(tools), len(set(tools)))
        self.assertLessEqual(set(PINNED_TODAY), set(tools), "a tool installed today stopped being managed")
        self.assertEqual(set(rs.STANDALONE_TOOLS), set(PINNED_TODAY) - set(rs.tools_backed(REPO / "bin")))
        for name in set(tools) - set(PINNED_TODAY):  # added since: a tools-backed bin/siso-* or a marked bin/ entry
            src = rs.tool_source(REPO, name)
            self.assertTrue((name.startswith("siso-") and rs.needs_checkout(src)) or rs.path_mark(src), name)
        # The profile tells agents to run `factory pr`: it is linked (it runs files beside it),
        # and repo-internal runners stay off PATH (ci-run from PATH would test the canonical checkout, not yours).
        self.assertEqual((rs.path_mark(REPO / "bin" / "factory"), rs.needs_checkout(REPO / "bin" / "factory")),
                         ("link", True))
        self.assertIn("factory", set(tools))
        self.assertFalse({"ci-run", "pr-brief.py"} & set(tools))
        for name in tools:
            self.assertTrue(rs.tool_source(REPO, name).is_file(), f"{name} is managed but not on this checkout")
        self.assertFalse(set(tools) & set(rs.EXCLUDE))
        for name in ("siso-codegraph", "siso-codegraph-mcp", "siso-lease-plane", "siso-friction", "siso-control-mcp"):
            self.assertTrue(rs.needs_checkout(REPO / "bin" / name), name)
        self.assertFalse(rs.needs_checkout(REPO / "bin" / "siso-runtime-sync"))

    def plant(self, name, body=LEASE):
        """Merge bin/<name> into the fixture's siso-os main, next to a clean tools/ package."""
        (self.fx.src / "bin" / name).write_text(body)
        (self.fx.src / "bin" / name).chmod(0o755)
        (self.fx.src / "tools" / "control_plane").mkdir(parents=True, exist_ok=True)
        (self.fx.src / "tools" / "control_plane" / "lease_cli.py").write_text("def main():\n    return 0\n")
        git(self.fx.src, "add", "-A")
        git(self.fx.src, "commit", "-q", "-m", f"add {name}")
        git(self.fx.src, "update-ref", "refs/remotes/origin/main", git(self.fx.src, "rev-parse", "HEAD"))
        return self.fx.src.resolve() / "bin" / name

    def test_new_tools_backed_binary_is_managed_without_editing_a_list(self):
        # The 13 Dec failure: a PR adds bin/siso-x that imports tools/ and nobody edits a tuple.
        target = self.plant("siso-x")
        self.assertNotIn("siso-x", rs.SISO_OS_TOOLS, "no hand-written entry exists for it")
        self.assertIn("siso-x", rs.managed_tools(self.fx.src))
        env = self.fx.env()
        self.assertIn("siso-x", env.tools())
        item = {i["id"]: i for i in rs.collect(env)}["bin.missing.siso-x"]
        self.assertTrue(item["auto_fix"])
        self.assertEqual(item.action["kind"], "link")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso-x"), str(target), "linked into ~/.local/bin, not copied")
        self.assertFalse((self.fx.share / "siso-x").exists())
        self.assertEqual(rs.apply(self.fx.env(), dry=False, backup_root=None)["changed"], 0, "second apply no-op")

    def test_each_local_bin_name_has_one_writer(self):
        # runtime-sync, siso-resource-deploy and siso-desktop-release never write the same ~/.local/bin name.
        def load(name):
            loader = importlib.machinery.SourceFileLoader(name.replace("-", "_"), str(REPO / "bin" / name))
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
            loader.exec_module(mod)
            return mod
        deploy = load("siso-resource-deploy")
        writers = {"runtime-sync": set(rs.managed_tools(REPO)) | set(rs.WRAPPER_TOOLS) | {rs.SHIM},
                   "resource-deploy": {"siso-disk", *deploy.TOOL_LINKS, *deploy.PINNED_LINKS}}
        if (REPO / "bin" / "siso-desktop").exists():  # a public copy has neither siso-desktop nor its release tool
            writers["desktop-release"] = set(load("siso-desktop-release").LINKS)
        self.assertIn("siso-launch-preflight", writers["resource-deploy"])
        self.assertIn("gitleaks", writers["resource-deploy"])
        for a, b in itertools.combinations(writers, 2):
            self.assertFalse(writers[a] & writers[b], f"{a} and {b} both write these")

    def test_excluded_binary_is_never_managed_even_if_it_imports_tools(self):
        self.plant("siso-room")  # a real EXCLUDE entry, given a tools/ import it does not have today
        self.assertIn("siso-room", rs.EXCLUDE)
        self.assertTrue(rs.needs_checkout(self.fx.src / "bin" / "siso-room"))
        self.assertNotIn("siso-room", rs.managed_tools(self.fx.src))
        with patch.dict(rs.EXCLUDE, {"siso-x": "test: never link"}):
            self.plant("siso-x")
            self.assertNotIn("siso-x", rs.managed_tools(self.fx.src))
            self.assertNotIn("siso-x", rs.tools_backed(self.fx.src / "bin"))
            ids = self.fx.ids()
            rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertFalse({i for i in ids if i.endswith(("siso-x", "siso-room"))})
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-x"))
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-room"))

    def test_binary_without_a_tools_import_is_not_managed(self):
        self.plant("siso-y", PLAIN)
        self.plant("helper.py", LEASE)  # imports tools/ but is not a bin/siso-* command
        self.assertNotIn("siso-y", rs.managed_tools(self.fx.src))
        self.assertNotIn("helper.py", rs.managed_tools(self.fx.src))
        self.assertFalse({i for i in self.fx.ids() if i.endswith(("siso-y", "helper.py"))})
        # No checkout found: the importable value stands in, it does not grow.
        self.assertEqual(rs.managed_tools(None), rs.STANDALONE_TOOLS)

    def test_marked_entry_of_any_name_is_managed_as_a_link_or_a_copy(self):
        # 13 Dec: bin/factory (bash, not siso-*) was on no machine's PATH although the profile says `factory pr`.
        link_body = ('#!/usr/bin/env bash\n# a fixture command\n# siso-runtime-sync: link (reads files beside it)\n'
                     'cat "$(dirname "$(readlink -f "$0")")/../README"\n')
        target = self.plant("factory-x", link_body)
        copy_src = self.plant("bench-y", "#!/usr/bin/env python3\n# siso-runtime-sync: copy\nprint('self-contained')\n")
        for name in ("factory-x", "bench-y"):
            self.assertNotIn(name, rs.SISO_OS_TOOLS, "no hand-written entry exists for it")
            self.assertIn(name, rs.managed_tools(self.fx.src))
            self.assertIn(name, self.fx.env().tools())
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertEqual(items["bin.missing.factory-x"].action["kind"], "link")
        self.assertEqual(items["bin.missing.bench-y"].action["kind"], "install")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "factory-x"), str(target), "linked, so it finds files beside it")
        live = (self.fx.bin / "bench-y").resolve()
        self.assertNotEqual(live, copy_src.resolve(), "copied, not linked into the checkout")
        self.assertEqual(rs.sha256(live), rs.sha256(copy_src))
        self.assertEqual(rs.apply(self.fx.env(), dry=False, backup_root=None)["changed"], 0, "second apply no-op")

    def test_unmarked_lookalike_late_and_excluded_marks_are_not_managed(self):
        for name, body in (("ci-run-x", PLAIN),
                           ("linked-x", "#!/bin/sh\n# siso-runtime-sync: linked\n"),
                           ("echo-x", "#!/bin/sh\necho '# siso-runtime-sync: link'\n"),
                           ("shim-x", "#!/bin/sh\n# siso-runtime-sync: siso-map shim\n"),
                           ("late-x", "#!/bin/sh\n" + "#\n" * 4200 + "# siso-runtime-sync: link\n")):
            with self.subTest(name):
                self.plant(name, body)
                self.assertIsNone(rs.path_mark(self.fx.src / "bin" / name))
                self.assertNotIn(name, rs.managed_tools(self.fx.src))
        with patch.dict(rs.EXCLUDE, {"factory-z": "test: never link"}):
            self.plant("factory-z", "#!/bin/sh\n# siso-runtime-sync: link\n")
            self.assertNotIn("factory-z", rs.managed_tools(self.fx.src))
            rs.apply(self.fx.env(), dry=False, backup_root=None)
        for name in ("ci-run-x", "linked-x", "echo-x", "shim-x", "late-x", "factory-z"):
            self.assertFalse(os.path.lexists(self.fx.bin / name), name)

    def test_cli_derives_the_set_from_an_unrelated_cwd_without_pythonpath(self):
        self.plant("siso-x")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        with tempfile.TemporaryDirectory() as cwd:
            r = subprocess.run([str(BIN), "apply", "--dry-run", "--json", "--home", str(self.fx.home),
                                "--skip", "daemon", "--skip", "disk"], cwd=cwd, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        acts = [a for a in json.loads(r.stdout)["actions"] if a.get("target", "").endswith("/siso-x")]
        self.assertEqual([a["action"] for a in acts], ["link"], r.stdout)
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-x"), "dry run changes nothing")

    def add_lease_plane(self, dirty_tools=False):
        target = self.plant("siso-lease-plane")
        if dirty_tools:
            (self.fx.src / "tools" / "control_plane" / "lease_cli.py").write_text("def main():\n    return 1\n")
        return target

    def test_capability_install_requires_checkout_map_and_runs_from_unrelated_cwd(self):
        tool = "siso-capabilities"
        live = self.fx.bin / tool
        target = self.plant(tool, (REPO / "bin" / tool).read_text())
        map_file = self.fx.src / "capabilities.json"
        finding = f"bin.missing-data.{tool}"
        self.assertIn(finding, self.fx.ids())
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertFalse(os.path.lexists(live))

        map_file.write_text(json.dumps({"schema": "siso.capabilities/1", "repos": {"kit": {"path": "Projects/kit"}},
                                        "capabilities": {"ui-components": {"owner": "kit", "path": "ui", "entry": "ui/bin/add",
                                                                           "schema": "kit.ui/1"}}}))
        self.assertIn(finding, self.fx.ids(), "an untracked map is not a release input")
        self.plant(tool, target.read_text())
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(live.resolve(), target)
        r = subprocess.run([str(live), "where", "ui-components", "--json"], cwd=self.fx.home,
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["matches"][0]["capability"], "ui-components")
        map_file.unlink()
        self.assertIn(finding, self.fx.ids(), "an existing link must not mask unavailable data")

    def test_missing_package_tool_is_linked_to_the_checkout_not_copied(self):
        target = self.add_lease_plane()
        item = {i["id"]: i for i in rs.collect(self.fx.env())}["bin.missing.siso-lease-plane"]
        self.assertTrue(item["auto_fix"])
        res = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso-lease-plane"), str(target))
        self.assertFalse((self.fx.share / "siso-lease-plane").exists(), "no copy: it could not import tools/")
        self.assertIn("link", [a["action"] for a in res["actions"]])
        self.assertFalse({i for i in self.fx.ids() if i.endswith("siso-lease-plane")})
        self.assertEqual(rs.apply(self.fx.env(), dry=False, backup_root=None)["changed"], 0, "second apply no-op")

    def test_package_tool_managed_or_plain_copy_is_replaced_by_link_with_restore(self):
        target = self.add_lease_plane()
        root = self.fx.share / "siso-lease-plane"
        (root / "scripts").mkdir(parents=True)
        (root / rs.MARKER).touch()
        (root / "scripts" / "siso-lease-plane").write_text(LEASE)
        (self.fx.bin / "siso-lease-plane").symlink_to(root / "scripts" / "siso-lease-plane")
        item = {i["id"]: i for i in rs.collect(self.fx.env())}["bin.stale.siso-lease-plane"]
        self.assertIn("cannot access its checkout dependencies", item["message"])
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso-lease-plane"), str(target))
        # A plain file (same bytes) is backed up, then linked; its restore command puts the file back.
        (self.fx.bin / "siso-lease-plane").unlink()
        (self.fx.bin / "siso-lease-plane").write_text(LEASE)
        res = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual(os.readlink(self.fx.bin / "siso-lease-plane"), str(target))
        entry = json.loads((Path(res["backup_dir"]) / "MANIFEST.json").read_text())["entries"][0]
        subprocess.run(entry["restore"], shell=True, check=True)
        self.assertFalse((self.fx.bin / "siso-lease-plane").is_symlink())
        self.assertEqual((self.fx.bin / "siso-lease-plane").read_text(), LEASE)
        self.assertEqual(target.read_text(), LEASE, "the restore never writes through the link into the checkout")

    def test_dirty_tools_package_blocks_the_link(self):
        self.add_lease_plane(dirty_tools=True)
        item = {i["id"]: i for i in rs.collect(self.fx.env())}["bin.missing.siso-lease-plane"]
        self.assertFalse(item["auto_fix"])
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-lease-plane"))

    # ---- Linux (Omarchy laptop) ----
    def test_source_found_under_siso_omarchy_names(self):
        import shutil
        moved = self.fx.ws / "_data" / "worktrees" / "siso-omarchy" / "main"
        moved.parent.mkdir(parents=True)
        shutil.move(str(self.fx.src), str(moved))
        self.assertEqual(self.fx.env().source()["path"], moved.resolve())
        self.assertTrue(self.fx.env().source()["verified"])
        proj = self.fx.projects / "siso-omarchy"
        shutil.move(str(moved), str(proj))
        self.assertEqual(self.fx.env().source()["path"], proj.resolve())
        # The canonical worktree wins over ~/Projects when both exist.
        make_repo(self.fx.src, {"bin/siso-brief": BRIEF_V2}, OMARCHY)
        self.assertEqual(self.fx.env().source()["path"], self.fx.src.resolve())

    def test_detached_head_at_origin_main_verifies_and_promotes(self):
        git(self.fx.src, "checkout", "-q", "--detach", "HEAD")
        env = self.fx.env()
        self.assertTrue(env.source()["verified"])
        self.assertIn("detached HEAD at origin/main", env.source()["why"])
        res = rs.apply(env, dry=False, backup_root=None)
        self.assertEqual(res["failed"], [])
        self.assertEqual(self.fx.copy.read_text(), BRIEF_V2)
        # Detached HEAD behind origin/main is still rejected.
        (self.fx.src / "bin" / "siso-brief").write_text(BRIEF_V2 + "# v3\n")
        git(self.fx.src, "add", "bin/siso-brief")
        git(self.fx.src, "commit", "-q", "-m", "v3")
        git(self.fx.src, "update-ref", "refs/remotes/origin/main", git(self.fx.src, "rev-parse", "HEAD"))
        git(self.fx.src, "checkout", "-q", "--detach", "HEAD~1")
        stale_env = self.fx.env()
        self.assertFalse(stale_env.source()["verified"])
        self.assertIn("not origin/main", stale_env.source()["why"])
        # A verified ~/.local/share/siso-os-live checkout wins when main checkout is off-main.
        live = self.fx.share / "siso-os-live"
        make_repo(live, {"bin/siso-brief": BRIEF_V2}, OMARCHY)
        git(live, "checkout", "-q", "--detach", "HEAD")
        fallback_env = self.fx.env()
        self.assertEqual(fallback_env.source()["path"], live.resolve())
        self.assertTrue(fallback_env.source()["verified"])

    def test_linux_audit_and_apply_run_end_to_end(self):
        with patch.object(rs.platform, "system", return_value="Linux"), \
             patch.object(rs, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
            env = self.fx.env(skip=("disk",))
            rep = rs.report(env, rs.collect(env), 0.0)
            self.assertTrue(rep["source"]["verified"])
            res = rs.apply(self.fx.env(skip=("disk",)), dry=False, backup_root=None)
        self.assertEqual(res["failed"], [])
        self.assertGreater(res["changed"], 0)

    # ---- Token Factory release (--with-tf), gh and node mocked ----
    def tf_install(self, rev=TF_OLD):
        root = self.fx.share / "siso" / "token-factory"
        rel = root / "versions" / rev
        (rel / "bin").mkdir(parents=True, exist_ok=True)
        (rel / "bin" / "tf.ts").write_text("// tf\n")
        (rel / ".agent-install").write_text(rev + "\n")
        cur = root / "current"
        if os.path.lexists(cur):
            cur.unlink()
        cur.symlink_to(rel)
        if not os.path.lexists(self.fx.bin / "tf"):
            (self.fx.bin / "tf").symlink_to(cur / "bin" / "tf.ts")
        return root

    def fake_tools(self, main=TF_NEW, body=INSTALLER, blob=None, installer_exit=0):
        blob = blob or hashlib.sha1(b"blob %d\0" % len(body) + body).hexdigest()

        def fake_run(argv, **kw):
            self.calls.append(list(argv))
            if argv[:2] == ["gh", "api"]:
                route = argv[2]
                if route == f"repos/{rs.TF_REPO}/commits/main":
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"sha": main}), "")
                if route.startswith(f"repos/{rs.TF_REPO}/contents/{rs.TF_INSTALLER}?ref="):
                    return subprocess.CompletedProcess(argv, 0, json.dumps({
                        "type": "file", "path": rs.TF_INSTALLER, "encoding": "base64", "sha": blob,
                        "content": base64.encodebytes(body).decode()}), "")
                return subprocess.CompletedProcess(argv, 1, "", "HTTP 404")
            if argv[0] == "/fake/node":
                installer, rev = Path(argv[1]), argv[2]
                self.assertEqual(installer.read_bytes(), body, "node runs exactly the verified bytes")
                self.assertEqual(kw["env"]["HOME"], str(self.fx.home))
                if installer_exit == 0:
                    self.tf_install(rev)  # what tf-install-agent.ts does: new release, then swap current
                return subprocess.CompletedProcess(argv, installer_exit, "", "" if installer_exit == 0 else "boom\n")
            raise AssertionError(f"unexpected process: {argv}")
        return patch.multiple(rs, run=fake_run, which=lambda c: {"gh": "/fake/gh", "node": "/fake/node"}.get(c))

    def test_with_tf_dry_run_reports_and_changes_nothing(self):
        root = self.tf_install()
        before = snapshot(self.fx.home)
        with self.fake_tools():
            res = rs.apply(self.fx.env(), dry=True, backup_root=None, with_tf=True)
        self.assertEqual(res["tf"]["status"], "would-promote")
        self.assertEqual((res["tf"]["from_rev"], res["tf"]["to_rev"]), (TF_OLD, TF_NEW))
        self.assertEqual(snapshot(self.fx.home), before)
        self.assertNotIn("/fake/node", [c[0] for c in self.calls], "dry run never starts the installer")
        self.assertEqual(os.readlink(root / "current"), str(root / "versions" / TF_OLD))

    def test_with_tf_apply_promotes_main_atomically_with_restore(self):
        root = self.tf_install()
        with self.fake_tools():
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertEqual(res["tf"]["status"], "promoted", res)
        self.assertEqual(res["failed"], [])
        self.assertEqual((root / "current").resolve(), (root / "versions" / TF_NEW).resolve())
        self.assertTrue((self.fx.bin / "tf").resolve().is_relative_to((root / "versions" / TF_NEW).resolve()))
        entry = next(e for e in json.loads((Path(res["backup_dir"]) / "MANIFEST.json").read_text())["entries"]
                     if e["action"] == "tf-promote")
        subprocess.run(entry["restore"], shell=True, check=True)
        self.assertEqual((root / "current").resolve(), (root / "versions" / TF_OLD).resolve())
        # Already on main: nothing fetched, nothing run.
        self.tf_install(TF_NEW)
        self.calls.clear()
        with self.fake_tools():
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertEqual(res["tf"]["status"], "current")
        self.assertEqual([c[2] for c in self.calls], [f"repos/{rs.TF_REPO}/commits/main"])

    def test_with_tf_rev_pins_an_exact_commit_without_asking_for_main(self):
        self.tf_install()
        rev = "3" * 40
        with self.fake_tools():
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True, tf_rev=rev)
        self.assertEqual(res["tf"]["to_rev"], rev)
        self.assertNotIn(f"repos/{rs.TF_REPO}/commits/main", [c[2] for c in self.calls if c[0] == "gh"])

    def test_with_tf_refuses_tampered_installer_and_failed_install(self):
        root = self.tf_install()
        with self.fake_tools(blob="f" * 40):
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertEqual(res["tf"]["status"], "failed")
        self.assertIn("do not match Git blob", res["failed"][0]["error"])
        self.assertNotIn("/fake/node", [c[0] for c in self.calls])
        with self.fake_tools(installer_exit=1):
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertIn("exited 1: boom", res["failed"][0]["error"])
        self.assertEqual((root / "current").resolve(), (root / "versions" / TF_OLD).resolve())

    def test_with_tf_surfaces_node_error_instead_of_version_banner(self):
        self.tf_install()
        trace = (
            "/tmp/tf/agents.ts:118\n"
            "    throw new Error('Existing skill anchor belongs to another installation.');\n"
            "          ^\n\n"
            "Error: Existing skill anchor belongs to another installation.\n"
            "    at agentSetup (file:///tmp/tf/agents.ts:118:11)\n\n"
            "Node.js v22.23.5\n"
        )
        with self.fake_tools(installer_exit=1):
            real_run = rs.run
            def noisy_node(argv, **kw):
                out = real_run(argv, **kw)
                if argv[0] == "/fake/node":
                    return subprocess.CompletedProcess(argv, 1, "", trace)
                return out
            with patch.object(rs, "run", side_effect=noisy_node):
                res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertIn("Existing skill anchor belongs to another installation.", res["failed"][0]["error"])
        self.assertNotIn("Node.js v22", res["failed"][0]["error"])

    def test_with_tf_skips_without_gh_or_node_and_refuses_unrelated_current(self):
        self.tf_install()
        with patch.object(rs, "which", return_value=None):
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertEqual((res["tf"]["status"], res["tf"]["why"]), ("skipped", "gh and node not on PATH"))
        self.assertEqual(self.calls, [])
        cur = self.fx.share / "siso" / "token-factory" / "current"
        cur.unlink()
        cur.mkdir()
        with self.fake_tools():
            res = rs.apply(self.fx.env(), dry=False, backup_root=None, with_tf=True)
        self.assertEqual(res["tf"]["status"], "failed")
        self.assertIn("not a link", res["failed"][0]["error"])
        self.assertEqual(self.calls, [], "refused before any network call")

    def test_plain_apply_stays_offline_and_cli_flags(self):
        self.tf_install()
        res = rs.apply(self.fx.env(), dry=False, backup_root=None)  # rs.run raises on any process
        self.assertNotIn("tf", res)
        self.assertEqual(self.calls, [])
        buf = io.StringIO()
        with self.fake_tools(), contextlib.redirect_stdout(buf):
            rs.main(["apply", "--dry-run", "--json", "--tf-rev", TF_NEW, "--home", str(self.fx.home),
                     "--skip", "daemon", "--skip", "disk"])
        self.assertEqual(json.loads(buf.getvalue())["tf"]["status"], "would-promote", "--tf-rev implies --with-tf")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            rs.main(["apply", "--tf-rev", "abc123"])

    def test_tf_audit_points_at_with_tf(self):
        self.tf_install()
        tfrepo = self.fx.ws / "_data" / "worktrees" / "siso-token-factory" / "main"
        make_repo(tfrepo, {"bin/tf.ts": "// tf main\n"}, "https://github.com/sisodias/siso-token-factory.git")
        item = {i["id"]: i for i in rs.collect(self.fx.env())}["bin.tf-pinned"]
        self.assertIn("--with-tf", item["repair"])

    # ---- shim ----
    def test_missing_siso_map_shim_created_and_rules_satisfied(self):
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertEqual(items["bin.missing.siso-map"]["severity"], "info")
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        shim = self.fx.bin / "siso-map"
        self.assertTrue(os.access(shim, os.X_OK))
        text = shim.read_text()
        self.assertIn(rs.SHIM_TAG, text)
        self.assertIn(str(self.fx.src.resolve() / "bin" / "siso-map.mjs"), text)
        self.assertEqual(subprocess.run(["sh", "-n", str(shim)]).returncode, 0, "shim is valid sh")
        ids = self.fx.ids()
        self.assertNotIn("bin.missing.siso-map", ids)

    def test_no_shim_planned_or_installed_without_map(self):
        git(self.fx.src, "rm", "bin/siso-map.mjs")
        git(self.fx.src, "commit", "-m", "portable copy")
        git(self.fx.src, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertTrue(self.fx.env().source()["verified"])
        self.assertNotIn("bin.missing.siso-map", self.fx.ids())
        rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertFalse(os.path.lexists(self.fx.bin / "siso-map"))

    def test_shim_not_installed_when_siso_map_already_on_path(self):
        other = Path(self._td.name) / "sysbin"
        other.mkdir()
        (other / "siso-map").write_text("#!/bin/sh\n")
        (other / "siso-map").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{other}:/usr/bin:/bin"}):
            self.assertNotIn("bin.missing.siso-map", self.fx.ids())

    # ---- rules untouched (siso-seats owns seat instruction files) ----
    def test_seat_rule_files_are_never_audited_or_modified(self):
        claude = self.fx.home / ".claude" / "CLAUDE.md"
        codex = self.fx.home / ".codex" / "AGENTS.md"
        before_claude, before_codex = claude.read_text(), codex.read_text()
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        self.assertFalse([k for k in items if k.startswith("rules.")])
        res = rs.apply(self.fx.env(), dry=False, backup_root=Path(self._td.name) / "bk")
        self.assertFalse([a for a in res["actions"] if a["action"] == "dedupe"])
        self.assertEqual(claude.read_text(), before_claude)
        self.assertEqual(codex.read_text(), before_codex)

    def test_private_paths_never_checked(self):
        (self.fx.home / ".codex" / "AGENTS.md").write_text("See ~/SISO_Workspace/.credentials/x.env and ~/personal/x.\n")
        msgs = " ".join(i["message"] for i in rs.collect(self.fx.env()))
        self.assertNotIn(".credentials", msgs)
        self.assertNotIn("personal", msgs)

    # ---- the private overlay ----
    def overlaid(self, values):
        """The fixture's checkout with this overlay, and the environment as a fleet machine has it."""
        file = self.fx.src / rs.OVERLAY
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(values if isinstance(values, str) else json.dumps(values))
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("SISO_OVERLAY", None)
        return file

    def test_overlay_adds_a_folder_of_tools_and_off_leaves_bin_alone(self):
        self.overlaid({"tool_dirs": ["more/bin"]})
        extra = self.fx.src / "more" / "bin" / "extra-x"
        extra.parent.mkdir(parents=True)
        extra.write_text("#!/bin/sh\n# siso-runtime-sync: copy\n")
        self.assertEqual(rs.tool_dirs(self.fx.src), ("bin", "more/bin"))
        self.assertIn("extra-x", rs.managed_tools(self.fx.src))
        self.assertEqual(rs.tool_source(self.fx.src, "extra-x"), extra)
        for off in ("0", "none", ""):
            with self.subTest(off), patch.dict(os.environ, SISO_OVERLAY=off):
                self.assertEqual(rs.tool_dirs(self.fx.src), ("bin",))
                self.assertNotIn("extra-x", rs.managed_tools(self.fx.src))

    def test_overlay_keeps_the_audit_out_of_more_folders(self):
        (self.fx.bin / "siso-task").write_text(f'#!/bin/sh\nexec {self.fx.home}/Walled_Workspace/bin/siso-task "$@"\n')
        self.overlaid({"private_segments": ["Walled_Workspace"]})
        self.assertNotIn("bin.wrapper-missing.siso-task", self.fx.ids())
        with patch.dict(os.environ, SISO_OVERLAY="0"):
            self.assertIn("bin.wrapper-missing.siso-task", self.fx.ids())

    def test_overlay_named_by_the_environment_is_a_file_a_folder_or_a_checkout(self):
        file = self.overlaid({"tool_dirs": ["more/bin"]})
        for place in (file, file.parent, self.fx.src):
            with self.subTest(place), patch.dict(os.environ, SISO_OVERLAY=str(place)):
                self.assertEqual(rs.tool_dirs(None), ("bin", "more/bin"))
        self.assertEqual(rs.tool_dirs(None), ("bin",), "no checkout and no environment: nothing to read")

    def test_unusable_overlay_is_an_error_not_an_empty_one(self):
        for text in ("{not json", "[]"):
            with self.subTest(text):
                self.overlaid(text)
                with self.assertRaisesRegex(ValueError, "bin-siso-runtime-sync.json is not"):
                    rs.managed_tools(self.fx.src)

    # ---- apply guarantees ----
    def test_dry_run_changes_nothing(self):
        (self.fx.bin / "siso-find").unlink()
        before = snapshot(self.fx.home)
        res = rs.apply(self.fx.env(), dry=True, backup_root=None)
        self.assertGreaterEqual(res["planned"], 3)
        self.assertEqual(res["changed"], 0)
        self.assertIsNone(res["backup_dir"])
        self.assertEqual(snapshot(self.fx.home), before)
        self.assertFalse((self.fx.home / ".local" / "state").exists())

    def test_second_apply_is_a_no_op(self):
        first = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertGreaterEqual(first["changed"], 2)
        before = snapshot(self.fx.home)
        second = rs.apply(self.fx.env(), dry=False, backup_root=None)
        self.assertEqual((second["planned"], second["changed"], second["backup_dir"]), (0, 0, None))
        self.assertEqual(snapshot(self.fx.home), before)
        self.assertFalse([i for i in rs.collect(self.fx.env()) if i["auto_fix"]])

    def test_concurrent_edit_aborts_that_action(self):
        items = {i["id"]: i for i in rs.collect(self.fx.env())}
        action = items["bin.stale.siso-brief"].action
        self.fx.copy.write_text("someone else wrote this\n")
        backup = rs.Backup(self.fx.env(), Path(self._td.name) / "bk")
        with self.assertRaises(OSError):
            rs.do_action(action, self.fx.env(), backup, dry=False)
        self.assertEqual(self.fx.copy.read_text(), "someone else wrote this\n")

    # ---- checkouts ----
    def test_json_schema_is_stable(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = rs.main(["audit", "--json", "--home", str(self.fx.home), "--skip", "daemon", "--skip", "disk"])
        rep = json.loads(buf.getvalue())
        self.assertEqual(code, 1, "errors present -> exit 1")
        self.assertEqual(set(rep), {"schema", "generated_at", "host", "home", "source", "summary", "auto_fixable",
                                    "elapsed_ms", "items"})
        self.assertEqual(rep["schema"], "siso-runtime-sync/1")
        self.assertEqual(set(rep["summary"]), {"error", "warn", "info"})
        self.assertTrue(rep["source"]["verified"])
        for item in rep["items"]:
            self.assertLessEqual({"id", "category", "severity", "subject", "message", "repair", "auto_fix"}, set(item))
            self.assertLessEqual(set(item), {"id", "category", "severity", "subject", "message", "repair", "auto_fix",
                                             "detail"})
            self.assertIn(item["severity"], ("error", "warn", "info"))
            self.assertIn(item["category"], rs.CATEGORIES)
        self.assertEqual(rep["summary"]["error"], sum(i["severity"] == "error" for i in rep["items"]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rs.main(["apply", "--dry-run", "--json", "--home", str(self.fx.home), "--skip", "daemon", "--skip", "disk"])
        res = json.loads(buf.getvalue())
        self.assertEqual(set(res), {"schema", "dry_run", "planned", "changed", "actions", "failed", "backup_dir",
                                    "remaining", "elapsed_ms"})

    def test_det_test_shims_are_managed_copy_tools(self):
        shims = ("siso-ui", "siso-ui-fuzz", "siso-api-fuzz", "siso-formal", "siso-tools-doctor")
        tools = set(rs.managed_tools(REPO))
        for name in shims:
            self.assertIn(name, tools)
            self.assertEqual(rs.path_mark(REPO / "bin" / name), "copy")
            r = subprocess.run([str(REPO / "bin" / name), "--help"], capture_output=True, text=True,
                               env={**os.environ, "SISO_BEDROCK": str(self.fx.home / "missing-bedrock")})
            self.assertEqual(r.returncode, 2, f"{name}: {r.stdout} {r.stderr}")
            self.assertIn(f"{name}: missing", r.stderr)

    def test_cli_runs_as_script(self):
        r = subprocess.run([str(BIN), "apply", "--help"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--with-tf", r.stdout)


if __name__ == "__main__":
    unittest.main()
