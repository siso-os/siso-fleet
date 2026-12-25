"""TypeScript / JavaScript: a fast structural parser (no AST, no deps).

1. Mask comments, strings, template literals and regex literals with spaces (newlines kept), so braces and keywords in
   the masked text are real code.
2. One pass over brackets builds the matching-brace map and the depth at each line start.
3. Declarations (function, class, interface, type, enum, const arrow/function, class methods) come from anchored
   regexes on the masked text; their extent comes from the brace map.
4. Imports (import/export-from/require/dynamic import) come from the original text at unmasked positions; calls
   and JSX component uses come from the masked text.
"""
import bisect, re
from .normalize import c_hashes, code_lines

_SCAN = re.compile(r'''//[^\n]*|/\*.*?(?:\*/|\Z)|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`|/''', re.S)
_REGEX_LIT = re.compile(r'/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*')
_REGEX_PREV = set('(,=:[!&|?{};+-*%<>~^') | {''}
_REGEX_PREV_WORDS = ('return', 'typeof', 'case', 'do', 'else', 'in', 'of', 'void', 'yield', 'await', 'throw')


def mask(src):
    out = []
    pos = 0
    n = len(src)
    while pos < n:
        m = _SCAN.search(src, pos)
        if not m:
            break
        s, e = m.start(), m.end()
        tok = m.group()
        if tok == '/':
            j = s - 1
            while j >= 0 and src[j] in ' \t\r\n':
                j -= 1
            prev = src[j] if j >= 0 else ''
            is_re = prev in _REGEX_PREV
            if not is_re and (prev.isalpha()):
                k = j
                while k >= 0 and (src[k].isalnum() or src[k] in '_$'):
                    k -= 1
                is_re = src[k + 1:j + 1] in _REGEX_PREV_WORDS
            if is_re:
                rm = _REGEX_LIT.match(src, s)
                if rm:
                    e = rm.end()
                    out.append(src[pos:s]); out.append('/' + ' ' * (e - s - 2) + '/')
                    pos = e
                    continue
            out.append(src[pos:e]); pos = e
            continue
        out.append(src[pos:s])
        if tok[0] in '"\'`':
            body = tok[1:-1] if len(tok) >= 2 else ''
            out.append(tok[0] + re.sub(r'[^\n]', ' ', body) + (tok[-1] if len(tok) >= 2 else ''))
        else:
            out.append(re.sub(r'[^\n]', ' ', tok))
        pos = e
    out.append(src[pos:])
    return ''.join(out)


_BR = re.compile(r'[{}()\[\]]')
_PAIR = {'}': '{', ')': '(', ']': '['}

IDENT = r'[A-Za-z_$][\w$]*'
_DECL = re.compile(r'''^[ \t]*
  (?P<exp>export[ \t]+(?:default[ \t]+)?)?(?:declare[ \t]+)?
  (?:
     (?P<async>async[ \t]+)?function[ \t]*\*?[ \t]*(?P<fn>%(I)s)?[ \t]*(?:<[^>{]*>)?[ \t]*\(
   | (?:abstract[ \t]+)?class[ \t]+(?P<cls>%(I)s)
   | interface[ \t]+(?P<iface>%(I)s)
   | type[ \t]+(?P<type>%(I)s)[ \t]*(?:<[^=]*>)?[ \t]*=
   | (?:const[ \t]+)?enum[ \t]+(?P<enum>%(I)s)
   | (?:const|let|var)[ \t]+(?P<var>%(I)s)[ \t]*(?::[^=\n]+)?=[ \t]*(?P<rhs>[^\n]{0,80})
  )''' % {'I': IDENT}, re.M | re.X)
_ARROWISH = re.compile(r'^(?:async\b\s*)?(?:function\b|\(|%s\s*=>|<[^>]*>\s*\()' % IDENT)
_WRAPPED = re.compile(r'^(?:React\.)?(?:memo|forwardRef|useCallback|styled\b|createContext|cva|tv)\b')
_METHOD = re.compile(r'^[ \t]*(?:(?:public|private|protected|static|async|override|abstract|readonly|get|set)[ \t]+)*'
                     r'\*?[ \t]*(?P<name>#?%s)[ \t]*\??[ \t]*(?:<[^>\n]*>)?[ \t]*\(' % IDENT, re.M)
_KW = frozenset('if for while switch catch function return typeof new delete void await yield throw else do try case '
                'super import export with in of instanceof sizeof constructor_'.split())
_CALL = re.compile(r'((?:%s\??\.)*)(%s)[ \t]*(?:<[\w\s,.\[\]|&?:<>]*>)?[ \t]*\(' % (IDENT, IDENT))
_JSX = re.compile(r'(?<![\w$.)\]])<([A-Z][\w$]*(?:\.[A-Za-z_$][\w$]*)*)[\s/>]')
_IMPORT_FROM = re.compile(r'''\b(import|export)\b(?:[ \t]+type\b)?([^;'"`]{0,600}?)\bfrom[ \t]*(['"])([^'"\n]+)\3''')
_IMPORT_BARE = re.compile(r'''\bimport[ \t]*\(?[ \t]*(['"])([^'"\n]+)\1''')
_REQUIRE = re.compile(r'''\brequire[ \t]*\([ \t]*(['"])([^'"\n]+)\1[ \t]*\)''')


def _names(clause):
    clause = clause.strip()
    if not clause or clause == '*':
        return []
    out = []
    m = re.search(r'\*\s+as\s+(%s)' % IDENT, clause)
    if m:
        out.append(m.group(1))
    head = re.split(r'[{,]', clause, maxsplit=1)[0].strip()
    if re.fullmatch(IDENT, head or '') and head not in ('type',):
        out.append(head)
    for inner in re.findall(r'\{([^}]*)\}', clause):
        for part in inner.split(','):
            part = re.sub(r'^\s*type\s+', '', part).strip()
            if not part:
                continue
            out.append(part.split(' as ')[0].strip())
    return [n for n in out if re.fullmatch(IDENT, n)]


def _tail(spec):
    s = spec.rstrip('/').rsplit('/', 1)[-1]
    for ext in ('.d.ts', '.tsx', '.ts', '.mjs', '.cjs', '.jsx', '.js', '.json'):
        if s.endswith(ext):
            return s[:-len(ext)]
    return s


def parse(src):
    m_src = mask(src)
    line_starts = [0]
    line_starts.extend(m.end() for m in re.finditer('\n', m_src))
    nlines = len(line_starts)

    def line_of(pos):
        return bisect.bisect_right(line_starts, pos)   # 1-based

    match = {}
    stack = []
    depth_at = [0] * (nlines + 2)
    for m in _BR.finditer(m_src):
        c, p = m.group(), m.start()
        if c in '{([':
            stack.append((c, p))
        else:
            while stack and stack[-1][0] != _PAIR[c]:
                stack.pop()
            if stack:
                _, op = stack.pop()
                match[op] = p
    # brace depth at the start of each line ({} only)
    d, li = 0, 1
    for m in re.finditer(r'[{}\n]', m_src):
        c = m.group()
        if c == '\n':
            li += 1
            depth_at[li] = d
        elif c == '{':
            d += 1
        else:
            d = max(0, d - 1)

    src_lines = src.split('\n')
    m_lines = m_src.split('\n')
    syms = []

    def find_body(pos, after_params):
        """-> (open_brace_pos or None, end_pos). pos = where to start looking."""
        p = pos
        if after_params:
            op = m_src.find('(', pos)
            if op < 0:
                return None, pos
            p = match.get(op, op) + 1
        # arrow?
        m2 = re.compile(r'[ \t\n]*(?::[^={;]*?)?[ \t\n]*(=>)?[ \t\n]*([{])?').match(m_src, p)
        if m2 and m2.group(2) and m2.start(2) in match:
            return m2.start(2), match[m2.start(2)]
        if m2 and m2.group(1):
            return None, _expr_end(m_src, m2.end(1), match)
        b = m_src.find('{', p)
        nl = m_src.find(';', p)
        if b >= 0 and (nl < 0 or b < nl) and b in match:
            return b, match[b]
        return None, _expr_end(m_src, p, match)

    for m in _DECL.finditer(m_src):
        exp = 1 if m.group('exp') else 0
        start = line_of(m.start() + (len(m.group(0)) - len(m.group(0).lstrip())))
        if not any(m.group(g) for g in ('cls', 'iface', 'type', 'enum', 'var')):
            name = m.group('fn') or ('default' if exp else None)
            if not name:
                continue
            kind = 'function'
            ob, end = find_body(m.end() - 1, True)
        elif m.group('cls'):
            name, kind = m.group('cls'), 'class'
            ob = m_src.find('{', m.end())
            end = match.get(ob, m.end())
        elif m.group('iface'):
            name, kind = m.group('iface'), 'interface'
            ob = m_src.find('{', m.end())
            end = match.get(ob, m.end())
        elif m.group('type'):
            name, kind, ob = m.group('type'), 'type', None
            end = _expr_end(m_src, m.end(), match)
        elif m.group('enum'):
            name, kind = m.group('enum'), 'enum'
            ob = m_src.find('{', m.end())
            end = match.get(ob, m.end())
        else:
            name = m.group('var')
            rhs = m.group('rhs') or ''
            if _ARROWISH.match(rhs) and rhs.lstrip().startswith(('(', '<')) and not _is_arrow(m_src, m.start('rhs'), match):
                continue   # const x = (a + b) * 2 is not a function
            if _ARROWISH.match(rhs) or _WRAPPED.match(rhs):
                kind = 'function'
                rp = m.start('rhs')
                if rhs.startswith('function') or rhs.startswith('async function') or rhs.startswith('('):
                    ob, end = find_body(rp, True)
                elif _WRAPPED.match(rhs):
                    op = m_src.find('(', rp)
                    end = match.get(op, rp)
                    ob = m_src.find('{', op, end) if op >= 0 else -1
                    ob = ob if ob >= 0 else None
                else:
                    arrow = m_src.find('=>', rp)
                    ob, end = find_body(arrow, False)
            elif exp and depth_at[start] == 0:
                kind, ob = 'const', None
                end = _expr_end(m_src, m.end('rhs') - len(rhs), match)
            else:
                continue
        end_line = max(start, line_of(end))
        sig_end = ob if ob is not None else m_src.find('\n', m.start())
        sig_text = src[m.start():sig_end if sig_end and sig_end > m.start() else m.end()]
        syms.append(_mk(name, kind, start, end_line, sig_text, exp, src, src_lines, ob, end))

    # class methods
    for s in [x for x in syms if x['kind'] == 'class']:
        body_depth = None
        for ln in range(s['start'], s['end'] + 1):
            if body_depth is None:
                if '{' in m_lines[ln - 1]:
                    body_depth = depth_at[ln] + m_lines[ln - 1].count('{') - m_lines[ln - 1].count('}')
                continue
            if depth_at[ln] != body_depth:
                continue
            mm = _METHOD.match(m_lines[ln - 1])
            if not mm or mm.group('name') in _KW:
                continue
            pos = line_starts[ln - 1] + mm.end() - 1
            ob, end = find_body(pos, True)
            if ob is None:
                continue
            sig_text = src[line_starts[ln - 1]:ob]
            sym = _mk(mm.group('name'), 'method', ln, line_of(end), sig_text, s['exported'], src, src_lines, ob, end)
            sym['parent'] = s['name']
            syms.append(sym)

    # qualified names + per-line owner (innermost callable/class)
    syms.sort(key=lambda x: (x['start'], -x['end']))
    owner = [None] * (nlines + 2)
    open_ = []
    for s in syms:
        while open_ and open_[-1]['end'] < s['start']:
            open_.pop()
        if s.get('parent'):
            par = next((o for o in reversed(open_) if o['kind'] == 'class' and o['name'] == s['parent']), None)
        else:
            par = open_[-1] if open_ and open_[-1]['kind'] in ('function', 'method', 'class') else None
        s['qname'] = (par['qname'] + '.' + s['name']) if par else s['name']
        s.pop('parent', None)
        if s['kind'] in ('function', 'method', 'class'):
            open_.append(s)
            for ln in range(s['start'], min(s['end'], nlines) + 1):
                owner[ln] = s['qname']

    imports = []
    for m in _IMPORT_FROM.finditer(src):
        if m_src[m.start()] == ' ':
            continue
        spec = m.group(4)
        imports.append({'module': spec, 'names': _names(m.group(2)) if m.group(1) == 'import' else [],
                        'line': line_of(m.start()), 'tail': _tail(spec), 'kind': m.group(1)})
    seen = {(i['line'], i['module']) for i in imports}
    for rx, kind in ((_IMPORT_BARE, 'import'), (_REQUIRE, 'require')):
        for m in rx.finditer(src):
            if m_src[m.start()] == ' ':
                continue
            spec = m.group(2)
            ln = line_of(m.start())
            if (ln, spec) in seen:
                continue
            seen.add((ln, spec))
            imports.append({'module': spec, 'names': [], 'line': ln, 'tail': _tail(spec), 'kind': kind})

    decl_pos = {(s['start'], s['name']) for s in syms}
    refs = []
    for m in _CALL.finditer(m_src):
        callee = m.group(2)
        if callee in _KW:
            continue
        ln = line_of(m.start(2))
        if (ln, callee) in decl_pos and not m.group(1):
            pre = m_src[line_starts[ln - 1]:m.start(2)]
            if re.search(r'\b(function|class)\s*\*?\s*$|^\s*(?:(?:public|private|protected|static|async|override|get|set)\s+)*$', pre):
                continue
        full = (m.group(1) or '') + callee
        refs.append({'caller': owner[ln] or '', 'callee': callee, 'full': full.replace('?.', '.')[:120], 'line': ln,
                     'kind': 'call'})
    for m in _JSX.finditer(m_src):
        full = m.group(1)
        ln = line_of(m.start())
        refs.append({'caller': owner[ln] or '', 'callee': full.rsplit('.', 1)[-1], 'full': full[:120], 'line': ln,
                     'kind': 'jsx'})
    return {'symbols': syms, 'imports': imports, 'refs': refs}


_ARROW_AFTER = re.compile(r'[ \t\n]*(?::[^=;{]*?)?[ \t\n]*=>')


def _is_arrow(m_src, p, match):
    """Is the parenthesised group at/after p the parameter list of an arrow function?"""
    op = m_src.find('(', p)
    if op < 0 or op not in match:
        return False
    return _ARROW_AFTER.match(m_src, match[op] + 1) is not None


def _expr_end(m_src, p, match):
    """End of an expression statement starting at p: first ';' at depth 0, or a newline at depth 0 whose next line
    does not continue the expression."""
    n = len(m_src)
    i = p
    cont = set('.?:+-*/&|,=<>)]}')
    while i < n:
        c = m_src[i]
        if c in '{([':
            j = match.get(i)
            if j is None:
                return n - 1
            i = j + 1
            continue
        if c == ';':
            return i
        if c == '\n':
            k = i + 1
            while k < n and m_src[k] in ' \t\r\n':
                k += 1
            prev = m_src[p:i].rstrip()
            if k >= n:
                return i
            if m_src[k] not in cont and (not prev or prev[-1] not in '=,(:?|&+-*/<>[{'):
                return i
            i = k
            continue
        i += 1
    return n - 1


def _jsdoc(src_lines, start):
    i = start - 2
    while i >= 0 and src_lines[i].strip().startswith('@'):   # decorators
        i -= 1
    if i < 0 or not src_lines[i].rstrip().endswith('*/'):
        return ''
    j = i
    while j >= 0 and '/**' not in src_lines[j]:
        j -= 1
    if j < 0 or i - j > 60:
        return ''
    for ln in src_lines[j:i + 1]:
        t = ln.strip().lstrip('/').lstrip('*').strip().rstrip('*/').strip()
        if t and not t.startswith('@'):
            return t[:200]
    return ''


def _mk(name, kind, start, end, sig_text, exported, src, src_lines, ob, end_pos):
    sig = re.sub(r'\s+', ' ', sig_text).strip().rstrip('{').strip()
    if len(sig) > 300:
        sig = sig[:297] + '...'
    norm = struct = None
    body_lines = 0
    if kind in ('function', 'method', 'class'):
        body_src = src[ob:end_pos + 1] if ob is not None else '\n'.join(src_lines[start - 1:end])
        norm, struct = c_hashes(body_src)
        body_lines = code_lines(src_lines[start:end]) if end > start else (1 if body_src.strip() else 0)
    return {'name': name, 'qname': name, 'kind': kind, 'start': start, 'end': end, 'signature': sig,
            'doc': _jsdoc(src_lines, start), 'norm_hash': norm, 'struct_hash': struct, 'body_lines': body_lines,
            'exported': exported}
