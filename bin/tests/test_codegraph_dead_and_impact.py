"""Offline tests for siso-codegraph dead-code analysis, impact-tests, token-factory discovery, and MCP tools.

Run: python3 -B -m unittest discover -s bin/tests -p 'test_codegraph*.py' -v
Everything runs on throwaway repos in a temp folder and a temp SQLite DB: no network, no real SISO checkouts,
nothing written to the vault or user cache.
"""
import json, os, shutil, subprocess, sys, tempfile, unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(ROOT, 'tools'))
sys.dont_write_bytecode = True

from codegraph import config, db as dbm, dead, indexer, mcp, query  # noqa: E402

CLI = os.path.join(ROOT, 'bin', 'siso-codegraph.py')
MCP = os.path.join(ROOT, 'bin', 'siso-codegraph-mcp.py')


def write(root, rel, text, mode=None):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, 'w' if isinstance(text, str) else 'wb') as f:
        f.write(text)
    if mode:
        os.chmod(p, mode)
    return p


def git(root, *args):
    subprocess.run(
        ['git', '-C', root] + list(args),
        check=True,
        capture_output=True,
        env={
            **os.environ,
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@example.com',
        },
    )


def _py_body(name, lines=18, extra_call=None):
    rows = ['def %s(items):' % name]
    rows.append('    acc = 0')
    for i in range(lines - 4):
        rows.append('    acc += len(items) + %d' % i)
    if extra_call:
        rows.append('    acc += %s' % extra_call)
    rows.append('    return acc')
    return '\n'.join(rows) + '\n'


def _ts_body(name, lines=18, export=True, default=False):
    prefix = 'export default ' if default else ('export ' if export else '')
    rows = ['%sfunction %s(items: number[]): number {' % (prefix, name)]
    rows.append('  let acc = 0;')
    for i in range(lines - 4):
        rows.append('  acc += items.length + %d;' % i)
    rows.append('  return acc;')
    rows.append('}')
    return '\n'.join(rows) + '\n'


class TestTokenFactoryRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='cg-tf-reg-')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_discovers_installed_release_when_no_git_checkout(self):
        home = os.path.join(self.tmp, 'home')
        ws = os.path.join(home, 'SISO_Workspace')
        wt = os.path.join(ws, '_data', 'worktrees')
        ver = os.path.join(home, '.local', 'share', 'siso', 'token-factory', 'versions', 'abc123')
        write(ver, 'package.json', '{"name": "siso-token-factory"}\n')
        write(ver, 'packages/token-factory/index.ts', 'export function routeTask() { return 1; }\n')
        cur = os.path.join(home, '.local', 'share', 'siso', 'token-factory', 'current')
        os.symlink(ver, cur)
        # Empty stub dir in SISO_Agents must NOT win over valid release
        os.makedirs(os.path.join(ws, 'SISO_Agents', 'siso-token-factory'), exist_ok=True)

        with mock.patch.object(config, 'HOME', home), \
                mock.patch.object(config, 'WS', ws), \
                mock.patch.object(config, 'WT', wt):
            found = config._token_factory()
            self.assertEqual(os.path.realpath(found), os.path.realpath(ver))
            reg = {r['name']: r for r in config.default_registry()}
            self.assertIn('siso-token-factory', reg)
            self.assertEqual(reg['siso-token-factory']['root'], os.path.realpath(ver))

        # A second index of an unchanged non-git release reads nothing again
        con = dbm.connect(os.path.join(self.tmp, 'tf.sqlite'))
        try:
            repos = [reg['siso-token-factory']]
            s1 = indexer.index(con, repos, untracked='always')
            self.assertGreaterEqual(s1['updated'], 2)
            s2 = indexer.index(con, repos)
            self.assertEqual((s2['updated'], s2['deleted']), (0, 0))
        finally:
            con.close()

    def test_prefers_git_checkout_and_skips_gracefully_when_absent(self):
        home = os.path.join(self.tmp, 'home2')
        ws = os.path.join(home, 'SISO_Workspace')
        wt = os.path.join(ws, '_data', 'worktrees')
        os.makedirs(home, exist_ok=True)
        with mock.patch.object(config, 'HOME', home), \
                mock.patch.object(config, 'WS', ws), \
                mock.patch.object(config, 'WT', wt):
            self.assertIsNone(config._token_factory())
            self.assertNotIn('siso-token-factory', {r['name'] for r in config.default_registry()})

            # Create both release dir and git checkout: git checkout wins
            ver = os.path.join(home, '.local', 'share', 'siso', 'token-factory', 'current')
            write(ver, 'package.json', '{"name": "siso-token-factory"}\n')
            git_dir = os.path.join(home, 'Projects', 'siso-token-factory')
            write(git_dir, 'package.json', '{"name": "siso-token-factory"}\n')
            git(git_dir, 'init', '-q')
            self.assertEqual(os.path.realpath(config._token_factory()), os.path.realpath(git_dir))


class TestDeadCode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='cg-dead-')
        cls.alpha = os.path.join(cls.tmp, 'alpha')
        cls.beta = os.path.join(cls.tmp, 'beta')
        a, b = cls.alpha, cls.beta

        # --- Alpha repo: planted dead symbols & orphans + precision falsifiers ---
        write(a, 'lib/helpers.py', '\n'.join([
            _py_body('dead_unused_helper', lines=22),
            _py_body('dead_recursive_only', lines=19, extra_call='dead_recursive_only([]) if False else 0'),
            _py_body('used_locally', lines=18),
            _py_body('used_by_importer', lines=18, extra_call='used_locally(items)'),
            _py_body('main', lines=20),
            _py_body('serve', lines=20),
            _py_body('handler', lines=20),
            'class AliveBox:\n    def __repr__(self):\n' + ''.join('        x = %d\n' % i for i in range(18)) + '        return str(x)\n',
        ]))
        write(a, 'app.py', 'from lib.helpers import used_by_importer, AliveBox\n\n\ndef cli():\n    return used_by_importer([AliveBox()])\n')
        # Cross-repo exported function & module (ONLY used in beta!)
        write(a, 'lib/cross_api.py', _py_body('cross_repo_exported_fn', lines=21))
        # Genuine orphan Python module
        write(a, 'lib/orphan_module.py', _py_body('orphan_only_fn', lines=17) + '# padding\n' * 15)
        # Genuine orphan TS module + dead exported class/function
        write(a, 'web/orphan_util.ts', _ts_body('unusedFormatter', lines=24) + '\n' +
              'export class UnusedEngine {\n' + ''.join('  v%d = %d;\n' % (i, i) for i in range(18)) + '}\n')
        # Renamed default export imported by consumer -> must NOT be flagged dead
        write(a, 'web/widget.ts', _ts_body('RenamedWidget', lines=20, default=True))
        write(a, 'web/consumer.ts', "import AnyAlias from './widget';\nexport function index() { return AnyAlias([1]); }\n")
        # Entrypoints, shebangs, hooks, bin, config, tests, .agents -> must NEVER be flagged!
        write(a, 'bin/my-tool.py', _py_body('bin_helper_fn', lines=20))
        write(a, '.agents/hooks/guard.py', _py_body('hook_guard_fn', lines=20))
        write(a, '.agents/scratch_helper.py', 'def tiny():\n    return 1\n')
        write(a, 'scripts/shebang_runner.py', '#!/usr/bin/env python3\n' + _py_body('shebang_fn', lines=20), 0o755)
        write(a, 'scripts/main_guard.py', 'def boot():\n    return 1\n\nif __name__ == "__main__":\n    boot()\n')
        write(a, 'scripts/cli_target.py', 'def run_target():\n    return 42\n')
        write(a, 'web/index.ts', 'export const VERSION = 1;\n')
        write(a, 'web/vite.config.ts', 'export default { base: "/" };\n')
        write(a, 'tests/test_helpers.py', _py_body('test_big_case', lines=22))
        write(a, 'web/foo.test.ts', _ts_body('testBigWidget', lines=22))
        write(a, 'tools/test.mjs', 'export const t = 1;\n')
        # Workspace package with main, bin, exports, and scripts references
        write(a, 'pkg/package.json', json.dumps({
            'name': '@test/pkg',
            'main': './src/pkg_main.ts',
            'bin': {'pkg-cli': './src/cli_entry.mjs'},
            'exports': {'.': './src/pkg_main.ts', './sub': {'default': './src/exported_mod.ts'}},
            'scripts': {'check': 'node ./src/script_target.mjs'},
        }))
        write(a, 'pkg/src/pkg_main.ts', _ts_body('pkgSharedFn', lines=20))
        write(a, 'pkg/src/cli_entry.mjs', _ts_body('cliEntryHelper', lines=20))
        write(a, 'pkg/src/exported_mod.ts', 'export const exportedFlag = true;\n')
        write(a, 'pkg/src/script_target.mjs', 'console.log("ok");\n')
        # Bloat hotspot (large non-test file) + larger test fixture (must NOT appear in bloat_hotspots!)
        write(a, 'docs/huge_report.json', '{"rows": [' + ','.join('{"k":%d,"v":"payload"}' % i for i in range(1500)) + ']}\n')
        write(a, 'tests/fixtures/huge_test_fixture.json', '{"rows": [' + ','.join('{"k":%d,"v":"payload"}' % i for i in range(2500)) + ']}\n')

        git(a, 'init', '-q')
        git(a, 'add', '-A')
        git(a, 'commit', '-q', '-m', 'init')

        # --- Beta repo: cross-repo callers, imports, and CLI string refs ---
        write(b, 'consumer.py', 'from cross_api import cross_repo_exported_fn\n\ndef use_it():\n    return cross_repo_exported_fn([1])\n')
        write(b, 'use_pkg.ts', "import { pkgSharedFn } from '@test/pkg';\nexport function runPkg() { return pkgSharedFn([1]); }\n")
        write(b, 'run.sh', '#!/usr/bin/env bash\npython3 ../alpha/scripts/cli_target.py --ok\n', 0o755)

        cls.repos = [
            {'name': 'alpha', 'root': os.path.realpath(a), 'include': []},
            {'name': 'beta', 'root': os.path.realpath(b), 'include': []},
        ]
        cls.dbp = os.path.join(cls.tmp, 'dead.sqlite')
        cls.con = dbm.connect(cls.dbp)
        indexer.index(cls.con, cls.repos, untracked='always')

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_dead_symbols_precision_and_falsifiers(self):
        r = dead.dead(self.con, repo='alpha', min_lines=15, top=30)
        names = {s['name'] for s in r['dead_symbols']}
        # Caught planted dead symbols
        self.assertIn('dead_unused_helper', names)
        self.assertIn('dead_recursive_only', names)
        self.assertIn('orphan_only_fn', names)
        self.assertIn('unusedFormatter', names)
        self.assertIn('UnusedEngine', names)
        # Falsifiers: must NOT be flagged
        for alive in (
            'used_locally', 'used_by_importer', 'cross_repo_exported_fn', 'pkgSharedFn',
            'RenamedWidget', 'main', 'cli', 'serve', 'handler', 'index', '__repr__',
            'bin_helper_fn', 'hook_guard_fn', 'shebang_fn', 'cliEntryHelper',
            'test_big_case', 'testBigWidget',
        ):
            self.assertNotIn(alive, names, 'falsely flagged %s as dead' % alive)
        # Ranking descending by lines
        lines = [s['lines'] for s in r['dead_symbols']]
        self.assertEqual(lines, sorted(lines, reverse=True))
        # Summary metrics & tokens
        self.assertGreater(r['total_dead_lines'], 0)
        self.assertGreater(r['total_dead_tokens'], 0)
        self.assertEqual(r['summary']['total_dead_lines'], r['total_dead_lines'])
        self.assertEqual(r['summary']['total_dead_tokens'], r['total_dead_tokens'])
        self.assertIsInstance(r['query_ms'], float)

    def test_orphan_files_precision_and_exclusions(self):
        r = dead.dead(self.con, repo='alpha', min_lines=15, top=30)
        orphans = {f['relpath'] for f in r['orphan_files']}
        # Caught planted orphans
        self.assertIn('lib/orphan_module.py', orphans)
        self.assertIn('web/orphan_util.ts', orphans)
        # Falsifiers: must NOT be flagged
        for excluded in (
            'lib/helpers.py', 'lib/cross_api.py', 'web/widget.ts',
            'bin/my-tool.py', '.agents/hooks/guard.py', '.agents/scratch_helper.py',
            'scripts/shebang_runner.py', 'scripts/main_guard.py', 'scripts/cli_target.py',
            'web/index.ts', 'web/vite.config.ts', 'tests/test_helpers.py', 'web/foo.test.ts',
            'tools/test.mjs', 'pkg/src/pkg_main.ts', 'pkg/src/cli_entry.mjs',
            'pkg/src/exported_mod.ts', 'pkg/src/script_target.mjs',
        ):
            self.assertNotIn(excluded, orphans, 'falsely flagged %s as orphan' % excluded)
        # Ranked by descending bytes
        sizes = [f['bytes'] for f in r['orphan_files']]
        self.assertEqual(sizes, sorted(sizes, reverse=True))
        self.assertEqual(r['total_orphan_bytes'], sum(f['bytes'] for f in r['orphan_files']))

    def test_bloat_hotspots_and_min_lines_top(self):
        r = dead.dead(self.con, repo='alpha', min_lines=21, top=2)
        self.assertLessEqual(len(r['dead_symbols']), 2)
        self.assertTrue(all(s['lines'] >= 21 for s in r['dead_symbols']))
        self.assertLessEqual(len(r['bloat_hotspots']), 2)
        self.assertEqual(r['bloat_hotspots'][0]['relpath'], 'docs/huge_report.json')
        self.assertEqual(r['bloat_hotspots'][0]['est_tokens'], r['bloat_hotspots'][0]['bytes'] // 4)
        # Test fixture must NEVER appear in bloat_hotspots
        self.assertNotIn('tests/fixtures/huge_test_fixture.json', {b['relpath'] for b in r['bloat_hotspots']})


class TestImpactTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='cg-impact-')
        cls.gamma = os.path.join(cls.tmp, 'gamma')
        g = cls.gamma
        # 5 runnable test files across Python & TS
        write(g, 'lib/leaf_a.py', 'def leaf_a(x):\n    return x + 1\n')
        write(g, 'lib/mid_a.py', 'from lib.leaf_a import leaf_a\n\ndef mid_a(x):\n    return leaf_a(x) * 2\n')
        write(g, 'tests/test_leaf_a.py', 'from lib.leaf_a import leaf_a\n\ndef test_a():\n    assert leaf_a(1) == 2\n')
        write(g, 'tests/test_mid_a.py', 'from lib.mid_a import mid_a\n\ndef test_mid():\n    assert mid_a(1) == 4\n')
        # Sibling test without explicit import
        write(g, 'lib/leaf_b.py', 'def leaf_b():\n    return "b"\n')
        write(g, 'lib/test_leaf_b.py', 'def test_b():\n    assert True\n')
        # Unrelated Python module & test
        write(g, 'lib/leaf_c.py', 'def leaf_c():\n    return "c"\n')
        write(g, 'tests/test_leaf_c.py', 'from lib.leaf_c import leaf_c\n\ndef test_c():\n    assert leaf_c() == "c"\n')
        # TS modules & tests
        write(g, 'web/calc.ts', 'export function add(a: number, b: number) { return a + b; }\n')
        write(g, 'web/calc.test.ts', "import { add } from './calc';\nif (add(1, 2) !== 3) throw new Error('bad');\n")
        write(g, 'web/other.ts', 'export const OTHER = 1;\n')
        write(g, 'web/other.test.ts', "import { OTHER } from './other';\nif (OTHER !== 1) throw new Error('bad');\n")
        # Shared contracts, configs, manifests, workflows
        write(g, 'package.json', '{"name": "gamma", "scripts": {"test": "node --test"}}\n')
        write(g, 'tsconfig.json', '{"compilerOptions": {}}\n')
        write(g, 'layers.json', '{"layers": []}\n')
        write(g, 'gates.config.json', '{"gates": []}\n')
        write(g, 'capabilities.json', '{"caps": []}\n')
        write(g, 'api/user.contract.ts', 'export interface UserContract { id: string }\n')
        write(g, 'api/contract.api.ts', 'export const API_V = 1;\n')
        write(g, '.github/workflows/ci.yml', 'name: ci\non: [push]\n')

        git(g, 'init', '-q')
        git(g, 'add', '-A')
        git(g, 'commit', '-q', '-m', 'init')

        cls.repos = [{'name': 'gamma', 'root': os.path.realpath(g), 'include': []}]
        cls.dbp = os.path.join(cls.tmp, 'impact.sqlite')
        cls.con = dbm.connect(cls.dbp)
        indexer.index(cls.con, cls.repos, untracked='always')

    @classmethod
    def tearDownClass(cls):
        cls.con.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_leaf_edit_shrinks_python_tests_transitively(self):
        r = query.impact_tests(self.con, repo='gamma', files=['lib/leaf_a.py'])
        self.assertFalse(r['fallback_full'])
        self.assertEqual(r['fallback_reasons'], [])
        rels = {t['relpath'] for t in r['impacted_tests']}
        self.assertEqual(rels, {'tests/test_leaf_a.py', 'tests/test_mid_a.py'})
        self.assertEqual(r['total_repo_tests'], 6)
        self.assertEqual(r['impacted_count'], 2)
        self.assertEqual(r['reduction_ratio'], 3.0)
        self.assertTrue(r['suggested_cmd'].startswith('python3 -B -m unittest '))
        self.assertIn('tests/test_leaf_a.py', r['suggested_cmd'])
        self.assertIn('tests/test_mid_a.py', r['suggested_cmd'])

    def test_sibling_test_and_ts_leaf_edit(self):
        r_py = query.impact_tests(self.con, repo='gamma', files=['lib/leaf_b.py'])
        self.assertFalse(r_py['fallback_full'])
        self.assertEqual({t['relpath'] for t in r_py['impacted_tests']}, {'lib/test_leaf_b.py'})
        self.assertEqual(r_py['reduction_ratio'], 6.0)

        r_ts = query.impact_tests(self.con, repo='gamma', files=['web/calc.ts'])
        self.assertFalse(r_ts['fallback_full'])
        self.assertEqual({t['relpath'] for t in r_ts['impacted_tests']}, {'web/calc.test.ts'})
        self.assertEqual(r_ts['suggested_cmd'], 'node --test web/calc.test.ts')
        self.assertEqual(r_ts['reduction_ratio'], 6.0)

    def test_fail_closed_on_all_shared_contracts_configs_and_unmapped(self):
        for path in (
            'package.json', 'tsconfig.json', 'layers.json', 'gates.config.json',
            'capabilities.json', 'api/user.contract.ts', 'api/contract.api.ts',
            '.github/workflows/ci.yml',
        ):
            r = query.impact_tests(self.con, repo='gamma', files=[path])
            self.assertTrue(r['fallback_full'], 'expected fallback_full=True for %s' % path)
            self.assertTrue(r['fallback_reasons'], 'expected fallback_reasons for %s' % path)
            self.assertEqual(r['reduction_ratio'], 1.0)
            self.assertEqual(r['suggested_cmd'], 'npm test')

        # Unindexed file fails closed
        r_un = query.impact_tests(self.con, repo='gamma', files=['lib/not_indexed_yet.py'])
        self.assertTrue(r_un['fallback_full'])
        self.assertTrue(any('not in codegraph index' in x for x in r_un['fallback_reasons']))

        # Outside repo path fails closed
        r_out = query.impact_tests(self.con, repo='gamma', files=['/nonexistent/outside.py'])
        self.assertTrue(r_out['fallback_full'])
        self.assertTrue(r_out['fallback_reasons'])

    def test_git_diff_and_untracked_detection(self):
        leaf = os.path.join(self.gamma, 'lib/leaf_a.py')
        with open(leaf) as f:
            orig = f.read()
        untracked = os.path.join(self.gamma, 'lib/brand_new.py')
        try:
            with open(leaf, 'w') as f:
                f.write(orig + '\n# edited\n')
            r = query.impact_tests(self.con, repo='gamma', base='HEAD')
            self.assertFalse(r['fallback_full'])
            self.assertEqual(r['changed_files'], ['gamma:lib/leaf_a.py'])
            self.assertEqual({t['relpath'] for t in r['impacted_tests']}, {'tests/test_leaf_a.py', 'tests/test_mid_a.py'})

            # Adding an untracked unindexed file triggers fail-closed safety
            with open(untracked, 'w') as f:
                f.write('x = 1\n')
            r2 = query.impact_tests(self.con, repo='gamma', base='HEAD')
            self.assertTrue(r2['fallback_full'])
            self.assertIn('gamma:lib/brand_new.py', r2['changed_files'])
        finally:
            with open(leaf, 'w') as f:
                f.write(orig)
            if os.path.exists(untracked):
                os.remove(untracked)


class TestCliAndMcpDeadAndImpact(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix='cg-cli-mcp-')
        cls.repo = os.path.join(cls.tmp, 'demo')
        write(cls.repo, 'mod.py', _py_body('dead_fn', lines=18) + '\n' + _py_body('live_fn', lines=16))
        write(cls.repo, 'orphan.py', 'def lone():\n    return 1\n')
        write(cls.repo, 'tests/test_mod.py', 'from mod import live_fn\n\ndef test_live():\n    assert live_fn([1]) > 0\n')
        write(cls.repo, 'tests/test_other.py', 'def test_other():\n    assert 1 == 1\n')
        write(cls.repo, 'package.json', '{"name": "demo"}\n')
        git(cls.repo, 'init', '-q')
        git(cls.repo, 'add', '-A')
        git(cls.repo, 'commit', '-q', '-m', 'init')
        cls.dbp = os.path.join(cls.tmp, 'idx.sqlite')
        cls.env = {
            **os.environ,
            'SISO_CODEGRAPH_DB': cls.dbp,
            'SISO_CODEGRAPH_CONFIG': os.path.join(cls.tmp, 'none.json'),
        }
        subprocess.run(
            [sys.executable, CLI, 'index', '--repos', 'demo=%s' % cls.repo],
            capture_output=True, text=True, env=cls.env, check=True,
        )

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_cli_dead_and_impact_tests(self):
        out = subprocess.run(
            [sys.executable, CLI, 'dead', '--no-refresh', '--repo', 'demo', '--min-lines', '15', '--top', '10', '--json'],
            capture_output=True, text=True, env=self.env, check=True,
        ).stdout
        d = json.loads(out)
        self.assertEqual([s['name'] for s in d['dead_symbols']], ['dead_fn'])
        self.assertEqual([f['relpath'] for f in d['orphan_files']], ['orphan.py'])
        self.assertIn('bloat_hotspots', d)

        txt = subprocess.run(
            [sys.executable, CLI, 'dead', '--no-refresh', '--repo', 'demo'],
            capture_output=True, text=True, env=self.env, check=True,
        ).stdout
        self.assertIn('dead_fn', txt)
        self.assertIn('orphan.py', txt)

        out2 = subprocess.run(
            [sys.executable, CLI, 'impact-tests', '--no-refresh', '--repo', 'demo', '--files', 'mod.py', '--json'],
            capture_output=True, text=True, env=self.env, check=True,
        ).stdout
        imp = json.loads(out2)
        self.assertFalse(imp['fallback_full'])
        self.assertEqual([t['relpath'] for t in imp['impacted_tests']], ['tests/test_mod.py'])
        self.assertEqual(imp['reduction_ratio'], 2.0)

        out3 = subprocess.run(
            [sys.executable, CLI, 'impact-tests', '--no-refresh', '--repo', 'demo', '--files', 'package.json', '--json'],
            capture_output=True, text=True, env=self.env, check=True,
        ).stdout
        self.assertTrue(json.loads(out3)['fallback_full'])

    def test_mcp_dead_and_impact_tests_dispatch(self):
        msgs = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
             'params': {'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 't', 'version': '0'}}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
             'params': {'name': 'codegraph_dead', 'arguments': {'repo': 'demo', 'min_lines': 15, 'format': 'json'}}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'codegraph_impact_tests',
                        'arguments': {'repo': 'demo', 'files': ['mod.py'], 'format': 'json'}}},
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
             'params': {'name': 'codegraph_impact_tests',
                        'arguments': {'repo': 'demo', 'files': ['package.json'], 'format': 'text'}}},
        ]
        payload = b''.join(json.dumps(m).encode() + b'\n' for m in msgs)
        p = subprocess.run([sys.executable, MCP], input=payload, capture_output=True, env=self.env, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        by = {m['id']: m for m in (json.loads(l) for l in p.stdout.splitlines() if l.strip())}
        tool_names = {t['name'] for t in by[2]['result']['tools']}
        self.assertIn('codegraph_dead', tool_names)
        self.assertIn('codegraph_impact_tests', tool_names)

        dead_res = json.loads(by[3]['result']['content'][0]['text'])
        self.assertFalse(by[3]['result']['isError'])
        self.assertEqual([s['name'] for s in dead_res['dead_symbols']], ['dead_fn'])
        self.assertEqual([f['relpath'] for f in dead_res['orphan_files']], ['orphan.py'])

        imp_res = json.loads(by[4]['result']['content'][0]['text'])
        self.assertFalse(by[4]['result']['isError'])
        self.assertFalse(imp_res['fallback_full'])
        self.assertEqual([t['relpath'] for t in imp_res['impacted_tests']], ['tests/test_mod.py'])

        fb_txt = by[5]['result']['content'][0]['text']
        self.assertFalse(by[5]['result']['isError'])
        self.assertIn('fallback_full=true', fb_txt)
        self.assertIn('package.json', fb_txt)


if __name__ == '__main__':
    unittest.main()
