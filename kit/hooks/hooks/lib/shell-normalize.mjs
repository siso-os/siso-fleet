// GENERATED from siso-os/siso-ecosystem .agents/hooks/shell-normalize.ts at 4fff0c3f1af91e82e4e91022a6a1638da7a033a4.
// Do not edit: fix it there, then run sync-shell-reader.mjs. body-sha256: 68e85bbd4aed08d0e34a76a60f8a68c93ed5c72bd106e18535c4c1936a53a38f
// shell-normalize: one normaliser for every guard. It reads a Bash command the way the shell would before running it,
// and never runs anything:
//   quotes, escapes and $'..' removed; NAME=value, export/declare/local/readonly, for-loop lists and ${V:-default}
//   expanded; $(which X), $(command -v X), $(echo X), $(printf ..) and `..` resolved; {a,b} brace lists expanded;
//   wrappers unwrapped (/usr/bin/x, \x, command, exec, env, timeout, nice, ionice, nohup, sudo, doas, xargs, stdbuf, setsid,
//   flock, busybox, uv run ...); nested scripts read recursively (bash -c, sh -c, eval, su -c, ssh host cmd, find -exec,
//   trap, $(..), <(..)), and so is a script that reaches a shell on its standard input (a heredoc, a here-string or a pipe,
//   also through ssh, docker exec or another shell); cd/pushd tracked so relative paths resolve.
// Interpreter one-liners (node -e, python -c, perl -e, ruby -e, php -r, deno eval, awk programs) come back as `inline`
// code; strings they hand to system/exec/spawn are read as shell again. Input it cannot read (an unterminated quote or
// substitution, a brace list or a script too long to follow) sets `broken`, and the guards fail closed on it.
import { posix } from 'node:path';

/** Reads a script file a command runs: (path as written, logical cwd, run through a shell explicitly) -> text or null. */

// ---- lexing ----------------------------------------------------------------------------------------------------------
const NAME_START = /[A-Za-z_]/;
const NAME_CHAR = /[A-Za-z0-9_]/;
const SPECIAL_VAR = /[@*#?$!0-9-]/;

class Lexer {
  i = 0;
           toks        = [];
  broken                = null;
          parts         = [];
          lit = '';
          litQ = false;
          inWord = false;
                   pending          = [];
                   s        ;
  constructor(s        ) { this.s = s; }

          push(ch        , q         )       {
    if (this.lit && this.litQ !== q) this.flushLit();
    this.lit += ch;
    this.litQ = q;
    this.inWord = true;
  }
          flushLit()       {
    if (this.lit) this.parts.push({ k: 'lit', s: this.lit, q: this.litQ });
    this.lit = '';
  }
          part(p      )       {
    this.flushLit();
    this.parts.push(p);
    this.inWord = true;
  }
          endWord()       {
    this.flushLit();
    if (this.inWord) this.toks.push({ t: 'w', w: { parts: this.parts } });
    this.parts = [];
    this.inWord = false;
  }
  /** The current word is a bare fd number (`2` in `2>file`). */
          takeFd()         {
    if (this.parts.length === 0 && /^\d+$/.test(this.lit) && !this.litQ) {
      const fd = this.lit;
      this.lit = '';
      this.inWord = false;
      return fd;
    }
    this.endWord();
    return '';
  }

  /** Index just past the `close` that balances the `open` at `start`, honouring quotes; -1 when unbalanced. With `docs`
   *  (a command substitution, not arithmetic) a heredoc's body is skipped whole: `$(cat <<'EOF'` / `it's` / `EOF` / `)`
   *  holds no quote, as in the shell. */
          balanced(start        , open        , close        , docs = false)         {
    let depth = 0;
    const waiting                                                             = [];
    for (let j = start; j < this.s.length; j++) {
      const c = this.s[j];
      if (c === '\n' && waiting.length) {
        const next = this.pastBodies(j + 1, waiting.splice(0));
        // -1 when a body never closes; a closed body ends past this newline, so the scan only ever moves forward
        if (next < j + 2) return -1;
        j = next - 1;
        continue;
      }
      if (docs && c === '<' && this.s[j + 1] === '<' && this.s[j + 2] !== '<') {
        const m = /^<<(-?)[ \t]*(?:'([^'\n]*)'|"([^"\n]*)"|\\?([^\s;&|()<>'"]+))/.exec(this.s.slice(j));
        if (m) {
          waiting.push({ delim: m[2] ?? m[3] ?? m[4] ?? '', strip: m[1] === '-' });
          j += m[0].length - 1;
          continue;
        }
      }
      if (c === '\\') { j++; continue; }
      if (c === "'") { const e = this.s.indexOf("'", j + 1); if (e < 0) return -1; j = e; continue; }
      if (c === '"') {
        let e = j + 1;
        while (e < this.s.length && this.s[e] !== '"') e += this.s[e] === '\\' ? 2 : 1;
        if (e >= this.s.length) return -1;
        j = e;
        continue;
      }
      if (c === open) depth++;
      else if (c === close) { depth--; if (depth === 0) return j + 1; }
    }
    return -1;
  }

  /** Index of the line after the last of these heredoc bodies, which start at `at`; -1 when the input ends inside one. */
          pastBodies(at        , docs                                                                    )         {
    const lines = this.s.slice(at).split('\n');
    let k = 0;
    for (const d of docs) {
      // each body ends at the first line after the previous one that is its delimiter (tabs stripped for <<-)
      k = lines.findIndex((line, x) => x >= k && (d.strip ? line.replace(/^\t+/, '') : line) === d.delim) + 1;
      if (k === 0) return -1;
    }
    return at + lines.slice(0, k).join('\n').length + 1;
  }

          dollar(q         )       {
    const s = this.s;
    const next = s[this.i + 1] ?? '';
    if (next === "'" && !q) { this.ansiC(); return; }
    if (next === '(' && s[this.i + 2] === '(') {
      const end = this.balanced(this.i + 1, '(', ')');
      if (end < 0) { this.broken = 'unterminated $(( ))'; this.i = s.length; return; }
      this.part({ k: 'arith', s: s.slice(this.i, end) });
      this.i = end;
      return;
    }
    if (next === '(') {
      const end = this.balanced(this.i + 1, '(', ')', true);
      if (end < 0) { this.broken = 'unterminated $( )'; this.i = s.length; return; }
      this.part({ k: 'sub', src: s.slice(this.i + 2, end - 1), q });
      this.i = end;
      return;
    }
    if (next === '{') {
      const end = this.balanced(this.i + 1, '{', '}');
      if (end < 0) { this.broken = 'unterminated ${ }'; this.i = s.length; return; }
      const body = s.slice(this.i + 2, end - 1);
      const m = /^([#!]?)([A-Za-z_][A-Za-z0-9_]*|[@*#?$!0-9-])(.*)$/s.exec(body);
      if (!m) this.part({ k: 'lit', s: s.slice(this.i, end), q });
      else {
        const rest = m[3] ?? '';
        const op = /^(:?[-=+?]|##?|%%?|\/\/?|:|\^\^?|,,?)/.exec(rest)?.[1] ?? '';
        this.part({ k: 'var', name: (m[1] ?? '') + (m[2] ?? ''), op, arg: rest.slice(op.length), q });
      }
      this.i = end;
      return;
    }
    if (NAME_START.test(next)) {
      let j = this.i + 1;
      while (j < s.length && NAME_CHAR.test(s[j] ?? '')) j++;
      this.part({ k: 'var', name: s.slice(this.i + 1, j), op: '', arg: '', q });
      this.i = j;
      return;
    }
    if (SPECIAL_VAR.test(next) && next !== '') {
      this.part({ k: 'var', name: next, op: '', arg: '', q });
      this.i += 2;
      return;
    }
    this.push('$', q);
    this.i++;
  }

          ansiC()       {
    const s = this.s;
    let j = this.i + 2;
    let out = '';
    const map                         = { n: '\n', t: '\t', r: '\r', a: '\x07', b: '\b', e: '\x1b', E: '\x1b', f: '\f', v: '\v', '\\': '\\', "'": "'", '"': '"', '?': '?' };
    for (; j < s.length && s[j] !== "'"; j++) {
      const c = s[j] ?? '';
      if (c !== '\\') { out += c; continue; }
      const d = s[j + 1] ?? '';
      const hex = /^x([0-9A-Fa-f]{1,2})/.exec(s.slice(j + 1));
      const uni = /^[uU]([0-9A-Fa-f]{1,8})/.exec(s.slice(j + 1));
      const oct = /^([0-7]{1,3})/.exec(s.slice(j + 1));
      if (hex?.[1]) { out += String.fromCharCode(Number.parseInt(hex[1], 16)); j += hex[0].length; }
      else if (uni?.[1]) { out += String.fromCodePoint(Number.parseInt(uni[1], 16)); j += uni[0].length; }
      else if (oct?.[1]) { out += String.fromCharCode(Number.parseInt(oct[1], 8)); j += oct[0].length; }
      else { out += map[d] ?? `\\${d}`; j++; }
    }
    if (j >= s.length) { this.broken = "unterminated $'"; this.i = s.length; return; }
    for (const ch of out) this.push(ch, true);
    this.inWord = true;
    this.i = j + 1;
  }

          backtick(q         )       {
    const s = this.s;
    let j = this.i + 1;
    let src = '';
    for (; j < s.length && s[j] !== '`'; j++) {
      if (s[j] === '\\' && (s[j + 1] === '`' || s[j + 1] === '\\' || s[j + 1] === '$')) { src += s[j + 1] ?? ''; j++; }
      else src += s[j] ?? '';
    }
    if (j >= s.length) { this.broken = 'unterminated backtick'; this.i = s.length; return; }
    this.part({ k: 'sub', src, q });
    this.i = j + 1;
  }

          double()       {
    const s = this.s;
    this.i++;
    this.inWord = true;
    while (this.i < s.length && s[this.i] !== '"') {
      const c = s[this.i] ?? '';
      if (c === '\\') {
        const d = s[this.i + 1] ?? '';
        if (d === '\n') { this.i += 2; continue; }
        if ('$`"\\'.includes(d)) { this.push(d, true); this.i += 2; continue; }
        this.push('\\', true);
        this.i++;
        continue;
      }
      if (c === '$') { this.dollar(true); continue; }
      if (c === '`') { this.backtick(true); continue; }
      this.push(c, true);
      this.i++;
    }
    if (this.i >= s.length) { this.broken = 'unterminated double quote'; return; }
    this.i++;
  }

  /** Heredoc bodies start on the line after the one that opened them. */
          heredocs()       {
    for (const r of this.pending.splice(0)) {
      const lines           = [];
      let closed = false;
      // Bounded by the input: every pass consumes at least one character.
      while (!closed && this.i < this.s.length) {
        const nl = this.s.indexOf('\n', this.i);
        const line = this.s.slice(this.i, nl < 0 ? this.s.length : nl);
        this.i = nl < 0 ? this.s.length : nl + 1;
        if ((r.strip ? line.replace(/^\t+/, '') : line) === r.delim) closed = true;
        else lines.push(line);
      }
      r.body = lines.join('\n');
      if (!closed) return; // the input ended inside this heredoc: later ones have no body either
    }
  }

          redirect(op        , fd        )       {
    const r        = { op, fd, target: null, body: null, delim: '', strip: op === '<<-' };
    this.toks.push({ t: 'r', r });
  }

  run()       {
    const s = this.s;
    while (this.i < s.length && this.broken === null) {
      const c = s[this.i] ?? '';
      const two = s.slice(this.i, this.i + 2);
      const three = s.slice(this.i, this.i + 3);
      if (c === '\n') {
        this.endWord();
        this.toks.push({ t: 'op', op: ';' });
        this.i++;
        if (this.pending.length) this.heredocs();
        continue;
      }
      if (c === ' ' || c === '\t' || c === '\r') { this.endWord(); this.i++; continue; }
      if (c === '#' && !this.inWord) {
        const nl = s.indexOf('\n', this.i);
        this.i = nl < 0 ? s.length : nl;
        continue;
      }
      if (c === '\\') {
        const d = s[this.i + 1];
        if (d === '\n') { this.i += 2; continue; }
        if (d === undefined) { this.push('\\', false); this.i++; continue; }
        this.push(d, true);
        this.i += 2;
        continue;
      }
      if (c === "'") {
        const e = s.indexOf("'", this.i + 1);
        if (e < 0) { this.broken = 'unterminated single quote'; break; }
        const body = s.slice(this.i + 1, e);
        if (body === '') { this.flushLit(); this.inWord = true; } else for (const ch of body) this.push(ch, true);
        this.i = e + 1;
        continue;
      }
      if (c === '"') { this.double(); continue; }
      if (c === '$' && s[this.i + 1] === '"') { this.i++; this.double(); continue; }
      if (c === '$') { this.dollar(false); continue; }
      if (c === '`') { this.backtick(false); continue; }
      if ((c === '<' || c === '>') && s[this.i + 1] === '(' ) {
        const end = this.balanced(this.i + 1, '(', ')', true);
        if (end < 0) { this.broken = 'unterminated process substitution'; break; }
        this.part({ k: 'proc', src: s.slice(this.i + 2, end - 1) });
        this.i = end;
        continue;
      }
      if (three === '<<<' ) { const fd = this.takeFd(); this.redirect('<<<', fd); this.i += 3; continue; }
      if (three === '<<-') { const fd = this.takeFd(); this.redirect('<<-', fd); this.i += 3; continue; }
      if (two === '<<') { const fd = this.takeFd(); this.redirect('<<', fd); this.i += 2; continue; }
      if (three === '&>>') { this.endWord(); this.redirect('&>>', ''); this.i += 3; continue; }
      if (two === '&>') { this.endWord(); this.redirect('&>', ''); this.i += 2; continue; }
      if (c === '>' || c === '<') {
        const fd = this.takeFd();
        const op = ['>>', '>|', '>&', '<&', '<>'].includes(two) ? two : c;
        this.redirect(op, fd);
        this.i += op.length;
        continue;
      }
      if (two === '&&' || two === '||' || two === ';;' || two === '|&') { this.endWord(); this.toks.push({ t: 'op', op: two }); this.i += 2; continue; }
      if (c === ';' || c === '&' || c === '|' || c === '(' || c === ')') { this.endWord(); this.toks.push({ t: 'op', op: c }); this.i++; continue; }
      this.push(c, false);
      this.i++;
    }
    this.endWord();
    if (this.pending.length) this.heredocs();
  }

  /** Called by the parser when it binds a heredoc delimiter word. */
  queue(r       )       { this.pending.push(r); }
}

/** Tokens, with each redirect bound to its target word and each heredoc to its body. */
function lex(src        )                                         {
  // Heredoc delimiters are known only after the word following `<<` is lexed, so lex line by line: a first pass finds
  // the delimiters, a second pass (on the same lexer) reads bodies when it meets the newline.
  const lx = new Lexer(src);
  const orig = lx.toks;
  const push = orig.push.bind(orig);
  let awaitDelim               = null;
  orig.push = (...items       )         => {
    for (const t of items) {
      if (awaitDelim && t.t === 'w') {
        const d = wordLiteral(t.w);
        awaitDelim.delim = d;
        lx.queue(awaitDelim);
        awaitDelim = null;
        push(t);
        continue;
      }
      if (t.t === 'r' && (t.r.op === '<<' || t.r.op === '<<-')) awaitDelim = t.r;
      push(t);
    }
    return orig.length;
  };
  lx.run();
  return { toks: orig, broken: lx.broken };
}

/** A word's text with expansions shown as written (used for heredoc delimiters and messages). */
function wordLiteral(w      )         {
  return w.parts.map((p) => (p.k === 'lit' ? p.s : p.k === 'var' ? `$${p.name}` : p.k === 'sub' ? `$(${p.src})` : p.k === 'proc' ? `<(${p.src})` : p.s)).join('');
}

// ---- parsing ---------------------------------------------------------------------------------------------------------

function group(toks                )           {
  const out           = [];
  let cur         = { words: [], redirs: [], pipe: 0, stage: 0, next: '', prev: '' };
  let pipe = 0;
  let pendingRedir               = null;
  const close = (op        )       => {
    cur.next = op;
    out.push(cur);
    const piped = op === '|' || op === '|&';
    if (!piped) pipe++;
    cur = { words: [], redirs: [], pipe, stage: piped ? cur.stage + 1 : 0, next: '', prev: op };
  };
  for (const t of toks) {
    if (t.t === 'w') {
      if (pendingRedir) {
        if (pendingRedir.op !== '<<' && pendingRedir.op !== '<<-') pendingRedir.target = t.w;
        pendingRedir = null;
        continue;
      }
      cur.words.push(t.w);
    } else if (t.t === 'r') {
      cur.redirs.push(t.r);
      pendingRedir = t.r;
    } else close(t.op);
  }
  close('');
  return out.filter((c) => c.words.length || c.redirs.length || c.next === '(' || c.prev === ')');
}

// ---- evaluation ------------------------------------------------------------------------------------------------------
/** What a command reads on standard input: a script's text, or null when `from` made it and it cannot be known. */

/** `stdin` is asked only by a shell that reads one: a producer is evaluated for that and nothing else. */

const NO_STDIN = ()       => null;
const MAX_ALTS = 16;
/** Past these the reader stops and says so: a hook that is still reading when it times out lets the command run. */
const MAX_BRACE_WORDS = 1024;
const MAX_COMMANDS = 10_000;
const MAX_DEPTH = 6;
const RESERVED = new Set(['if', 'then', 'else', 'elif', 'fi', 'do', 'done', 'while', 'until', '!', '{', '}', 'time', 'esac', 'select', 'coproc']);
/** Variables the agent's shell always sets: `${HOME:-x}` is $HOME there, and x in a child shell that cleared it. */
const ALWAYS_SET = new Set(['HOME', 'PWD', 'OLDPWD']);
/** git's global options that take the next word as their value. */
const GIT_VALUED = new Set(['-C', '-c', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--config-env']);
/** The cwd after `git -C dir` from `cwd`: unknown ('?') once a variable or substitution names the directory. */
function gitChdir(cwd        , dir        )         {
  if (dir.includes('$(') || /\$[A-Za-z_{]/.test(dir)) return '?';
  if (dir.startsWith('/') || dir === '~' || dir.startsWith('~/')) return posix.normalize(dir);
  return cwd === '?' ? '?' : posix.normalize(posix.join(cwd, dir));
}

const cross = (a          , b          )           => {
  const out           = [];
  for (const x of a) for (const y of b) { if (out.length >= MAX_ALTS) return out; out.push(x + y); }
  return out;
};

/** `pre{a,b}post` -> prepost words; numeric ranges left alone. Null past MAX_BRACE_WORDS: each list multiplies the words. */
function braces(word        )                  {
  const out           = [];
  const todo = [word];
  for (let w = todo.pop(); w !== undefined; w = todo.pop()) {
    const m = /^(.*?)\{([^{}]*,[^{}]*)\}(.*)$/s.exec(w);
    if (!m) { out.push(w); continue; }
    const [, pre = '', body = '', post = ''] = m;
    todo.push(...body.split(',').map((x) => `${pre}${x}${post}`).toReversed());
    if (out.length + todo.length > MAX_BRACE_WORDS) return null;
  }
  return out;
}

/** Splits an unquoted value into words, keeping the text of a substitution nobody could work out (`$(pgrep -f x)`) whole. */
function fields(value        )           {
  const out           = [];
  let word = '';
  let open = 0;
  for (let i = 0; i < value.length; i++) {
    const ch = value.charAt(i);
    if (ch === '(' && (open > 0 || value[i - 1] === '$')) open++;
    else if (ch === ')' && open > 0) open--;
    if (open === 0 && /[ \t\n]/.test(ch)) { out.push(word); word = ''; } else word += ch;
  }
  return (open > 0 ? value.split(/[ \t\n]+/) : [...out, word]).filter(Boolean);
}

class Evaluator {
           cmds        = [];
           inline           = [];
           texts           = [];
           opaque           = [];
  broken                = null;
          pipes = 0;
  /** A shell read a standard input nothing had given it yet: `{ bash; } <<E` hands it over after the group closes. */
          unfed = false;
                   readScript                     ;
                   budget                  ;
  constructor(readScript                      = null, budget                   = { left: MAX_COMMANDS }) { this.readScript = readScript; this.budget = budget; }

  /** Alternatives for one word: each alternative is the word's argv contribution after splitting. */
          word(w      , env     , depth        , refs          , flags                                                         )             {
    let alts           = [''];
    let split = false;
    let plainLiteral = true;
    for (const p of w.parts) {
      if (p.k === 'lit') {
        if (p.q) plainLiteral = false;
        else if (p === w.parts[0] && p.s.startsWith('~')) flags.dynamic = true; // the shell swaps a leading ~ for a home directory
        alts = cross(alts, [p.s]);
        continue;
      }
      plainLiteral = false;
      if (p.k === 'arith') { flags.dynamic = true; alts = cross(alts, [p.s]); continue; }
      if (p.k === 'proc') { this.nested(p.src, env, depth + 1); alts = cross(alts, ['/dev/fd/63']); continue; }
      if (p.k === 'sub') {
        this.nested(p.src, env, depth + 1);
        const out = this.staticOutput(p.src, env, depth + 1);
        if (out === null) { flags.dynamic = true; alts = cross(alts, [`$(${p.src})`]); }
        else alts = cross(alts, [out]);
        if (!p.q) split = true;
        continue;
      }
      const known = env.vars.get(p.name.replace(/^[#!]/, ''));
      const defaulting = p.op === ':-' || p.op === '-' || p.op === ':=' || p.op === '=';
      if (known && !p.name.startsWith('#') && !p.name.startsWith('!')) {
        alts = cross(alts, p.op === ':+' || p.op === '+' ? [p.arg] : known);
      } else if (defaulting) {
        const inner = this.word(lexWord(p.arg), env, depth, refs, flags).map((x) => x.join(' '));
        // Both values are judged where either can expand: the default first, as a redirect or assignment takes only that.
        if (ALWAYS_SET.has(p.name)) { refs.push(p.name); flags.dynamic = true; inner.push(`$${p.name}`); }
        alts = cross(alts, inner);
      } else {
        refs.push(p.name.replace(/^[#!]/, ''));
        if (!/^[0-9@*#?$!-]$/.test(p.name)) flags.dynamic = true;
        alts = cross(alts, [p.op ? `\${${p.name}${p.op}${p.arg}}` : `$${p.name}`]);
      }
      if (!p.q) split = true;
    }
    return alts.map((a) => {
      const listed = plainLiteral ? braces(a) : null;
      if (plainLiteral && listed === null) this.broken = `a brace list of over ${String(MAX_BRACE_WORDS)} words`;
      const out = listed ?? (split ? fields(a) : [a]);
      for (const x of out) if (/[*?[]/.test(x)) (plainLiteral ? flags.globs : flags.pinned).push(x);
      return out;
    });
  }

          evalWords(words                 , env     , depth        )            {
    const refs           = [];
    const flags = { dynamic: false, globs: []            , pinned: []             };
    let variants             = [[]];
    for (const w of words) {
      const alts = this.word(w, env, depth, refs, flags);
      const next             = [];
      for (const v of variants) for (const a of alts) if (next.length < MAX_ALTS) next.push([...v, ...a]);
      variants = next;
    }
    return { words: variants, envRefs: refs, dynamic: flags.dynamic, globs: flags.globs.filter((g) => !flags.pinned.includes(g)) };
  }

  /** The output of `$(src)` when it is knowable without running it, else null. */
          staticOutput(src        , env     , depth        )                {
    if (depth > MAX_DEPTH) return null;
    const sub = new Evaluator(this.readScript, this.budget);
    sub.run(src, { ...env, vars: new Map(env.vars) }, depth);
    const top = sub.cmds.filter((c) => c.depth === depth);
    if (top.length !== 1) return null;
    const c = top[0];
    if (!c) return null;
    const [name = '', ...args] = c.cmd;
    if (name === 'which' || name === 'whence') return args.findLast((a) => !a.startsWith('-')) ?? null;
    if (name === 'command' && (args[0] === '-v' || args[0] === '-V')) return args[1] ?? null;
    if (name === 'type' && args.some((a) => a === '-p' || a === '-P')) return args.findLast((a) => !a.startsWith('-')) ?? null;
    if (name === 'echo') return args.filter((a) => !/^-[neE]+$/.test(a)).join(' ');
    if (name === 'printf') {
      const [fmt = '', ...rest] = args.filter((a) => a !== '--');
      let k = 0;
      return fmt.replace(/%[-0-9.]*[sdb]/g, () => rest[k++] ?? '').replace(/\\n/g, '\n');
    }
    if (name === 'basename') return args[0] ? posix.basename(args[0]) : null;
    if (name === 'cat') { const h = c.redirs.find((r) => r.body !== null); return h?.body?.trim() ?? null; }
    return null;
  }

          nested(src        , env     , depth        , remote = false)       {
    if (depth > MAX_DEPTH) { this.broken = 'nesting deeper than 6 levels'; return; }
    this.run(src, { ...env, vars: new Map(env.vars), aliases: new Map(env.aliases) }, depth, remote);
  }

  /** `shell` takes its commands from standard input: read them, or say that nobody can. */
          feed(stdin              , shell        , env     , depth        )       {
    if (stdin === null) this.unfed = true;
    else if (stdin.body === null) this.opaque.push(`${stdin.from} | ${shell}`);
    else this.nested(stdin.body, { ...env, stdin: NO_STDIN }, depth, stdin.remote);
  }

  /** What the command before raws[idx] in its pipeline writes. */
          piped(raws                   , idx        , env     , depth        )               {
    const producer = raws[idx - 1];
    if (!producer) return null;
    const argv = this.evalWords(producer.words, env, depth).words[0] ?? [];
    const [name = '', ...args] = unwrap(argv).cmd;
    const plain = args.filter((a) => !/^-[neE]+$/.test(a));
    if (name === 'echo' || name === 'printf') return { body: plain.join(' '), from: name, remote: false };
    // cat and tee hand on what they read.
    if (name === 'tee' || (name === 'cat' && args.every((a) => a.startsWith('-')))) {
      const own = producer.redirs.find((r) => r.body !== null)?.body ?? null;
      if (own !== null) return { body: own, from: name, remote: false };
      const before = producer.stage > 0 ? this.piped(raws, idx - 1, env, depth) : env.stdin();
      if (before !== null) return before;
    }
    return { body: null, from: argv.join(' '), remote: false };
  }

  run(src        , env     , depth        , remote = false)       {
    this.texts.push(src);
    const { toks, broken } = lex(src);
    if (broken) this.broken = broken;
    const raws = group(toks);
    const pipeBase = this.pipes;
    for (let idx = 0; idx < raws.length; idx++) {
      const raw = raws[idx];
      if (!raw) continue;
      if (--this.budget.left < 0) { this.broken = `more than ${String(MAX_COMMANDS)} commands`; return; }
      const after = raws[idx + 1];
      this.pipes = Math.max(this.pipes, pipeBase + raw.pipe + 1);
      // `name ( )` is a function definition header, not a call.
      if (raw.next === '(' && after && after.words.length === 0 && after.next === ')') { idx++; continue; }
      // `case x in pat) ...`: the pattern ends with `)` and is not a command.
      if (env.caseDepth > 0 && raw.next === ')' && raw.words.length <= 1) continue;
      this.command(raw, env, depth, pipeBase + raw.pipe, raws, idx, remote);
    }
  }

          command(raw        , env     , depth        , pipe        , raws                   , idx        , remote         )       {
    let words = [...raw.words];
    // Reserved words lead a compound command; the command they guard follows.
    while (words.length) {
      const first = words[0];
      const lit = first && first.parts.length === 1 && first.parts[0]?.k === 'lit' && !first.parts[0].q ? first.parts[0].s : null;
      if (lit === null) break;
      if (lit === 'case') { env.caseDepth++; return; }
      if (lit === 'esac') { env.caseDepth = Math.max(0, env.caseDepth - 1); words = words.slice(1); continue; }
      if (lit === 'for') { this.forLoop(words.slice(1), env, depth); return; }
      if (lit === 'function') { return; }
      if (!RESERVED.has(lit)) break;
      words = words.slice(1);
    }
    // Leading NAME=value words are assignments.
    const assigns = new Map                ();
    while (words.length) {
      const first = words[0];
      const p0 = first?.parts[0];
      if (!first || !p0 || p0.k !== 'lit' || p0.q) break;
      const m = /^([A-Za-z_][A-Za-z0-9_]*)\+?=(.*)$/s.exec(p0.s);
      if (!m) break;
      const valueWord       = { parts: [{ k: 'lit', s: m[2] ?? '', q: true }, ...first.parts.slice(1).map((p) => (p.k === 'lit' ? Object.assign({}, p, { q: true }) : p))] };
      const v = this.evalWords([valueWord], env, depth).words.map((x) => x.join(' '));
      assigns.set(m[1] ?? '', v[0] ?? '');
      if (v.length > 1) env.vars.set(m[1] ?? '', v);
      words = words.slice(1);
    }
    const redirRefs           = [];
    const redirs             = raw.redirs.map((r) => {
      if (!r.target) return { op: r.op, fd: r.fd, target: '', body: r.body };
      const ev = this.evalWords([r.target], env, depth);
      redirRefs.push(...ev.envRefs);
      return { op: r.op, fd: r.fd, target: ev.words[0]?.join(' ') ?? '', body: r.body };
    });
    if (!words.length) {
      for (const [k, v] of assigns) if (!env.vars.has(k) || (env.vars.get(k)?.length ?? 0) <= 1) env.vars.set(k, [v]);
      if (redirs.length) this.emit(['true'], [], new Map(), redirs, env, depth, pipe, raw.stage, redirRefs, false, false, remote, []);
      const late = ownStdin(redirs);
      if (late && this.unfed) { this.unfed = false; this.feed(late, '', env, depth + 1); }
      return;
    }
    const ev = this.evalWords(words, env, depth);
    const own = ownStdin(redirs);
    const here      = own !== undefined ? { ...env, stdin: () => own } : raw.stage > 0 ? { ...env, stdin: () => this.piped(raws, idx, env, depth) } : env;
    for (const argv0 of ev.words) {
      let argv = argv0;
      const alias = env.aliases.get(argv[0] ?? '');
      if (alias) argv = [...alias, ...argv.slice(1)];
      const firstPart = words[0]?.parts[0];
      const dynamicName = ev.dynamic && firstPart !== undefined && firstPart.k !== 'lit' && (argv[0] ?? '$').startsWith('$');
      this.emit(argv, argv, assigns, redirs, here, depth, pipe, raw.stage, [...ev.envRefs, ...redirRefs], dynamicName, ev.dynamic, remote, ev.globs);
      this.effects(argv, env);
    }
  }

          forLoop(words                 , env     , depth        )       {
    const name = words[0] && wordLiteral(words[0]);
    if (!name || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) return;
    const inAt = words.findIndex((w) => wordLiteral(w) === 'in');
    if (inAt < 0) return;
    const items = this.evalWords(words.slice(inAt + 1), env, depth).words[0] ?? [];
    env.vars.set(name, items.length ? items.slice(0, MAX_ALTS) : ['']);
  }

  /** Builtins that change the evaluation environment. */
          effects(argv                   , env     )       {
    const [name = '', ...args] = argv;
    if (name === 'cd' || name === 'pushd') {
      const target = args.find((a) => !/^-[LPe@]+$/.test(a));
      if (target === undefined) env.cwd = '~';
      else if (target === '~' || target.startsWith('~/')) env.cwd = posix.normalize(target);
      else if (target === '-' || target.includes('$(') || /\$[A-Za-z_{]/.test(target)) env.cwd = target.includes('/') ? `?/${target}` : '?';
      else env.cwd = env.cwd === '?' ? `?/${target}` : posix.normalize(target.startsWith('/') ? target : posix.join(env.cwd, target));
    } else if (name === 'popd') env.cwd = '?';
    else if (['export', 'declare', 'typeset', 'local', 'readonly'].includes(name)) {
      for (const a of args) {
        const m = /^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/s.exec(a);
        if (m) env.vars.set(m[1] ?? '', [m[2] ?? '']);
      }
    } else if (name === 'unset') for (const a of args) env.vars.delete(a);
    else if (name === 'alias') {
      for (const a of args) {
        const m = /^([^=\s]+)=(.*)$/s.exec(a);
        if (m) env.aliases.set(m[1] ?? '', (m[2] ?? '').split(/\s+/).filter(Boolean));
      }
    }
  }

          emit(argv          , full          , assigns                             , redirs            , env     , depth        , pipe        ,
    stage        , envRefs          , dynamicName         , dynamicArgs         , remote         , globs                   )       {
    const u = unwrap(full);
    if (u.unreadable !== null) this.broken = u.unreadable;
    let cwd = env.cwd;
    const name = u.cmd[0] ?? '';
    // git's global -C options, in order, before the subcommand (`git grep -C 3` is context lines, not a directory).
    const globals = name === 'git' ? u.cmd : [];
    for (let k = 1; k < globals.length && globals[k]?.startsWith('-') === true; k++) {
      const x = globals[k] ?? '';
      if (!GIT_VALUED.has(x)) continue;
      const dir = globals[++k] ?? '';
      if (x === '-C' && dir !== '') cwd = gitChdir(cwd, dir);
    }
    const cmd      = { argv, cmd: u.cmd, name, program: u.program, wrappers: u.wrappers, assigns: new Map([...assigns, ...u.assigns]), redirs, cwd, depth, pipe, stage,
      envRefs, dynamicName, dynamicArgs, remote, globs };
    this.cmds.push(cmd);
    this.nestedScripts(cmd, u.script, env, depth);
  }

  /** Scripts a command hands to another interpreter. */
          nestedScripts(c     , wrapperScript               , env     , depth        )       {
    const next = depth + 1;
    if (wrapperScript !== null) this.nested(wrapperScript, env, next);
    const [name = '', ...args] = c.cmd;
    const how = shellCall(name, args);
    if (how?.script !== undefined && how.script !== null) this.nested(how.script, env, next);
    else if (how?.stdin === true) this.feed(env.stdin(), c.cmd.join(' '), env, next);
    if (name === 'trap') { const act = args.find((a) => a !== '--') ?? '-'; if (!act.startsWith('-')) this.nested(act, { ...env, stdin: NO_STDIN }, next); }
    if (name === 'eval') this.nested(args.join(' '), env, next);
    // Script files: `sh deploy.sh`, `source env.sh`, `./deploy.sh`. A script written by one call and run by the next is
    // read like an inline one, so writing the command to a file first does not hide it.
    if (this.readScript) {
      const viaShell = SHELLS.has(name) ? how?.file : undefined;
      const file = viaShell ?? (name === 'source' || name === '.' ? args[0] : c.program.includes('/') ? c.program : undefined);
      const body = file === undefined ? null : this.readScript(file, c.cwd, viaShell !== undefined || name === 'source' || name === '.');
      if (body !== null) this.nested(body, env, next);
    }
    if (name === 'ssh' || name === 'mosh') {
      const remoteCmd = sshRemote(args);
      const there      = { ...env, cwd: '?', stdin: () => { const got = sshStdin(args) ? env.stdin() : null; return got === null ? null : { ...got, remote: true }; } };
      if (remoteCmd) {
        this.texts.push(remoteCmd);
        const sub = new Evaluator(this.readScript, this.budget);
        sub.run(remoteCmd, { ...there, vars: new Map(env.vars) }, next, true);
        this.absorb(sub);
      } else if (name === 'ssh') this.feed(there.stdin(), c.cmd.join(' '), there, next); // the login shell reads it
    }
    if (name === 'find') {
      for (let k = 0; k < args.length; k++) {
        if (!['-exec', '-execdir', '-ok', '-okdir'].includes(args[k] ?? '')) continue;
        const end = args.findIndex((a, j) => j > k && (a === ';' || a === '+'));
        const sub = args.slice(k + 1, end < 0 ? undefined : end);
        if (sub.length) this.nested(sub.map(quoteArg).join(' '), env, next);
      }
    }
    // `docker exec box sh -c '...'`, `kubectl exec -- bash -c '...'`: a shell with -c anywhere in the argv.
    for (let k = 1; k < c.cmd.length; k++) {
      if (!SHELLS.has(posix.basename(c.cmd[k] ?? ''))) continue;
      if (k === 0) continue;
      const inner = name === 'ssh' ? null : shellCall(posix.basename(c.cmd[k] ?? ''), c.cmd.slice(k + 1));
      if (inner !== null && inner.script !== null) this.nested(inner.script, env, next);
      else if (inner?.stdin === true && CARRIERS.has(name)) this.feed(env.stdin(), c.cmd.join(' '), env, next);
      break;
    }
    const code = inlineCode(c.cmd, INTERPRETERS.test(name) ? env.stdin()?.body ?? null : null);
    if (code) {
      this.inline.push({ lang: code.lang, code: code.code, cwd: c.cwd, depth: next });
      // The program was read from standard input, or it owns it: what it starts cannot read that text again.
      for (const s of execStrings(code.code, code.lang)) this.nested(s, { ...env, stdin: NO_STDIN }, next);
    }
  }

          absorb(sub           )       {
    this.cmds.push(...sub.cmds);
    this.inline.push(...sub.inline);
    this.texts.push(...sub.texts);
    this.opaque.push(...sub.opaque);
    if (sub.broken) this.broken = sub.broken;
  }
}

function lexWord(src        )       {
  const { toks } = lex(src.replace(/^"|"$/g, ''));
  const parts         = [];
  for (const t of toks) {
    if (t.t !== 'w') continue;
    if (parts.length) parts.push({ k: 'lit', s: ' ', q: true });
    parts.push(...t.w.parts);
  }
  return { parts };
}

const quoteArg = (a        )         => (/^[A-Za-z0-9_./:=@%+-]+$/.test(a) ? a : `'${a.replace(/'/g, `'\\''`)}'`);

// ---- wrappers --------------------------------------------------------------------------------------------------------
const SHELLS = new Set(['sh', 'bash', 'zsh', 'dash', 'ksh', 'mksh', 'ash', 'fish', 'yash', 'posh', 'rbash']);

/** Programs that run a shell somewhere else and hand it their standard input. */
const CARRIERS = new Set(['docker', 'podman', 'nerdctl', 'kubectl', 'oc', 'lxc', 'incus', 'limactl', 'multipass', 'orb', 'machinectl', 'chroot']);
const INTERPRETERS = /^(?:node|nodejs|bun|tsx|ts-node|esno|vite-node|deno|python[\d.]*|pypy[\d.]*|perl|ruby|php|lua|osascript)$/;

/** A redirect's own standard input: its text, null when it is a file nobody read, undefined when nothing redirects it. */
function ownStdin(redirs                     )                           {
  const text = redirs.find((r) => r.op === '<<<')?.target ?? redirs.find((r) => r.body !== null)?.body ?? null;
  if (text !== null) return { body: text, from: 'a heredoc', remote: false };
  return redirs.some((r) => r.op === '<' && (r.fd === '' || r.fd === '0')) ? null : undefined;
}

/** Where a shell started with `args` takes its commands from: -c's script, standard input, or a file. Null: not a shell. */

function shellCall(name        , args                   )                   {
  if (name === 'su' || name === 'runuser' || name === 'script') {
    const k = args.findIndex((a) => /^-[a-zA-Z]*c$/.test(a) || a === '--command');
    return { script: k < 0 ? null : args[k + 1] ?? '', stdin: k < 0 && (name !== 'script' || args.every((a) => a.startsWith('-'))), file: undefined };
  }
  if (!SHELLS.has(name)) return null;
  let c = false;
  let s = false;
  let k = 0;
  for (; k < args.length; k++) {
    const a = args[k] ?? '';
    if (a === '--' || a === '-') { k++; break; }
    if (a === '--rcfile' || a === '--init-file') { k++; continue; }
    if (a.startsWith('--')) continue;
    if (!/^[-+][a-zA-Z]/.test(a)) break;
    if (a.startsWith('-') && a.includes('c')) c = true;
    if (a.startsWith('-') && a.includes('s')) s = true;
    if (/[oO]$/.test(a)) k++; // `-o pipefail`, `-euo pipefail`, `+O extglob`: the option's name is the next word
  }
  const first = args[k];
  if (c) return { script: first ?? '', stdin: false, file: undefined };
  const stdin = s || first === undefined || first === '/dev/stdin' || first === '/dev/fd/0';
  return { script: null, stdin, file: stdin ? undefined : first };
}

/** The remote command of `ssh [opts] host cmd...`. */
function sshRemote(args                   )         {
  const withArg = new Set(['-b', '-c', '-D', '-E', '-e', '-F', '-I', '-i', '-J', '-L', '-l', '-m', '-O', '-o', '-p', '-Q', '-R', '-S', '-W', '-w', '-B', '-P']);
  let k = 0;
  for (; k < args.length; k++) {
    const a = args[k] ?? '';
    if (withArg.has(a)) { k++; continue; }
    if (a.startsWith('-')) continue;
    break;
  }
  return args.slice(k + 1).join(' ');
}

/** Whether ssh passes its standard input on: -n and -f (alone or in a cluster) take it from /dev/null. */
const sshStdin = (args                   )          => !args.slice(0, Math.max(0, args.findIndex((a) => !a.startsWith('-')))).some((a) => /^-[a-zA-Z]*[nf]/.test(a));

/** `unreadable`: why the program that runs cannot be named from the words (an `env -S` escape), which makes the command unreadable. */

/** env's options that take a value, by the full long name; getopt takes any prefix of one, and each of these starts with its own letter. */
const ENV_VALUED                                   = { unset: 'u', chdir: 'C', 'split-string': 'S', argv0: 'a' };

const skipOpts = (args          , withValue                     , stopAtFirstPlain = true)           => {
  let k = 0;
  while (k < args.length) {
    const a = args[k] ?? '';
    if (a === '--') return args.slice(k + 1);
    if (!a.startsWith('-') || a === '-') return stopAtFirstPlain ? args.slice(k) : args.slice(k);
    if (withValue.has(a)) k += 2;
    else k += 1;
  }
  return [];
};

/** Peels wrapper programs off argv until the program that really runs is first. */
function unwrap(argv                   )            {
  let cmd = [...argv];
  const wrappers           = [];
  const assigns = new Map                ();
  let script                = null;
  let unreadable                = null;
  let program = cmd[0] ?? '';
  for (let guard = 0; guard < 24 && cmd.length; guard++) {
    program = cmd[0] ?? '';
    const name = posix.basename(cmd[0] ?? '').toLowerCase();
    const rest = cmd.slice(1);
    if (name === 'command' || name === 'builtin') {
      if (rest[0] === '-v' || rest[0] === '-V') { cmd = [name, ...rest]; break; }
      wrappers.push(name);
      cmd = rest.filter((a, k) => !(k === 0 && a === '-p'));
      continue;
    }
    if (['exec', 'nohup', 'time', 'chronic', 'unbuffer', 'setsid', 'caffeinate', 'nocorrect', 'noglob', 'busybox', 'toybox', 'catchsegv', 'proxychains',
      'proxychains4', 'torsocks', 'gtime', 'rlwrap', 'stdbuf', 'gnohup', 'nsenter', 'unshare', 'firejail', 'systemd-run', 'run0', 'pkexec'].includes(name)) {
      wrappers.push(name);
      cmd = skipOpts(rest, new Set(['-a', '-f', '-o', '-i', '-e', '-t', '-u', '-p', '--unit', '-n']));
      continue;
    }
    if (name === 'env' || name === 'genv') {
      wrappers.push(name);
      const args = [...rest];
      let k = 0;
      for (; k < args.length; k++) {
        const a = args[k] ?? '';
        // -u, -C, -S, -a (and BSD's -P, -L, -U) take a value, attached (`-uX`, `-iS"cat x"`, `--ch=d`) or the next word. -S splits
        // its value into words that take its place, options included, as env does (`env -S"-i cat x"`); quotes in it only group.
        const short = /^-[0iv]*([uCSaPLU])(.*)$/s.exec(a);
        const long = /^--([^=]+)(?:=(.*))?$/s.exec(a);
        const full = Object.keys(ENV_VALUED).find((n) => long !== null && n.startsWith(long[1] ?? ''));
        const opt = short?.[1] ?? ENV_VALUED[full ?? ''];
        if (opt !== undefined) {
          const attached = short ? short[2] || undefined : long?.[2];
          const value = attached ?? args[++k] ?? '';
          // -S's escapes (`\_` splits, `\c` ends) and `${VAR}` change its words in ways not modelled here.
          if (opt === 'S' && /[\\$]/.test(value)) unreadable = 'env -S with a backslash escape or ${VAR}';
          if (opt === 'S') args.splice(k + 1, 0, ...value.split(/\s+/).filter(Boolean).map((w) => w.replace(/["']/g, '')));
          continue;
        }
        if (a.startsWith('-')) continue;
        const m = /^([A-Za-z_][A-Za-z0-9_]*)=(.*)$/s.exec(a);
        if (m) { assigns.set(m[1] ?? '', m[2] ?? ''); continue; }
        break;
      }
      cmd = args.slice(k);
      if (!cmd.length) { cmd = [name, ...rest.filter((a) => a.startsWith('-'))]; wrappers.pop(); break; }
      continue;
    }
    if (name === 'timeout' || name === 'gtimeout') {
      wrappers.push('timeout');
      const r = skipOpts(rest, new Set(['-s', '--signal', '-k', '--kill-after']));
      cmd = r.slice(1);
      continue;
    }
    if (name === 'nice' || name === 'ionice' || name === 'chrt' || name === 'taskset' || name === 'cpulimit') {
      wrappers.push(name);
      const r = skipOpts(rest, new Set(['-n', '-c', '-p', '-l', '--adjustment', '--class', '--classdata']));
      cmd = name === 'chrt' || name === 'taskset' ? r.slice(1) : r;
      continue;
    }
    if (name === 'sudo' || name === 'doas') {
      wrappers.push(name);
      cmd = skipOpts(rest, new Set(['-u', '-g', '-h', '-p', '-C', '-T', '-r', '-t', '-D', '-U']));
      continue;
    }
    if (name === 'xargs') {
      wrappers.push('xargs');
      const r = skipOpts(rest, new Set(['-I', '-n', '-L', '-P', '-d', '-E', '-s', '-a', '--max-args', '--max-procs', '--delimiter', '--arg-file', '--replace']));
      cmd = r.length ? r : ['echo'];
      continue;
    }
    if (name === 'watch') {
      wrappers.push('watch');
      const exec = rest.includes('-x') || rest.includes('--exec');
      const r = skipOpts(rest, new Set(['-n', '--interval', '-q']));
      if (exec) { cmd = r; continue; }
      script = r.join(' ');
      cmd = [];
      break;
    }
    if (name === 'flock') {
      wrappers.push('flock');
      const r = skipOpts(rest, new Set(['-w', '-E', '--timeout', '--conflict-exit-code']));
      if (r[1] === '-c' || r[1] === '--command') { script = r[2] ?? ''; cmd = []; break; }
      cmd = r.slice(1);
      continue;
    }
    if (['uv', 'poetry', 'pipenv', 'hatch', 'pdm', 'rye', 'bundle'].includes(name) && (rest[0] === 'run' || rest[0] === 'exec')) {
      wrappers.push(name);
      cmd = skipOpts(rest.slice(1), new Set(['--with', '--python', '-p', '--env-file', '--directory', '--project']));
      continue;
    }
    cmd = [name, ...rest];
    break;
  }
  return { cmd, program, wrappers, assigns, script, unreadable };
}

// ---- interpreters ----------------------------------------------------------------------------------------------------
const NODEISH = new Set(['node', 'nodejs', 'bun', 'tsx', 'ts-node', 'esno', 'vite-node', 'deno']);

/** Inline code a command runs: node -e, python -c, perl -e, ruby -e, php -r, lua -e, osascript -e, deno eval, awk. */
function inlineCode(cmd                   , stdin               )                                      {
  const [raw = '', ...args] = cmd;
  const name = raw.toLowerCase();
  const after = (flags        )                => {
    for (let k = 0; k < args.length; k++) {
      const a = args[k] ?? '';
      const eq = /^(--eval|--print)=(.*)$/s.exec(a);
      if (eq) return eq[2] ?? '';
      if (flags.test(a)) return args[k + 1] ?? '';
    }
    return null;
  };
  if (NODEISH.has(name)) {
    if (name === 'deno' && args[0] === 'eval') return { lang: 'node', code: args.slice(1).filter((a) => !a.startsWith('-')).join(' ') };
    const code = after(/^(-e|--eval|-p|--print|-pe|-ep)$/);
    if (code !== null) return { lang: 'node', code };
    if ((args.includes('-') || args.length === 0) && stdin !== null) return { lang: 'node', code: stdin };
    return null;
  }
  if (/^(python[0-9.]*|pypy[0-9]*|py)$/.test(name)) {
    const code = after(/^-[A-Za-z]*c$/);
    if (code !== null) return { lang: 'python', code };
    if ((args.includes('-') || args.filter((a) => !a.startsWith('-')).length === 0) && stdin !== null) return { lang: 'python', code: stdin };
    return null;
  }
  if (name === 'perl' || name === 'ruby' || name === 'lua' || name === 'luajit' || name === 'osascript') {
    const code = after(/^-[A-Za-z]*[eE]$/);
    const lang       = name === 'perl' ? 'perl' : name === 'ruby' ? 'ruby' : name === 'osascript' ? 'osascript' : 'lua';
    if (code !== null) return { lang, code };
    if (stdin !== null && args.filter((a) => !a.startsWith('-')).length === 0) return { lang, code: stdin };
    return null;
  }
  if (name === 'php') { const code = after(/^-r$/); return code === null ? null : { lang: 'php', code }; }
  if (/^[gmn]?awk$/.test(name)) {
    const r = skipOpts([...args], new Set(['-F', '-v', '-f', '--field-separator', '--assign']));
    if (args.includes('-f')) return null;
    return r[0] === undefined ? null : { lang: 'awk', code: r[0] };
  }
  return null;
}

/** Command strings inline code passes to a shell: system("..."), execSync('...'), subprocess.run([...]), `...` in perl. */
function execStrings(code        , lang      )           {
  const out           = [];
  const call = /\b(?:system|exec|execSync|execFileSync|execFile|spawn|spawnSync|popen|Popen|run|call|check_call|check_output|getoutput|getstatusoutput|shell_exec|passthru|execute|do shell script)\s*\(?\s*(\[[^\]]*\]|(["'`])((?:\\.|(?!\2)[^\\])*)\2)/g;
  for (const m of code.matchAll(call)) {
    if (m[1]?.startsWith('[')) {
      const items = [...m[1].matchAll(/(["'])((?:\\.|(?!\1)[^\\])*)\1/g)].map((x) => x[2] ?? '');
      if (items.length) out.push(items.map(quoteArg).join(' '));
    } else if (m[3] !== undefined) out.push(m[3].replace(/\\(["'\\])/g, '$1'));
  }
  if (lang === 'perl' || lang === 'ruby' || lang === 'php') for (const m of code.matchAll(/`([^`]+)`/g)) out.push(m[1] ?? '');
  return out;
}

/** Normalise one Bash command (the `command` field of a Bash tool call). */
export function normalize(command        , readScript                      = null)             {
  const ev = new Evaluator(readScript);
  ev.run(command, { vars: new Map(), aliases: new Map(), cwd: '.', caseDepth: 0, stdin: NO_STDIN }, 0);
  return { cmds: ev.cmds, inline: ev.inline, texts: ev.texts, opaque: ev.opaque, broken: ev.broken };
}
