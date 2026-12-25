"""Search over a partial checkout, and what must not come back: retired repos, written copies, the same code twice."""
import os, shutil, subprocess, sys, tempfile, unittest
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tools'), HERE]
sys.dont_write_bytecode = True

from codegraph import absent, cli, config, db as dbm, dead, indexer, query  # noqa: E402

DESK = 'export function openDesk(name: string) {\n  const desk = { name };\n  return desk;\n}\n'
MENU = "import { openDesk } from '../desk/desk';\nexport function openMenu() {\n  return openDesk('menu');\n}\n"


def git(root, *args):
    return subprocess.run(['git', '-C', root, '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args], check=True,
                          capture_output=True, text=True).stdout


def write(root, rel, text):
    path = os.path.join(root, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


class PartialCheckout(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, 'siso')
        os.makedirs(self.root)
        git(self.root, 'init', '-q', '-b', 'main')
        self.commit({'menu/menu.ts': MENU, 'desk/desk.ts': DESK, 'desk/notes.md': 'long notes\n', 'README.md': 'x\n'})
        git(self.root, 'sparse-checkout', 'set', '--cone', 'menu')
        self.assertFalse(os.path.exists(os.path.join(self.root, 'desk')))
        self.con = dbm.connect(os.path.join(self.tmp, 'index', 'i.sqlite'))
        self.addCleanup(self.con.close)
        self.kept = os.path.join(self.tmp, 'index', 'absent', 'siso', 'desk', 'desk.ts')

    def commit(self, files, root=None):
        for rel, text in files.items():
            write(root or self.root, rel, text)
        git(root or self.root, 'add', '--sparse', '-A')
        git(root or self.root, 'commit', '-qm', 'x')

    def index(self, *repos):
        return indexer.index(self.con, [{'name': 'siso', 'root': self.root, 'include': []}, *repos], untracked='always')

    def find(self, name, cwd=None):
        return [r['loc'] for r in query.with_cwd(self.con, cwd, query.find, name)['results']]

    def test_code_the_checkout_leaves_out_is_found_read_and_followed(self):
        self.index()
        self.assertEqual(self.find('openDesk'), ['siso:desk/desk.ts:1-4'])
        cut = query.slice_(self.con, 'siso:desk/desk.ts:openDesk')
        self.assertIn('const desk = { name };', cut['code'])
        self.assertEqual(cut['abspath'], os.path.join(self.root, 'desk/desk.ts'))   # never the kept copy: it is not for editing
        hit = query.blast(self.con, 'siso', 'desk/desk.ts')
        self.assertIn('menu/menu.ts', str(hit))
        self.assertFalse(os.path.exists(os.path.join(os.path.dirname(self.kept), 'notes.md')))   # code only
        self.assertEqual(query.coverage(self.con, [{'name': 'siso', 'root': self.root}])['code_coverage_pct'], 100.0)
        self.assertEqual(self.index()['updated'], 0)   # nothing moved: nothing is read again

    def test_a_mention_in_a_left_out_file_keeps_code_alive(self):
        self.commit({'desk/run.sh': '#!/bin/sh\nnode menu/nightly-count.mjs\n', 'menu/nightly-count.mjs': 'export const n = 1;\n'})
        git(self.root, 'sparse-checkout', 'reapply')
        self.assertFalse(os.path.exists(os.path.join(self.root, 'desk/run.sh')))
        self.index()
        self.assertEqual([f['relpath'] for f in dead.dead(self.con, repo='siso')['orphan_files']], ['menu/menu.ts'])

    def test_it_follows_main_and_lets_go_of_what_is_deleted_or_checked_out(self):
        self.index()
        lane = os.path.join(self.tmp, 'lane')
        git(self.root, 'worktree', 'add', '-q', '-b', 'work', lane)
        git(lane, 'sparse-checkout', 'disable')
        self.commit({'desk/desk.ts': DESK + 'export function closeDesk() {\n  return null;\n}\n'}, lane)
        git(self.root, 'merge', '-q', '--ff-only', 'work')
        self.index()
        self.assertEqual(self.find('closeDesk'), ['siso:desk/desk.ts:5-7'])
        git(self.root, 'sparse-checkout', 'add', 'desk')
        self.index()
        self.assertFalse(os.path.exists(self.kept))
        self.assertEqual(self.find('closeDesk'), ['siso:desk/desk.ts:5-7'])
        os.remove(os.path.join(self.root, 'desk/desk.ts'))   # deleted by hand, not left out
        self.index()
        self.assertEqual(self.find('openDesk'), [])

    def test_a_partial_lane_behind_main_does_not_hide_what_it_leaves_out(self):
        lane = os.path.join(self.tmp, 'lane')
        git(self.root, 'worktree', 'add', '-q', '-b', 'work', lane)
        git(lane, 'sparse-checkout', 'set', '--cone', 'menu')
        self.commit({'desk/desk.ts': DESK.replace('desk;', 'desk; // newer')})
        git(self.root, 'sparse-checkout', 'reapply')
        self.index()
        self.assertFalse(os.path.exists(os.path.join(lane, 'desk')))
        self.assertEqual(self.find('openDesk', cwd=lane), ['siso:desk/desk.ts:1-4'])

    def test_a_clone_without_the_contents_asks_for_them_once(self):
        git(self.root, 'sparse-checkout', 'disable')
        git(self.root, 'config', 'uploadpack.allowFilter', 'true')
        git(self.root, 'config', 'uploadpack.allowAnySHA1InWant', 'true')
        thin = os.path.join(self.tmp, 'thin')
        subprocess.run(['git', 'clone', '-q', '--filter=blob:none', '--sparse', 'file://' + self.root, thin], check=True,
                       capture_output=True)
        self.root = thin
        self.assertFalse(os.path.exists(os.path.join(thin, 'desk')))
        self.index()
        self.assertEqual(self.find('openDesk'), ['siso:desk/desk.ts:1-4'])

    def test_offline_the_rest_still_works_and_the_next_run_tries_again(self):
        with patch.object(absent.subprocess, 'run', side_effect=self.no_checkout(subprocess.run)):
            self.index()
        self.assertEqual((self.find('openDesk'), self.find('openMenu')), ([], ['siso:menu/menu.ts:2-4']))
        self.index()
        self.assertEqual(self.find('openDesk'), ['siso:desk/desk.ts:1-4'])

    def test_a_nearly_full_disk_keeps_the_old_index(self):
        self.index()
        self.commit({'menu/late.ts': 'export function lateOne() {\n  return 1;\n}\n'})
        with patch.object(indexer, 'MIN_FREE', 1 << 80):
            self.assertTrue(self.index()['disk_full'])
        self.assertEqual((self.find('lateOne'), self.find('openDesk')), ([], ['siso:desk/desk.ts:1-4']))
        self.index()
        self.assertEqual(self.find('lateOne'), ['siso:menu/late.ts:1-3'])

    @staticmethod
    def no_checkout(real):
        return lambda cmd, *a, **kw: real(['false'], stdout=-3) if 'checkout-index' in cmd else real(cmd, *a, **kw)

    def other(self, name, files):
        root = os.path.join(self.tmp, name)
        os.makedirs(root)
        git(root, 'init', '-q', '-b', 'main')
        self.commit(files, root)
        return {'name': name, 'root': root, 'include': []}

    def test_a_retired_or_removed_repo_leaves_the_index_by_itself(self):
        old, gone, asleep = (self.other(n, {n + '.py': 'def only_in_%s():\n    return 1\n' % n}) for n in ('old', 'gone', 'asleep'))
        with patch.object(config, 'retired_names', return_value=set()):
            self.index(old, gone, asleep)
        shutil.rmtree(gone['root'])
        with patch.object(config, 'retired_names', return_value={'old'}):
            self.assertEqual(self.index()['pruned'], ['gone', 'old'])
        self.assertEqual([self.find('only_in_' + n) for n in ('old', 'gone')], [[], []])
        self.assertEqual(self.find('only_in_asleep'), ['asleep:asleep.py:1-2'])   # on disk and not retired: it stays

    def test_a_copy_a_script_writes_is_not_a_result_and_the_same_code_is_one_result(self):
        self.commit({'.gitattributes': 'menu/built/** linguist-generated\n', 'menu/built/desk.ts': DESK})
        twin = self.other('twin', {'lib/desk.ts': DESK, 'lib/other.ts': DESK.replace('desk;', 'null;')})
        self.index(twin)
        got = query.find(self.con, 'openDesk')
        self.assertEqual([(r['loc'], r.get('copies')) for r in got['results']],
                         [('siso:desk/desk.ts:1-4', ['twin:lib/desk.ts:1-4']), ('twin:lib/other.ts:1-4', None)])
        self.assertIn('same code: twin:lib/desk.ts:1-4', cli.fmt_find(got))


class Registry(unittest.TestCase):
    def test_siso_is_indexed_whole_from_the_lane_the_mini_keeps_current(self):
        with tempfile.TemporaryDirectory() as tmp:
            for lane in ('main', 'live'):
                root = os.path.join(tmp, 'siso', lane)
                os.makedirs(root)
                git(root, 'init', '-q', '-b', 'main')
                write(root, 'a.py', 'A = 1\n')
                git(root, 'add', '-A')
                git(root, 'commit', '-qm', 'x')
            with patch.object(config, 'WT', tmp), patch.object(config, 'HOME', tmp):
                self.assertEqual([(r['name'], os.path.basename(r['root']), r['include']) for r in config.default_registry()],
                                 [('siso', 'live', [])])


if __name__ == '__main__':
    unittest.main()
