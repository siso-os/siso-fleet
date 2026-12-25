"""laptop-cap-guard: under memory stall it ends the agents' biggest process, never an agent's own claude/codex process, and
ends nothing when no process is big enough (23 Dec: oomd was ending whole agent sessions, one holding 59 MB)."""
import importlib.machinery, importlib.util, os, signal, tempfile, unittest
from unittest import mock

PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "laptop-cap-guard")
MB = 2 ** 20


def load(root, proc, **env):
    env = {"LAPTOP_CAP_CGROUP": root, "LAPTOP_CAP_GUARD_PROC": proc, "LAPTOP_CAP_GUARD_INTERVAL": "1",
           "LAPTOP_CAP_GUARD_COOLDOWN": "0", "HOME": root, **env}
    with mock.patch.dict(os.environ, env):
        loader = importlib.machinery.SourceFileLoader("guard", PATH)
        mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("guard", loader))
        loader.exec_module(mod)
    return mod


def world(procs, cur=1000 * MB, cap=6000 * MB):
    """procs: {pid: (comm, MB)} placed in two agent scopes of the agents' slice."""
    root = tempfile.mkdtemp(); proc = os.path.join(root, "proc")
    agents = os.path.join(root, "app.slice/app-t3code.slice/app-t3code-agents.slice")
    for i, scope in enumerate(("a/t3code-claude-1.scope", "a/t3code-claude-2.scope")):
        os.makedirs(os.path.join(agents, scope))
        pids = [str(p) for n, p in enumerate(procs) if n % 2 == i]
        open(os.path.join(agents, scope, "cgroup.procs"), "w").write("\n".join(pids) + "\n")
    for f, v in (("memory.current", cur), ("memory.max", cap)):
        open(os.path.join(agents, f), "w").write(f"{v}\n")
    for pid, (comm, mb) in procs.items():
        d = os.path.join(proc, str(pid)); os.makedirs(d)
        open(os.path.join(d, "comm"), "w").write(comm + "\n")
        open(os.path.join(d, "cmdline"), "wb").write(comm.encode() + b"\0--run\0")
        open(os.path.join(d, "status"), "w").write(f"Name:\t{comm}\nRssAnon:\t{mb * 1024} kB\nVmSwap:\t0 kB\n")
    return root, proc


class Pick(unittest.TestCase):
    def test_never_an_agents_own_process_even_when_it_is_the_biggest(self):
        root, proc = world({10: ("claude", 3000), 11: ("node", 700), 12: ("codex", 2500), 13: ("chrome", 900)})
        g = load(root, proc)
        self.assertEqual(g.pick()[0], 13)

    def test_only_agents_are_looked_at(self):
        root, proc = world({10: ("claude", 300), 11: ("node", 500)})
        os.makedirs(os.path.join(proc, "99")); open(os.path.join(proc, "99", "comm"), "w").write("zen\n")
        open(os.path.join(proc, "99", "status"), "w").write("RssAnon:\t9000000 kB\nVmSwap:\t0 kB\n")
        self.assertEqual(load(root, proc).pick()[0], 11)

    def test_small_processes_are_left_alone_unless_the_slice_is_near_its_cap(self):
        root, proc = world({10: ("claude", 300), 11: ("node", 120)}, cur=1000 * MB)
        g = load(root, proc); self.assertFalse(g.worth_ending(g.pick()))
        root, proc = world({10: ("claude", 300), 11: ("node", 120)}, cur=5400 * MB)
        g = load(root, proc); self.assertTrue(g.worth_ending(g.pick()))

    def test_nothing_but_agents_is_nothing_to_end(self):
        root, proc = world({10: ("claude", 3000), 12: ("codex", 2500)}, cur=5900 * MB)
        g = load(root, proc); self.assertIsNone(g.pick()); self.assertFalse(g.worth_ending(g.pick()))


class Loop(unittest.TestCase):
    def drive(self, stalls, procs, **env):
        """Run the loop over a list of cumulative stall readings (microseconds); returns the pids it signalled."""
        root, proc = world(procs, cur=800 * MB)
        g = load(root, proc, **env)
        readings = iter(stalls); sent = []

        def reading(path=None):
            try:
                return next(readings)
            except StopIteration:
                raise KeyboardInterrupt
        with mock.patch.object(g, "full_stall_us", reading), mock.patch.object(g.time, "sleep"), \
                mock.patch.object(g.os, "kill", lambda pid, sig: sent.append((pid, sig))), mock.patch.object(g, "log"):
            try:
                g.run()
            except KeyboardInterrupt:
                pass
        return sent

    def test_three_stalled_looks_in_a_row_end_the_biggest_process_only(self):
        # 1 s looks: 600000 us stalled per look = 60%
        s = self.drive([0, 6e5, 12e5, 18e5, 18e5], {10: ("claude", 3000), 11: ("node", 900), 12: ("chrome", 500)})
        self.assertEqual(s, [(11, signal.SIGKILL)])

    def test_a_short_stall_ends_nothing(self):
        s = self.drive([0, 6e5, 12e5, 12e5, 18e5, 18e5], {10: ("claude", 3000), 11: ("node", 900)})
        self.assertEqual(s, [])

    def test_a_stall_with_no_big_process_ends_nothing(self):
        s = self.drive([0, 6e5, 12e5, 18e5, 24e5], {10: ("claude", 3000), 11: ("node", 90)})
        self.assertEqual(s, [])


if __name__ == "__main__":
    unittest.main()
