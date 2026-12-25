"""Shell: function symbols (so scripts can be sliced) and command-position words as call refs."""
import re
from .normalize import c_hashes, code_lines

_FN = re.compile(r'^[ \t]*(?:function[ \t]+([\w:.-]+)[ \t]*(?:\(\))?|([\w:.-]+)[ \t]*\(\))[ \t]*\{?', re.M)
_CMD = re.compile(r'(?:^|[;|&]|\$\(|`|\b(?:then|do|else)\b)[ \t]*([A-Za-z_][\w.-]*)')
_SKIP = frozenset('if then else elif fi for while until do done case esac in function return local export readonly '
                  'declare set unset shift echo printf test true false exit break continue eval exec source cd read '
                  'trap wait'.split())
_SOURCE = re.compile(r'^[ \t]*(?:source|\.)[ \t]+["\']?([^\s"\';]+)', re.M)


def _strip(line):
    line = re.sub(r'"(?:\\.|[^"\\])*"|\'[^\']*\'', '""', line)
    return re.sub(r'(^|\s)#.*$', r'\1', line)


def parse(src):
    lines = src.split('\n')
    clean = [_strip(l) for l in lines]
    syms = []
    for i, l in enumerate(clean):
        m = _FN.match(l)
        if not m or not (m.group(1) or m.group(2)):
            continue
        if '{' not in l and not (i + 1 < len(clean) and clean[i + 1].strip().startswith('{')):
            continue
        depth, end = 0, i
        for j in range(i, len(clean)):
            depth += clean[j].count('{') - clean[j].count('}')
            if depth <= 0 and j > i or (depth == 0 and j == i and '}' in clean[j]):
                end = j
                break
        else:
            end = len(clean) - 1
        name = m.group(1) or m.group(2)
        body = '\n'.join(lines[i:end + 1])
        norm, struct = c_hashes(body, hash_comments=True)
        syms.append({'name': name, 'qname': name, 'kind': 'function', 'start': i + 1, 'end': end + 1,
                     'signature': lines[i].strip()[:300], 'doc': _doc(lines, i), 'norm_hash': norm,
                     'struct_hash': struct, 'body_lines': code_lines(lines[i + 1:end + 1]), 'exported': 1})
    owner = [''] * (len(lines) + 2)
    for s in syms:
        for ln in range(s['start'], s['end'] + 1):
            owner[ln] = s['qname']
    refs = []
    for i, l in enumerate(clean):
        if _FN.match(l) and ('{' in l):
            continue
        for m in _CMD.finditer(l):
            w = m.group(1)
            if w in _SKIP or '=' in l[m.end(1):m.end(1) + 1]:
                continue
            refs.append({'caller': owner[i + 1], 'callee': w.rsplit('/', 1)[-1], 'full': w[:120], 'line': i + 1,
                         'kind': 'call'})
    imports = [{'module': m.group(1), 'names': [], 'line': src.count('\n', 0, m.start()) + 1,
                'tail': m.group(1).rsplit('/', 1)[-1], 'kind': 'source'} for m in _SOURCE.finditer(src)]
    return {'symbols': syms, 'imports': imports, 'refs': refs}


def _doc(lines, i):
    j = i - 1
    if j >= 0 and lines[j].strip().startswith('#') and not lines[j].startswith('#!'):
        return lines[j].strip().lstrip('#').strip()[:200]
    return ''
