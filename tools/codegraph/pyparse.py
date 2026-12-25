"""Python: exact symbols, imports and call sites from the stdlib ast."""
import ast
from .normalize import h, code_lines

_SKIP_FIELDS = {'ctx', 'type_comment', 'kind'}
STRUCT_MIN_NODES = 80   # tiny bodies get no struct hash: their 'shape' matches are noise


def _ser(node, ren, out, lit=False):
    """Append a compact structural serialisation of node to out. lit: keep literal values (exact hash), else mask
    them (struct hash); ren renames local names."""
    if isinstance(node, ast.Constant):
        out.append(('K' + repr(node.value)) if lit else ('K' + type(node.value).__name__[:1])); return
    if isinstance(node, ast.Name):
        out.append('N:' + ren.get(node.id, node.id)); return
    if isinstance(node, ast.arg):
        out.append('A:' + ren.get(node.arg, node.arg))
        if node.annotation is not None:
            _ser(node.annotation, ren, out, lit)
        return
    out.append(type(node).__name__ + '(')
    for field, val in ast.iter_fields(node):
        if field in _SKIP_FIELDS:
            continue
        if isinstance(val, list):
            for v in val:
                if isinstance(v, ast.AST):
                    _ser(v, ren, out, lit)
                elif v is not None:
                    out.append(str(v))
        elif isinstance(val, ast.AST):
            _ser(val, ren, out, lit)
        elif isinstance(val, str):
            out.append(val)
    out.append(')')


def _locals(fn):
    """Names bound inside fn (args + stores), in first-appearance order: these get renamed for the struct hash."""
    order = {}
    a = fn.args
    for arg in a.posonlyargs + a.args + a.kwonlyargs + [x for x in (a.vararg, a.kwarg) if x]:
        order.setdefault(arg.arg, 'v%d' % len(order))
    for n in ast.walk(fn):
        if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del)):
            order.setdefault(n.id, 'v%d' % len(order))
    return order


def _body_nodes(node):
    body = list(node.body)
    if body and isinstance(body[0], ast.Expr) and isinstance(getattr(body[0], 'value', None), ast.Constant) \
            and isinstance(body[0].value.value, str):
        body = body[1:]
    return body


def _hashes(node):
    body = _body_nodes(node)
    try:
        out = []
        for st in body:
            _ser(st, {}, out, True)
        norm = h(' '.join(out))
        if len(out) < STRUCT_MIN_NODES:
            return norm, None
        ren = _locals(node) if not isinstance(node, ast.ClassDef) else {}
        out = []
        if not isinstance(node, ast.ClassDef):
            _ser(node.args, ren, out)
        for st in body:
            _ser(st, ren, out)
        return norm, h(' '.join(out))
    except RecursionError:
        return None, None


def _signature(node, src_lines):
    try:
        if isinstance(node, ast.ClassDef):
            bases = ', '.join(ast.unparse(b) for b in node.bases + [k for k in node.keywords])
            return 'class %s(%s)' % (node.name, bases) if bases else 'class %s' % node.name
        prefix = 'async def' if isinstance(node, ast.AsyncFunctionDef) else 'def'
        sig = '%s %s(%s)' % (prefix, node.name, ast.unparse(node.args))
        if node.returns is not None:
            sig += ' -> ' + ast.unparse(node.returns)
        return sig[:300]
    except Exception:
        return src_lines[node.lineno - 1].strip()[:300] if node.lineno - 1 < len(src_lines) else node.name


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return '.'.join(reversed(parts))
    if parts:
        return '?.' + '.'.join(reversed(parts))
    return None


class _V(ast.NodeVisitor):
    def __init__(self, src_lines):
        self.lines = src_lines
        self.stack = []        # (qname, kind)
        self.symbols, self.refs, self.imports = [], [], []

    def _caller(self):
        for q, k in reversed(self.stack):
            if k != 'class':
                return q
        return self.stack[-1][0] if self.stack else ''

    def _def(self, node, kind):
        parent = self.stack[-1] if self.stack else None
        if kind != 'class' and parent and parent[1] == 'class':
            kind = 'method'
        q = (parent[0] + '.' + node.name) if parent else node.name
        start = min([d.lineno for d in node.decorator_list] + [node.lineno])
        end = getattr(node, 'end_lineno', node.lineno) or node.lineno
        norm, struct = _hashes(node)
        body = _body_nodes(node)
        bstart = body[0].lineno if body else node.lineno + 1
        doc = ast.get_docstring(node, clean=True) or ''
        self.symbols.append({
            'name': node.name, 'qname': q, 'kind': kind, 'start': start, 'end': end,
            'signature': _signature(node, self.lines), 'doc': doc.strip().split('\n', 1)[0][:200],
            'norm_hash': norm, 'struct_hash': struct,
            'body_lines': code_lines(self.lines[bstart - 1:end]) if body else 0,
            'exported': 0 if node.name.startswith('_') else 1,
        })
        for d in node.decorator_list:
            self._ref_expr(d.func if isinstance(d, ast.Call) else d, d.lineno, 'ref')
        self.stack.append((q, 'class' if kind == 'class' else 'fn'))
        self.generic_visit(node)
        self.stack.pop()

    def visit_FunctionDef(self, node):
        self._def(node, 'function')

    def visit_AsyncFunctionDef(self, node):
        self._def(node, 'async_function')

    def visit_ClassDef(self, node):
        for b in node.bases:
            self._ref_expr(b, b.lineno, 'ref')
        self._def(node, 'class')

    def _ref_expr(self, expr, line, kind):
        full = _dotted(expr)
        if not full:
            return
        callee = full.rsplit('.', 1)[-1]
        self.refs.append({'caller': self._caller(), 'callee': callee, 'full': full[:120], 'line': line, 'kind': kind})

    def visit_Call(self, node):
        self._ref_expr(node.func, node.lineno, 'call')
        for a in list(node.args) + [k.value for k in node.keywords]:
            if isinstance(a, (ast.Name, ast.Attribute)):
                self._ref_expr(a, a.lineno, 'ref')   # callbacks: map(fn, ...), Thread(target=fn)
        self.generic_visit(node)

    def visit_Import(self, node):
        for a in node.names:
            self.imports.append({'module': a.name, 'names': [], 'line': node.lineno,
                                 'tail': a.name.rsplit('.', 1)[-1], 'kind': 'import'})

    def visit_ImportFrom(self, node):
        mod = '.' * (node.level or 0) + (node.module or '')
        names = [a.name for a in node.names]
        tail = (node.module or '').rsplit('.', 1)[-1]
        self.imports.append({'module': mod, 'names': names, 'line': node.lineno, 'tail': tail, 'kind': 'from'})
        sep = '' if mod.endswith('.') or not mod else '.'
        for n in names:
            if n != '*':   # `from pkg import mod` may import a submodule
                self.imports.append({'module': mod + sep + n, 'names': [], 'line': node.lineno, 'tail': n,
                                     'kind': 'from-name'})


def parse(text):
    lines = text.splitlines()
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return {'symbols': [], 'imports': [], 'refs': [], 'error': 'syntax'}
    v = _V(lines)
    try:
        v.visit(tree)
    except RecursionError:
        pass
    return {'symbols': v.symbols, 'imports': v.imports, 'refs': v.refs}
