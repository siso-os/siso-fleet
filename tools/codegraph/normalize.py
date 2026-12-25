"""Body normalisation shared by the parsers: what makes two functions 'the same' for dupes."""
import hashlib, re


def h(s):
    return hashlib.sha1(s.encode('utf-8', 'surrogatepass')).hexdigest()[:20]


_C_LINE = ('#', '//', '/*', '*', '*/', '<!--')


def code_lines(lines):
    """Non-blank, non-comment-only lines (cheap, language-agnostic)."""
    n = 0
    for ln in lines:
        s = ln.strip()
        if s and not s.startswith(_C_LINE):
            n += 1
    return n


def file_fingerprint(text):
    """Whole-file hash that ignores blank lines, indentation, comment-only lines and inner whitespace."""
    out = []
    for ln in text.splitlines():
        s = ln.strip()
        if not s or s.startswith(_C_LINE):
            continue
        out.append(re.sub(r'\s+', ' ', s))
    return h('\n'.join(out)), len(out)


# --- C-family token normaliser (TS/JS/shell bodies) ---------------------------------------------------------------
_TOKEN_RE = re.compile(r'''
    (?P<ws>\s+)
  | (?P<lc>//[^\n]*)
  | (?P<bc>/\*.*?\*/)
  | (?P<str>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`(?:\\.|[^`\\])*`)
  | (?P<num>\b\d[\d_]*(?:\.\d+)?(?:[eE][+-]?\d+)?n?\b|\b0[xXbBoO][0-9a-fA-F_]+\b)
  | (?P<id>[A-Za-z_$][\w$]*)
  | (?P<op>[^\sA-Za-z0-9_$])
''', re.S | re.X)

C_KEYWORDS = frozenset('''
abstract as async await break case catch class const continue debugger declare default delete do else enum export extends
false finally for from function get if implements import in instanceof interface let new null of package private protected
public readonly return set static super switch this throw true try type typeof undefined var void while with yield
satisfies keyof infer never unknown any string number boolean object symbol bigint
'''.split())


def c_tokens(src, hash_comments=False):
    """Yield (kind, text) tokens, comments and whitespace dropped. hash_comments: treat '#...' as a comment (shell)."""
    if hash_comments:
        src = re.sub(r'(^|\s)#[^\n]*', r'\1', src)
    for m in _TOKEN_RE.finditer(src):
        k = m.lastgroup
        if k in ('ws', 'lc', 'bc'):
            continue
        yield k, m.group()


STRUCT_MIN_TOKENS = 60   # below this a 'shape' match is noise (e.g. a function that is one big template literal)


def c_hashes(src, hash_comments=False):
    """(norm_hash, struct_hash). norm: comments/whitespace dropped, literals kept (an exact copy). struct: literals
    masked and every non-keyword, non-property identifier renamed by order of first appearance, so a copy with renamed
    variables, edited strings, comments or whitespace still matches. struct is None for tiny bodies."""
    norm, struct, names = [], [], {}
    prev = ''
    code_tokens = 0
    for k, t in c_tokens(src, hash_comments):
        if k == 'str':
            norm.append(t); struct.append('S')
        elif k == 'num':
            norm.append(t); struct.append('N')
        elif k == 'id':
            code_tokens += 1
            norm.append(t)
            if t in C_KEYWORDS or prev == '.':   # keywords and property names keep their meaning
                struct.append(t)
            else:
                struct.append(names.setdefault(t, 'v%d' % len(names)))
        else:
            code_tokens += 1
            norm.append(t); struct.append(t)
        prev = t
    return h(' '.join(norm)), (h(' '.join(struct)) if code_tokens >= STRUCT_MIN_TOKENS else None)
