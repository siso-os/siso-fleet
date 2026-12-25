"""Every name our Python uses is defined. siso-find once lost a constant one of its functions still read: no test ran that
line, so the main search command would have failed on every machine (22 Dec 2026)."""
import ast
import builtins
import subprocess
import symtable
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MODULE = {"__file__", "__doc__", "__name__", "__spec__", "__package__", "__loader__", "__path__", "__builtins__", "__annotations__",
          "__annotate__", "__conditional_annotations__", "__class__"}


def undefined(source, name="x.py"):
    """[(line, name)] read as a global and never set, imported or built in. A file with `import *` says nothing."""
    top = symtable.symtable(source, name, "exec")
    known, read = MODULE | set(dir(builtins)), set()
    tables = [top]
    while tables:
        table = tables.pop()
        tables += table.get_children()
        for s in table.get_symbols():
            if table is top or s.is_global():
                if s.is_assigned() or s.is_imported() or s.is_namespace():
                    known.add(s.get_name())
                if s.is_referenced():
                    read.add(s.get_name())
    if not read - known:  # nearly every file: no need to build and walk its tree
        return []
    tree = ast.parse(source)
    if any(isinstance(n, ast.ImportFrom) and n.names[0].name == "*" for n in ast.walk(tree)):
        return []
    return sorted({(n.lineno, n.id) for n in ast.walk(tree) if isinstance(n, ast.Name) and n.id in read - known})


def python_files():
    for f in subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True, check=True).stdout.split("\0"):
        path = ROOT / f
        if f and path.is_file() and not path.is_symlink():
            if f.endswith(".py"):
                yield path
            elif "." not in path.name:
                with path.open("rb") as h:
                    first = h.readline(200)
                if first.startswith(b"#!") and b"python" in first:
                    yield path


class NamesExist(unittest.TestCase):
    def test_every_name_we_use_exists(self):
        bad, count = [], 0
        for path in python_files():
            count += 1
            try:
                bad += ["%s:%d: %s is not defined" % (path.relative_to(ROOT), line, name)
                        for line, name in undefined(path.read_text("utf-8"), str(path))]
            except SyntaxError as err:
                bad.append("%s:%s: %s" % (path.relative_to(ROOT), err.lineno, err.msg))
        self.assertGreater(count, 200)
        self.assertEqual([], bad)

    def test_it_sees_a_lost_constant_and_nothing_else(self):
        self.assertEqual([(2, "LOST")], undefined("def f():\n    return LOST / 'x'\n"))
        for fine in ("X = 1\ndef f():\n    return X\n", "def f():\n    global Y\n    Y = 2\ndef g():\n    return Y\n",
                     "class A:\n    z = 1\n    w = [z for _ in range(3)]\n", "import os\nprint(os.name, __file__)\n",
                     "try:\n    pass\nexcept OSError as e:\n    print(e)\n", "from x import *\nprint(anything)\n"):
            self.assertEqual([], undefined(fine), fine)


if __name__ == "__main__":
    unittest.main()
