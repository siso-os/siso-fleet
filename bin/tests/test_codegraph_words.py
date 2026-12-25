"""Search by description: an agent says what it needs, and the words are spread over a file's folder, names and comments."""
import os, shutil, sys, tempfile, unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(os.path.dirname(os.path.dirname(HERE)), 'tools'), HERE]
sys.dont_write_bytecode = True

from codegraph import db as dbm, indexer, query  # noqa: E402
from test_codegraph_absent import git, write  # noqa: E402

FILES = {
    # "qr" is only in the folder, "code" only in one name, "payment" only in the comment on another function.
    'qr/bank.ts': 'export function bankCode(amount: number) {\n  return amount;\n}\n'
                  '/** Tells the shop that a payment came in. */\nexport function bankSays() {\n  return "in";\n}\n',
    'text/code.ts': 'export function codeColour() {\n  return 1;\n}\n',
    'text/code-size.ts': 'export function codeSize() {\n  return 2;\n}\n',
    'access/rules.ts': '/** Who may sign. */\nexport function signPolicy(role: string) {\n  return role;\n}\n',
    'access/rules.test.ts': 'export function signPolicyCase() {\n  return "who may sign, policy";\n}\n',
}


class ByDescription(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.con = dbm.connect(os.path.join(self.tmp, 'i.sqlite'))
        self.addCleanup(self.con.close)
        indexer.index(self.con, [self.repo('shop', FILES), self.repo('other', {'qr/draw.ts': FILES['qr/bank.ts']})], untracked='always')

    def repo(self, name, files):
        root = os.path.join(self.tmp, name)
        os.makedirs(root)
        git(root, 'init', '-q', '-b', 'main')
        for rel, text in files.items():
            write(root, rel, text)
        git(root, 'add', '-A')
        git(root, 'commit', '-qm', 'x')
        return {'name': name, 'root': root, 'include': []}

    def find(self, words, **kw):
        return [(r['relpath'], r['name']) for r in query.find(self.con, words, repo=kw.pop('repo', 'shop'), **kw)['results']]

    def test_words_spread_over_a_file_find_it(self):
        self.assertEqual(self.find('qr code payment')[0][0], 'qr/bank.ts')

    def test_filler_and_word_endings_do_not_hide_the_answer(self):
        self.assertEqual(self.find('the signing policies for who may sign')[0], ('access/rules.ts', 'signPolicy'))

    def test_a_file_comes_once_and_its_test_after_it(self):
        found = [rel for rel, _ in self.find('sign policy')]
        self.assertEqual(found, ['access/rules.ts', 'access/rules.test.ts'])

    def test_a_file_with_only_the_common_word_is_left_out(self):
        self.assertNotIn('text/code.ts', [rel for rel, _ in self.find('qr code payment')])

    def test_repo_and_kind_still_narrow_it(self):
        self.assertEqual({r['repo'] for r in query.find(self.con, 'qr code payment', repo='other')['results']}, {'other'})
        self.assertEqual(self.find('qr code payment', kind='class'), [])

    def test_one_word_is_still_a_name(self):
        r = query.find(self.con, 'bankCode', repo='shop')['results']
        self.assertEqual([(x['name'], x['match']) for x in r], [('bankCode', 'exact')])
        self.assertEqual(self.find('bankCloses'), [])   # not there: say so, instead of something else about banks

    def test_nothing_in_common_is_no_answer(self):
        self.assertEqual(self.find('zebra umbrella'), [])


if __name__ == '__main__':
    unittest.main()
