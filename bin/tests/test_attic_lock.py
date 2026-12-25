"""The siso-os attic lock (5 Dec 2026): hand-written maps, plans, repo-map round outputs, stale research and the
seat-settings hand copies were retired (MANIFEST in ~/SISO_Workspace/_data/archive/2026-12-05-siso-os-attic/), and this
fails the day one of them comes back. Ceilings only go down: raising one means editing it here in the same commit, with
a DECISIONS row that quotes the old and new number. The cap on the number of files (510) went on 22 Dec 2026: the repo
passed it within a week, reached 1,308, and the check sat on CI's known-red list, so it stopped nothing."""
import os, re, subprocess, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PRIVATE = os.path.isdir(os.path.join(ROOT, 'factory'))   # a public copy has no factory/; where it is, a missing file still fails
MAX_TOP_DOCS = 6           # AGENTS, ARCHITECTURE, DUMB-THINGS, EDGE-CASES, MAC-TO-OMARCHY, README
MAX_DECISIONS_LINES = 300  # older rows roll to the archive
RETIRED_DOCS = ('PLAN', 'CONSOLIDATION', 'REWRITE', 'LEVERAGE', 'REPO-MAP', 'SISO-OS-PRODUCT', 'STACK', 'AGENT-HARNESS')
DEBRIS = re.compile(r'\.bak($|[-.])|\.siso-backup-\d+$', re.I)


def tracked():
    out = subprocess.run(['git', '-C', ROOT, 'ls-files'], capture_output=True, text=True, check=True)
    return [p for p in out.stdout.splitlines() if p and os.path.exists(os.path.join(ROOT, p))]


class AtticLock(unittest.TestCase):
    def setUp(self):
        self.files = tracked()

    def test_top_level_docs(self):
        top = sorted(p for p in self.files if '/' not in p and p.endswith('.md'))
        self.assertLessEqual(len(top), MAX_TOP_DOCS, f'top-level docs: {top}')

    def test_no_retired_plan_or_map_and_no_backup_copies(self):
        back = [p for p in self.files if '/' not in p and p.rsplit('.', 1)[0].upper().startswith(RETIRED_DOCS)]
        self.assertEqual(back, [], 'a retired plan or hand-written map came back; it lives in git history')
        self.assertEqual([p for p in self.files if DEBRIS.search(p)], [], 'backups live in git history')

    def test_no_seat_settings_hand_copy(self):
        # install.sh copies files/ onto the machine, so a repo copy of a seat's settings re-wires whatever it held.
        copies = [p for p in self.files if re.match(r'files/home/(\.claude|\.config/claude-[^/]+)/settings\.json$', p)]
        self.assertEqual(copies, [], 'the stack installer writes seat settings; a hand copy drifts')
        if not PRIVATE:
            self.skipTest('no manifest.txt in a public copy')
        manifest = open(os.path.join(ROOT, 'manifest.txt')).read()
        self.assertNotRegex(manifest, r'(?m)^~/(\.claude|\.config/claude-[^/\s]+)/settings\.json\b')

    @unittest.skipUnless(PRIVATE, 'no factory/ in a public copy')
    def test_decisions_rolls_over(self):
        with open(os.path.join(ROOT, 'factory/DECISIONS.md')) as f:
            self.assertLessEqual(sum(1 for _ in f), MAX_DECISIONS_LINES, 'roll old DECISIONS rows to the archive')


if __name__ == '__main__':
    unittest.main()
