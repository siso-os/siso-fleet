"""PreToolUse decisions for the context diet. Every rule fails open: on any doubt the answer is {} (pass through).

Rule A (Bash): a single, plain test/lint/build command is rewritten to `<quiet-pass> -- <command>`. quiet-pass keeps
  the full log on disk, prints the failing file:line lines plus the tail and keeps the exact exit code, so a failure
  is never compressed away (rtk#582, the "compression paradox"). Peeled first and kept verbatim: one `(...)` subshell
  around a leading `cd DIR &&`, allowlisted `KEY=VAL` env prefixes (TZ, NODE_ENV, CI, ...) and a trailing `2>&1`
  (quiet-pass merges stderr anyway). Any other shell syntax is left alone.
Rule B (Read): a whole-file Read of a big code file gets a non-blocking hint to slice it (offset+limit or
  codegraph_slice), with its line count and the first signatures. The Read itself always goes ahead.
Rule C (Bash): a READ-ONLY command (cat/sed -n/head/tail/nl/wc/ls/tree/find/rg/grep/jq/diff/cut and git
  show/log/diff/status/blame/ls-files/ls-tree/grep, alone or joined by |, &&, || or ;) is rewritten to
  `<siso-spill> run --label <prog> --sh '<command>'`. Output under the cap is unchanged; a bigger successful output
  becomes head + handle + tail; a failure prints in full. Every program must pass its own mutation guard (sed -i,
  find -delete/-exec, tail -f, git -c/--output, rg --pre, tree -o, ...); one unknown program means no rewrite.
Rule D (Grep / Bash): suggest codegraph for identifiers, factory for PR views, and siso-ui/siso-ui-fuzz for local
  HTTP/browser probing. Advice only.
Rule E (Bash): deny unregistered GitHub repository creation without a reasoned override.
Bypass for A–D: SISO_DIET_RAW=1 in the environment or anywhere in the command; SISO_DIET_SPILL=0 turns off Rule C only.

Privacy: nothing here writes, logs or persists a command, a path or file contents. The only output is the hook
response on stdout, which goes back to the agent that issued the call.
"""
import os
import re
import shlex

RAW = "SISO_DIET_RAW=1"
EVENT = "PreToolUse"

# Rule A ---------------------------------------------------------------------------------------------------------------
# Any of these anywhere in the raw string (even inside quotes) means "not simple": pipes, redirects, heredocs,
# subshells, command substitution, chains, background jobs, multi-line scripts, comments.
UNSAFE = re.compile(r"[|&;<>()`\n\r\\#]|\$\(|\$\{")
WRAPPERS = {"quiet-pass", "siso-run", "rtk", "time", "timeout", "env", "sudo", "nohup", "xargs", "watch", "exec"}
# Flags that make a run interactive or never-ending; quiet-pass gives the command no stdin and no live output.
INTERACTIVE = {"--watch", "-w", "--watchAll", "watch", "--pdb", "--trace", "--ui", "--inspect", "--inspect-brk",
               "--interactive", "-i", "--serve", "dev", "serve", "start"}
PY = re.compile(r"^python(?:3(?:\.\d+)?)?$")
NPM_SCRIPTS = {"test", "verify", "check", "lint", "build", "typecheck", "type-check", "ci"}
CARGO = {"test", "build", "check", "clippy"}
GO = {"test", "build", "vet"}
SOLO = {"pytest", "py.test", "tsc", "tsgo", "oxlint", "eslint", "vitest", "jest", "mypy", "ruff", "pyright", "playwright"}


def _npm_script(name):
    base = name.split(":", 1)[0]
    return base in NPM_SCRIPTS


def _strip_pkg_flags(rest):
    i = 0
    while i < len(rest):
        a = rest[i]
        if a in ("--filter", "-F", "-C", "--dir", "--prefix") and i + 1 < len(rest):
            i += 2
        elif a.startswith(("--filter=", "--dir=", "--prefix=")) or a in ("-r", "--recursive", "--silent", "-s"):
            i += 1
        else:
            break
    return rest[i:]


def is_verbose_check(argv):
    """True when argv is one of the known verbose test/lint/build invocations."""
    if not argv:
        return False
    head, rest = argv[0], argv[1:]
    if "/" in head or head in WRAPPERS or "=" in head:
        return False
    if any(a in INTERACTIVE for a in rest):
        return False
    if head in SOLO:
        if head == "vitest" and rest[:1] != ["run"]:
            return False  # bare vitest is watch mode
        if head == "playwright" and rest[:1] != ["test"]:
            return False
        return True
    if PY.match(head):
        return len(rest) >= 2 and rest[0] == "-m" and rest[1] in {"pytest", "unittest", "mypy"}
    if head in {"node", "tsx"}:
        return "--test" in rest
    if head == "uv":
        return len(rest) >= 2 and rest[0] == "run" and is_verbose_check(rest[1:])
    if head in {"npm", "pnpm", "yarn", "bun"}:
        sub = _strip_pkg_flags(rest)
        if not sub:
            return False
        if sub[0] == "test":
            return True
        if sub[0] == "run" and len(sub) >= 2:
            return _npm_script(sub[1])
        if sub[0] == "exec" and len(sub) >= 2:
            return is_verbose_check(sub[1:])
        if head in {"pnpm", "yarn", "bun"} and (_npm_script(sub[0]) or is_verbose_check(sub)):
            return True
        return False
    if head == "npx":
        return bool(rest) and rest[0] in {"tsc", "tsgo", "oxlint", "eslint", "jest", "vitest", "tsx", "playwright", "biome", "turbo"} and (
            rest[0] in {"biome", "turbo"} or is_verbose_check(rest)
        )
    if head == "turbo":
        return len(rest) >= 2 and rest[0] == "run" and _npm_script(rest[1])
    if head == "biome":
        return bool(rest) and rest[0] in {"check", "lint", "ci"}
    if head == "cargo":
        return bool(rest) and rest[0] in CARGO
    if head == "go":
        return bool(rest) and rest[0] in GO
    return False


def find_tool(name, env, here):
    """Absolute path of a sibling tool: PATH first, then the sibling bin/ of this checkout. None if neither runs."""
    for d in env.get("PATH", "").split(os.pathsep):
        p = os.path.join(d, name) if d else ""
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    p = os.path.join(here, name)
    if os.path.isfile(p) and os.access(p, os.X_OK):
        return p
    return None


def find_quiet_pass(env, here):
    return find_tool("quiet-pass", env, here)


# Only inert env names with plain values may prefix a check: never PATH, LD_*, NODE_OPTIONS, PYTHONPATH, ...
SAFE_ENV = re.compile(r"(?:TZ|LANG|LC_ALL|CI|NODE_ENV|FORCE_COLOR|NO_COLOR|PYTHONDONTWRITEBYTECODE|PYTHONUNBUFFERED"
                      r"|PYTHONHASHSEED|RUST_BACKTRACE|GOFLAGS|CARGO_TERM_COLOR)=[A-Za-z0-9_./:+,-]*[ \t]+")


def check_split(s):
    """(open, prefix, core, close) for Rule A: `(`/`)` only around a leading cd, the cd and env prefixes kept
    verbatim, a trailing ` 2>&1` dropped from core. core is what must pass UNSAFE and is_verbose_check."""
    opn = close = ""
    if s.startswith("(") and s.endswith(")") and CD_PREFIX.match(s[1:]):
        opn, close, s = "(", ")", s[1:-1].strip()
    m = CD_PREFIX.match(s)
    i = m.end() if m else 0
    while (e := SAFE_ENV.match(s, i)):
        i = e.end()
    core = re.sub(r"[ \t]+2>&1$", "", s[i:])
    return opn, s[:i], core, close


LOCAL_DEV_URL = re.compile(r"https?://(?:127\.\d{1,3}\.\d{1,3}\.\d{1,3}|localhost|\[::1\]|dev[.-][A-Za-z0-9.-]+)(?:[:/]|$)", re.I)
OPENAPI_URL_PATH = re.compile(r"/(?:openapi\.(?:json|ya?ml)|swagger(?:\.json|/|$)|api-docs(?:/|$))", re.I)
CURL_MUTATE_FLAGS = {"-X", "--request", "-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form",
                     "-T", "--upload-file", "-o", "--output", "-O", "--remote-name"}
INLINE_BROWSER_RUNNERS = {"node", "tsx", "bun", "python", "python3"}


def _sleep_seconds(argv, raw_cmd):
    if argv and os.path.basename(argv[0]) == "sleep" and len(argv) >= 2:
        m = re.fullmatch(r"(\d+(?:\.\d+)?)([smhd]?)", argv[1])
        if m:
            mult = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]
            return float(m.group(1)) * mult
    if re.search(r"\b(?:while|for|until)\b[\s\S]*\bsleep\s+\d", raw_cmd):
        return 15.0
    return 0.0


def _is_recursive_grep(argv):
    if not argv or os.path.basename(argv[0]) not in ("grep", "egrep", "fgrep"):
        return False
    for a in argv[1:]:
        if a == "--":
            break
        if a in ("-r", "-R", "--recursive", "--dereference-recursive"):
            return True
        if a.startswith("-") and not a.startswith("--") and ("r" in a[1:] or "R" in a[1:]):
            return True
    return False


def advise_bash(argv, raw_cmd):
    """Rule D advisory hints for Bash (zero boot tokens, never blocks or rewrites)."""
    if not argv:
        return {}
    if _sleep_seconds(argv, raw_cmd) >= 15.0:
        return hint(
            "siso-diet: shell sleep polling burns wall time and risks 5m prompt-cache TTL expiry (siso how 67) — "
            "prefer reactive wakeup (t3_background_wait / schedule) or event-driven wait commands."
        )
    if _is_recursive_grep(argv):
        return hint(
            "siso-diet: recursive grep scans ignored/large trees slowly — prefer `rg` (respects .gitignore, ~10x faster) "
            "or `siso-codegraph find <symbol>`."
        )
    head, rest = os.path.basename(argv[0]), argv[1:]
    if head in ("curl", "wget"):
        local_urls = [tok for tok in rest if LOCAL_DEV_URL.search(tok)]
        if local_urls and not any(
            a in CURL_MUTATE_FLAGS or a.startswith(("-X", "-d", "-o", "--data=", "--output=")) for a in rest
        ):
            if any(OPENAPI_URL_PATH.search(tok) for tok in local_urls):
                return hint(
                    "siso-diet: probing a local/DEV OpenAPI spec — prefer "
                    "`siso-api-fuzz fuzz-single <spec> <origin> --stateful` (or `siso-ui api-get`) "
                    "for $0 contract & 5xx fuzzing over raw curl."
                )
            return hint(
                "siso-diet: probing a local/DEV surface — prefer `siso-ui api-get <path> --url <origin>` or "
                "`siso-ui smoke --url <url>` (compact output, LIVE-fenced) over raw curl."
            )
    if head in INLINE_BROWSER_RUNNERS and any(a in ("-e", "--eval", "-c") for a in rest):
        if re.search(r"\b(?:playwright|puppeteer)\b", raw_cmd, re.I):
            return hint(
                "siso-diet: ad-hoc browser script — prefer `siso-ui snapshot --driver agent-browser --url <url>` "
                "(compact @e refs), `siso-ui smoke --url <url>` ($0 DOM/overflow/a11y check), or "
                "`siso-ui-fuzz bombadil <url>`."
            )
    return {}


def rewrite_bash(tool_input, env, here):
    cmd = tool_input.get("command")
    if not isinstance(cmd, str):
        return {}
    stripped = cmd.strip()
    if not stripped or RAW in stripped:
        return {}
    opn, prefix, core, close = check_split(stripped)
    if UNSAFE.search(core):
        spilled = spill_bash(tool_input, stripped, env, here)
        if spilled:
            return spilled
        try:
            first_seg = re.split(r"\|\||&&|[|;\n]", core, maxsplit=1)[0].strip()
            return advise_bash(shlex.split(first_seg), stripped)
        except ValueError:
            return {}
    try:
        argv = shlex.split(core)
    except ValueError:
        return {}
    if argv[:3] == ["gh", "pr", "view"] and (not prefix or prefix.rstrip().endswith("&&")):
        return hint("siso-diet: prefer `factory pr <owner/repo#N>` over `gh pr view` for compact PR status + CI summary.")
    if not is_verbose_check(argv):
        spilled = spill_bash(tool_input, stripped, env, here)
        adv = advise_bash(argv, stripped)
        if spilled and adv:
            spilled["hookSpecificOutput"]["additionalContext"] = adv["hookSpecificOutput"]["additionalContext"]
            return spilled
        return spilled if spilled else adv
    qp = find_quiet_pass(env, here)
    if not qp:
        return {}
    new_input = dict(tool_input)
    new_input["command"] = f"{opn}{prefix}{shlex.quote(qp)} -- {core}{close}"
    return {"hookSpecificOutput": {
        "hookEventName": EVENT,
        "permissionDecision": "allow",
        "permissionDecisionReason": "siso-diet: verbose check routed through quiet-pass (SISO_DIET_RAW=1 for raw)",
        "updatedInput": new_input,
    }}


# Rule C ---------------------------------------------------------------------------------------------------------------
# Refused anywhere in the raw string, even inside quotes (the shell expands them inside double quotes): command
# substitution, parameter expansion with braces, backticks and carriage returns. Unquoted newlines are separators
# (see _spill_lines); a backslash-newline continuation is refused. Redirects, subshells, `&`, `|&`
# and every other operator are refused at the token level, outside quotes, so `rg 'a|b(c)'` still qualifies.
SPILL_UNSAFE = re.compile(r"[`\r]|\$\(|\$\{")
SPILL_SEPS = {"|", "||", "&&", ";"}
# Discarding or merging stderr changes no state: `2>/dev/null` and `2>&1` are the only redirects allowed.
SPILL_REDIRS = {(">", "/dev/null"), (">&", "1")}
SPILL_SIMPLE = {"cat", "head", "nl", "wc", "ls", "rg", "grep", "egrep", "fgrep", "jq", "diff", "cut", "echo", "pwd",
                "stat", "true"}
SPILL_FILLER = {"echo", "pwd", "true", "date", "command"}  # never used as the label when a real read is present
# A leading `cd DIR &&` stays OUTSIDE the wrapper, so Claude's persistent shell still changes directory.
CD_PREFIX = re.compile(r"^\s*cd\s+(?:[A-Za-z0-9_./~@%+:,-]+|\$[A-Za-z_][A-Za-z0-9_]*(?:/[A-Za-z0-9_./@%+:,-]*)?"
                       r"|'[^'\n]*'|\"[^\"\n$`\\]*\")[ \t]*(?:&&|;|\n)\s*(?=\S)")
DATE_SET = re.compile(r"^(?:-s|--set|-f|--file)")
GIT_READ = {"show", "log", "diff", "status", "blame", "ls-files", "ls-tree", "grep"}
FIND_BAD = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0", "-fprintf", "-fls"}
_SED_ADDR = r"(?:\d+|\$|/[^/\n]*/)"
SED_SCRIPT = re.compile(r"^\s*(?:" + _SED_ADDR + r"(?:\s*,\s*(?:" + _SED_ADDR + r"|\+\d+))?\s*p|\d+\s*q)\s*$")


def _sed_read_only(rest):
    scripts, files, i = [], [], 0
    while i < len(rest):
        a = rest[i]
        if a == "-e":
            if i + 1 >= len(rest):
                return False
            scripts.append(rest[i + 1])
            i += 2
            continue
        if a in ("--quiet", "--silent", "--posix", "--regexp-extended"):
            pass
        elif a.startswith("-") and len(a) > 1:
            if not set(a[1:]) <= set("nErsu"):  # -i/-I (in place), -f (script file), -e glued, ...: refuse
                return False
        elif not scripts and not files:
            scripts.append(a)
        else:
            files.append(a)
        i += 1
    return bool(scripts) and all(SED_SCRIPT.match(part) for s in scripts for part in s.split(";"))


def _git_read_only(rest):
    i = 0
    while i < len(rest) and rest[i].startswith("-"):
        if rest[i] == "-C" and i + 1 < len(rest):
            i += 2
        elif rest[i] == "--no-pager":
            i += 1
        else:
            return None  # -c key=val, --git-dir, --exec-path, ...: refuse
    if i >= len(rest) or rest[i] not in GIT_READ:
        return None
    sub, args = rest[i], rest[i + 1:]
    for a in args:
        if a.startswith("--output") or a.startswith("--open-files-in-pager") or (sub == "grep" and a.startswith("-O")):
            return None
    return "git-" + sub


def _spill_lines(s):
    """Unquoted newlines become `;` and unquoted `#` comments are dropped, exactly as the shell reads them.
    Returns None when the text is not plain: an unterminated quote or a backslash-newline continuation."""
    out, q, i, word_start = [], None, 0, True
    while i < len(s):
        ch = s[i]
        if q == "'":
            out.append(ch)
            q = None if ch == "'" else q
            i += 1
            continue
        if q == '"':
            if ch == "\\" and i + 1 < len(s):
                out.append(s[i:i + 2])
                i += 2
                continue
            out.append(ch)
            q = None if ch == '"' else q
            i += 1
            continue
        if ch == "\\":
            if i + 1 >= len(s) or s[i + 1] == "\n":
                return None
            out.append(s[i:i + 2])
            i += 2
            word_start = False
            continue
        if ch in "'\"":
            q = ch
        elif ch == "\n":
            out.append(" ; ")
            i += 1
            word_start = True
            continue
        elif ch == "#" and word_start:
            while i < len(s) and s[i] != "\n":
                i += 1
            continue
        word_start = ch in " \t;|&"
        out.append(ch)
        i += 1
    return None if q else "".join(out)


def spill_label(argv):
    """The label (program enum) when argv is one read-only program invocation, else None."""
    if not argv:
        return None
    head, rest = argv[0], argv[1:]
    if "/" in head or "=" in head:
        return None
    if head in SPILL_SIMPLE:
        if head == "rg" and any(a.startswith("--pre") for a in rest):
            return None  # --pre runs a program per file
        return head
    if head == "tail":
        for a in rest:
            if a.startswith("--follow") or a == "--retry" or (a.startswith("-") and not a.startswith("--")
                                                                and set(a[1:]) & {"f", "F"}):
                return None  # never-ending
        return head
    if head == "tree":
        return None if any(a == "-o" or a.startswith("-o") for a in rest) else head
    if head == "find":
        return None if any(a in FIND_BAD for a in rest) else head
    if head == "sed":
        return head if _sed_read_only(rest) else None
    if head == "git":
        return _git_read_only(rest)
    if head == "date":
        # Only +FORMAT and flags: a bare operand (or -s/--set) would SET the clock.
        return head if all(a.startswith(("+", "-")) and not DATE_SET.match(a) for a in rest) else None
    if head == "command":
        return head if rest[:1] in (["-v"], ["-V"]) else None
    return None


def spill_split(cmd):
    """(prefix, body): a leading `cd DIR && ` kept verbatim as prefix, and the rest. ("", cmd) when there is none."""
    s = cmd.strip()
    m = CD_PREFIX.match(s)
    return (s[:m.end()], s[m.end():]) if m else ("", s)


def spill_target(cmd):
    """Label of a plain read-only command line (one program, or several joined by | && || ;, optionally after one
    leading `cd DIR &&`), else None."""
    if not isinstance(cmd, str):
        return None
    _prefix, s = spill_split(cmd)
    if not s or RAW in cmd or SPILL_UNSAFE.search(cmd):
        return None
    s = _spill_lines(s)
    if s is None:
        return None
    try:
        lex = shlex.shlex(s, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        lex.commenters = ""
        toks = list(lex)
    except ValueError:
        return None
    segs, cur, i = [], [], 0
    while i < len(toks):
        t = toks[i]
        if t in SPILL_SEPS:
            segs.append(cur)
            cur = []
        elif t and set(t) <= set("();<>|&"):
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if cur and cur[-1] == "2" and (t, nxt) in SPILL_REDIRS:
                cur.pop()
                i += 2
                continue
            return None  # any other operator token
        else:
            cur.append(t)
        i += 1
    segs.append(cur)
    segs = [seg for seg in segs if seg]  # blank lines and a trailing `;`
    labels = [spill_label(seg) for seg in segs]
    if not labels or not all(labels):
        return None
    real = [lab for lab in labels if lab not in SPILL_FILLER]
    return real[0] if real else labels[0]


def spill_bash(tool_input, stripped, env, here):
    if env.get("SISO_DIET_SPILL") == "0" or tool_input.get("run_in_background"):
        return {}
    label = spill_target(stripped)
    if not label:
        return {}
    sp = find_tool("siso-spill", env, here)
    if not sp:
        return {}
    prefix, body = spill_split(stripped)
    new_input = dict(tool_input)
    new_input["command"] = f"{prefix}{shlex.quote(sp)} run --label {label} --sh {shlex.quote(body)}"
    return {"hookSpecificOutput": {
        "hookEventName": EVENT,
        "permissionDecision": "allow",
        "permissionDecisionReason": "siso-diet: read-only output capped by siso-spill; the handle line fetches the "
                                    "rest (SISO_DIET_RAW=1 for raw)",
        "updatedInput": new_input,
    }}


# Rule B ---------------------------------------------------------------------------------------------------------------
CODE_EXT = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts", ".go", ".rs", ".java", ".kt",
            ".swift", ".rb", ".php", ".c", ".h", ".cc", ".cpp", ".hpp", ".cs", ".scala", ".lua", ".sh", ".vue",
            ".svelte", ".sql", ".dart", ".m", ".mm", ".ex", ".exs", ".zig"}
SECRET = re.compile(r"(?:^|/)(?:\.env[^/]*|\.credentials|\.ssh|\.gnupg|\.aws|secrets?|credentials?|id_[a-z0-9]+)"
                    r"(?:/|$)|\.(?:pem|key|p12|pfx|keystore)$|secret|credential|token|passw", re.I)
# Big prose/diff/log dumps (the bulk of the >10 KB whole-file Reads: .diff/.patch/.txt) are read whole just as often as
# code. Only the hint differs: no signatures (not code), and a looser size gate since line counts mean little there.
TEXT_EXT = {".diff", ".patch", ".txt", ".log", ".out", ".csv", ".tsv", ".jsonl", ".ndjson"}
TEXT_MIN_BYTES = 20 * 1024
MAX_LINES, MAX_BYTES = 300, 16 * 1024
SIG_BYTES = 200 * 1024
COUNT_BYTES = 8 * 1024 * 1024
SIG = re.compile(rb"^[ \t]*(?:export[ \t]+(?:default[ \t]+)?)?(?:public[ \t]+|private[ \t]+|static[ \t]+|pub(?:\([^)]*\))?"
                 rb"[ \t]+|abstract[ \t]+)*(?:async[ \t]+)?(?:def|class|function\*?|func|fn|interface|struct|enum|"
                 rb"trait|impl|type)[ \t]+[A-Za-z_$][\w$]*", re.M)


def is_secret_path(path):
    return bool(SECRET.search(path))


def signatures(data, limit=8):
    out = []
    for m in SIG.finditer(data):
        line = data.count(b"\n", 0, m.start()) + 1
        out.append(f"L{line}: {m.group(0).decode('utf-8', 'replace').strip()[:100]}")
        if len(out) >= limit:
            break
    return out


def advise_read(tool_input):
    path = tool_input.get("file_path")
    if not isinstance(path, str) or not path:
        return {}
    if tool_input.get("offset") is not None or tool_input.get("limit") is not None:
        return {}
    if is_secret_path(path):
        return {}
    ext = os.path.splitext(path)[1].lower()
    if ext not in CODE_EXT and ext not in TEXT_EXT:
        return {}
    try:
        st = os.stat(path)
    except OSError:
        return {}
    if not os.path.isfile(path) or st.st_size == 0:
        return {}
    size = st.st_size
    if ext in TEXT_EXT:
        return advise_text_read(path, ext, size)
    lines, sigs = None, []
    if size <= COUNT_BYTES:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError:
            return {}
        lines = data.count(b"\n") + (0 if data.endswith(b"\n") else 1)
        if lines <= MAX_LINES and size <= MAX_BYTES:
            return {}
        if size <= SIG_BYTES:
            sigs = signatures(data)
    name = os.path.basename(path)
    est_tok = size // 4
    head = f"{lines} lines" if lines is not None else "over 8 MB"
    msg = [f"siso-diet: {name} is {head}, {size // 1024} KB (~{est_tok:,} tokens) and you are reading all of it. "
           "Unless you need the whole file, read a slice: Read with offset+limit, or codegraph_slice / "
           "codegraph_find for one symbol. A whole read stays in context and is re-sent every turn."]
    if sigs:
        msg.append("First signatures: " + "; ".join(sigs))
    return hint("\n".join(msg))


def advise_text_read(path, ext, size):
    if size < TEXT_MIN_BYTES:
        return {}
    name = os.path.basename(path)
    find = ("`diffstat` / `git apply --stat` for the file list, or `rg -n '^diff --git'`"
            if ext in (".diff", ".patch") else "`rg -n PATTERN`")
    msg = (f"siso-diet: {name} is {size // 1024} KB (~{size // 4:,} tokens) and you are reading all of it. "
           f"Unless you need every line, locate the part first ({find} on it), then Read with offset+limit. "
           "A whole read stays in context and is re-sent every turn.")
    return hint(msg)


def hint(message):
    return {"hookSpecificOutput": {"hookEventName": EVENT, "additionalContext": message}}


IDENTIFIER = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]{3,60}")
COMMON_WORDS = frozenset("todo fixme note error warning true false null none test main name type path file line "
                         "data json text http https".split())


def advise_grep(tool_input):
    pattern = tool_input.get("pattern")
    if not isinstance(pattern, str) or not IDENTIFIER.fullmatch(pattern) or pattern.lower() in COMMON_WORDS:
        return {}
    path = tool_input.get("path", "")
    if not isinstance(path, str) or is_secret_path(path):
        return {}
    return hint(f"siso-diet: symbol lookup for '{pattern}' — prefer siso-codegraph find {pattern} "
                "(or codegraph_find / codegraph_slice) to get exact definitions/callers with far fewer tokens.")


# Repository creation is a governance decision, independent of context-diet opt-outs.
REPO_HOMES = os.path.join(os.path.dirname(os.path.realpath(__file__)), "../../steps/repo-map/repo-homes.tsv")
CREATE_REASON = ("Register owner/repo in steps/repo-map/repo-homes.tsv first, or set SISO_ALLOW_REPO_CREATE=1 "
                 "and SISO_REPO_CREATE_REASON='R2 public export'. R1 tenant/access, R2 visibility, "
                 "R3 data, R4 patched fork/custody, R5 live source until cutover.")


def registered(target):
    import csv
    if not target or "/" not in target:
        return False
    try:
        with open(REPO_HOMES, encoding="utf-8") as rows:
            return any(f"{r['org']}/{r['repo']}".casefold() == target.casefold()
                       for r in csv.DictReader(rows, delimiter="\t"))
    except (OSError, KeyError, csv.Error):
        return False


def create_target(args):
    """Consume options before the positional name without treating a description as a registration."""
    tokens = iter(args)
    for arg in tokens:
        if arg in ("-d", "--description", "-g", "--gitignore", "-h", "--homepage", "-l", "--license",
                   "-r", "--remote", "-s", "--source", "-t", "--team", "-p", "--template"):
            next(tokens, None)
        elif not arg.startswith("-"):
            return arg
    return ""


def api_creation(args):
    """Return None for other requests, or the qualified target (empty if unresolved)."""
    method = endpoint = name = None
    body_file = False
    implicit_post = False
    tokens = iter(args)
    for arg in tokens:
        if arg in ("-X", "--method"):
            method = next(tokens, "")
        elif arg.startswith(("-X", "--method=")):
            method = arg.removeprefix("-X").removeprefix("--method=").lstrip("=")
        elif arg in ("-f", "-F", "--field", "--raw-field", "--input") or arg.startswith(
                ("-f", "-F", "--field=", "--raw-field=", "--input=")):
            implicit_post = True
            body_file |= arg == "--input" or arg.startswith("--input=")
            field = (next(tokens, "") if arg in ("-f", "-F", "--field", "--raw-field", "--input")
                     else re.sub(r"^(?:-[fF]|--[\w-]+=)=?", "", arg))
            if field.startswith("name="):
                name = field[5:]
        elif arg in ("-H", "--header", "--hostname", "--jq", "-q", "-t", "--template", "--cache"):
            next(tokens, None)
        elif not arg.startswith("-") and endpoint is None:
            endpoint = arg
    if (method or ("POST" if implicit_post else "GET")).upper() != "POST":
        return None
    match = re.fullmatch(r"/?(?:user|orgs/([^/]+))/repos/?", (endpoint or "").split("?")[0])
    if match:
        # /user/repos depends on the authenticated account. Never infer it from a basename.
        return f"{match[1]}/{name}" if match[1] and name and not body_file else ""
    return None


def repo_guard(command, env):
    if not isinstance(command, str) or "gh" not in command:
        return {}
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|()\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    words = []
    for token in [*lexer, ";"]:
        if not re.fullmatch(r"[;&|()\n]+", token):
            words.append(token)
            continue
        args, words = words, []
        local = {}
        while args and (args[0] in ("env", "command", "exec", "sudo") or re.match(r"^\w+=", args[0])):
            key, _, value = args.pop(0).partition("=")
            local[key] = value
        if not args or os.path.basename(args[0]) != "gh":
            continue
        if args[1:3] == ["repo", "create"]:
            target = create_target(args[3:])
        elif args[1:2] == ["api"]:
            target = api_creation(args[2:])
            if target is None:
                continue
        else:
            continue
        reason = local.get("SISO_REPO_CREATE_REASON", env.get("SISO_REPO_CREATE_REASON", ""))
        allow = local.get("SISO_ALLOW_REPO_CREATE", env.get("SISO_ALLOW_REPO_CREATE"))
        if allow == "1" and re.fullmatch(r"R[1-5](?:[ :_-]+\S.*)?", reason):
            continue
        if not registered(target):
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                           "permissionDecisionReason": CREATE_REASON}}
    return {}


# Router ---------------------------------------------------------------------------------------------------------------
def decide(payload, env=None, here=None):
    """Hook response for one PreToolUse payload. {} = pass through untouched. Never raises."""
    env = os.environ if env is None else env
    here = here or os.path.dirname(os.path.abspath(__file__))
    try:
        if not isinstance(payload, dict):
            return {}
        tool, ti = payload.get("tool_name"), payload.get("tool_input")
        if not isinstance(ti, dict):
            return {}
        if tool == "Bash":
            decision = repo_guard(ti.get("command"), env)
            if decision:
                return decision
        if env.get("SISO_DIET_RAW") == "1":
            return {}
        if tool == "Bash":
            return rewrite_bash(ti, env, here)
        if tool == "Grep":
            return advise_grep(ti)
        if tool == "Read":
            return advise_read(ti)
    except Exception:  # fail open: a broken hook must never block or alter a call
        return {}
    return {}
