"""Tests for bin/git-tidy, on real throwaway repositories. Run: python3 -m unittest bin.tests.test_git_tidy"""
import os, re, shutil, subprocess, tempfile, time, unittest
from pathlib import Path

TOOL = Path(__file__).resolve().parents[1] / 'git-tidy'
VERSION = tuple(map(int, re.search(r'(\d+)\.(\d+)', subprocess.check_output(['git', 'version'], text=True)).groups()))


class GitTidy(unittest.TestCase):
    partial = None  # a partial clone with its 60 fetches, built by the first test that needs one

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.env = dict(os.environ, HOME=str(self.home), GIT_CONFIG_NOSYSTEM='1', GIT_NO_LAZY_FETCH='1',
                        GIT_AUTHOR_NAME='t', GIT_AUTHOR_EMAIL='t@t', GIT_COMMITTER_NAME='t', GIT_COMMITTER_EMAIL='t@t')
        self.origin, self.clone = self.home / 'origin', self.home / 'Projects/one'
        self.git('init', '-q', '-b', 'main', self.origin)
        self.git('-C', self.origin, 'config', 'uploadpack.allowFilter', 'true')
        self.commit(0)

    def git(self, *args):
        # maintenance.auto: a commit's background tidy-up costs as much as the commit, and its lock vanishes while a repo is copied
        return subprocess.check_output(['git', '-c', 'maintenance.auto=false', *map(str, args)], text=True, env=self.env, stderr=subprocess.PIPE)

    def commit(self, n):
        (self.origin / 'file').write_text(f'{n}\n' * 50)
        self.git('-C', self.origin, 'add', 'file')
        self.git('-C', self.origin, 'commit', '-qm', n)

    def clone_origin(self, *options):
        self.git('clone', '-q', *options, f'file://{self.origin}', self.clone)

    def fast_import(self, repo, ref, extra=lambda n: ''):
        """60 commits on top of ref from one process, each closed by a checkpoint."""
        stream = ''
        for n in range(1, 61):
            body = f'{n}\n' * 50
            parent = f'from {ref}^0\n' if n == 1 else ''
            stream += (f'commit {ref}\nmark :{n}\ncommitter t <t@t> now\ndata {len(str(n))}\n{n}\n{parent}'
                       f'M 100644 inline file\ndata {len(body)}\n{body}\n{extra(n)}checkpoint\n')
        subprocess.run(['git', '-C', repo, '-c', 'fastimport.unpackLimit=1', 'fast-import', '--quiet', '--date-format=now'],
                       input=stream, text=True, env=self.env, check=True, capture_output=True)

    def fetched(self, *clone_options):
        """A clone with a pack for each of 60 fetches, as our machines build up: written here without the fetches."""
        self.clone_origin(*clone_options)
        self.fast_import(self.clone, 'refs/remotes/origin/main')
        self.assertGreater(len(self.packs()), 50)

    def fetched_partial(self):
        """Promisor packs only come from real fetches, so do those once and give each test a copy."""
        if not GitTidy.partial:
            temp = tempfile.TemporaryDirectory()
            self.addClassCleanup(temp.cleanup)
            built = Path(temp.name)
            shutil.copytree(self.origin, built / 'origin')
            clone = built / 'Projects/one'
            self.git('clone', '-q', '--filter=blob:none', '--no-checkout', f'file://{built}/origin', clone)
            self.fast_import(built / 'origin', 'refs/heads/main', lambda n: f'reset refs/step/{n}\nfrom :{n}\n\n')
            for n in range(1, 61):
                self.git('-C', clone, '-c', 'fetch.unpackLimit=1', 'fetch', '-q', 'origin', f'refs/step/{n}:refs/remotes/origin/main')
            GitTidy.partial = built
        shutil.rmtree(self.origin)
        shutil.copytree(GitTidy.partial, self.home, dirs_exist_ok=True)
        config = self.clone / '.git/config'
        config.write_text(config.read_text().replace(str(GitTidy.partial), str(self.home)))
        self.assertGreater(len(self.packs()), 50)

    def packs(self, kind='pack'):
        return list((self.clone / '.git/objects/pack').glob(f'*.{kind}'))

    def objects(self):
        return sorted(self.git('-C', self.clone, 'cat-file', '--batch-all-objects', '--batch-check').splitlines())

    def run_tool(self, *args, **env):
        return subprocess.run([TOOL, *map(str, args)], env={**self.env, **env}, capture_output=True, text=True)

    def test_joins_the_packs_and_keeps_every_object_even_unreachable_ones(self):
        self.fetched()
        (self.clone / 'note').write_text('never committed')
        self.git('-C', self.clone, 'hash-object', '-w', 'note')
        self.git('-C', self.clone, 'update-ref', '-d', 'refs/remotes/origin/main')   # leaves 60 commits unreachable
        before = self.objects()
        done = self.run_tool()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(done.stdout, r'packs to [1-4]\n')
        self.assertLess(len(self.packs()), 5)
        self.assertEqual(self.objects(), before)

    def test_does_not_copy_in_what_the_store_borrows_from_another_one(self):
        (self.origin / 'big').write_bytes(os.urandom(300_000))
        self.git('-C', self.origin, 'add', 'big')
        self.git('-C', self.origin, 'commit', '-qm', 'big')
        lender = self.home / 'lender'
        self.git('clone', '-q', f'file://{self.origin}', lender)
        self.fetched('--reference', lender)
        self.assertIn(' 300000', self.git('-C', self.clone, 'cat-file', '--batch-all-objects', '--batch-check'))
        self.assertEqual(self.run_tool().returncode, 0)
        self.assertLess(len(self.packs()), 5)
        self.assertLess(sum(p.stat().st_size for p in self.packs()), 100_000)
        self.git('-C', self.clone, 'fsck')

    @unittest.skipIf(VERSION < (2, 54), 'this Git cannot tidy a partial clone')
    def test_a_partial_clone_stays_partial(self):
        self.fetched_partial()
        before = self.objects()
        self.assertFalse([o for o in before if ' blob ' in o])
        self.assertEqual(self.run_tool().returncode, 0)
        self.assertLess(len(self.packs()), 5)
        self.assertTrue(self.packs('promisor'))
        self.assertEqual(self.objects(), before)
        self.git('-C', self.clone, 'fsck', '--connectivity-only')

    def test_an_old_git_leaves_a_partial_clone_alone_and_says_so(self):
        self.fetched_partial()
        count = len(self.packs())
        old = self.home / 'old-git'
        old.mkdir()
        (old / 'git').write_text('#!/bin/sh\necho git version 2.39.5\n')
        (old / 'git').chmod(0o755)
        done = self.run_tool(PATH=f"{old}:{os.environ['PATH']}")
        self.assertIn('Git 2.39 cannot tidy a partial clone safely', done.stdout)
        self.assertEqual(len(self.packs()), count)

    def test_removes_only_files_whose_writer_died_days_ago(self):
        self.clone_origin()
        objects = self.clone / '.git/objects'
        for name, age in (('pack/tmp_pack_dead', 3 * 86400), ('pack/tmp_pack_live', 60), ('maintenance.lock', 3 * 86400)):
            (objects / name).write_text('x')
            os.utime(objects / name, (time.time() - age,) * 2)
        self.assertEqual(self.run_tool().stdout, '')
        self.assertEqual([p.name for p in objects.rglob('tmp_*')], ['tmp_pack_live'])
        self.assertFalse((objects / 'maintenance.lock').exists())

    def test_runs_once_a_day_unless_told_to(self):
        self.assertEqual(self.run_tool().returncode, 0)
        self.fetched()
        self.assertEqual(self.run_tool().stdout, '')
        self.assertGreater(len(self.packs()), 50)
        self.assertIn('packs to', self.run_tool('--force').stdout)

    def test_a_failed_repack_fails_the_run(self):
        self.fetched()
        broken = self.packs()[0]
        broken.chmod(0o644)
        broken.write_bytes(b'broken')
        done = self.run_tool(self.clone / '.git')
        self.assertEqual(done.returncode, 1)
        self.assertIn('FAILED', done.stdout)


if __name__ == '__main__':
    unittest.main()
