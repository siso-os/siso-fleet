// The walls no seat may cross: work that cannot be got back, another house's logins, secrets in git. merge-guard.mjs asks
// commandWall about every command, as it already runs on every seat.
// A command is read as the shell reads it (./shell-normalize.mjs), so a quote inside a word, brackets, sh -c, eval, ssh or
// code that hands a string to a shell hides nothing, and the same words inside a message, an echo or a search stop nothing.
import { execFileSync } from 'node:child_process';
import { existsSync, lstatSync, readdirSync, readFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join, posix, resolve } from 'node:path';
import { normalize } from './shell-normalize.mjs';

const GIT_VALUED = new Set(['-C', '-c', '--git-dir', '--work-tree', '--namespace', '--config-env', '--attr-source']);
const COMMIT_VALUED = /^(?:-m|--message|-F|--file|-C|--reuse-message|-c|--reedit-message|--author|--date|--fixup|--squash|-t|--template|--trailer|--cleanup|--pathspec-from-file)$/;

/** A git command's own word, what follows it and the folder its -C names, or null when it is another program. */
function gitCall(c) {
  if (c.name.toLowerCase() !== 'git') return null;
  let at = 1, folder;
  for (; at < c.cmd.length && c.cmd[at].startsWith('-'); at += GIT_VALUED.has(c.cmd[at]) ? 2 : 1) if (c.cmd[at] === '-C') folder = c.cmd[at + 1];
  return { verb: c.cmd[at] ?? '', args: c.cmd.slice(at + 1), folder };
}
/** Git and GNU tools take any clear beginning of a long option: --har is --hard. `least` is the shortest that is still clear. */
const long = (arg, name, least = name) => arg.startsWith(least) && name.startsWith(arg.split('=')[0]);
/** A letter in a cluster such as -fu. What follows a letter that takes a value is that value. */
const short = (arg, letters, valued = '') => {
  if (!/^-[A-Za-z0-9]/.test(arg)) return false;
  for (const ch of arg.slice(1)) {
    if (letters.includes(ch)) return true;
    if (valued.includes(ch)) return false;
  }
  return false;
};
const beforeDashes = (args) => { const at = args.indexOf('--'); return at < 0 ? args : args.slice(0, at); };

const home = (path, to = homedir()) => path.replace(/^(?:~|\$HOME|\$\{HOME\})(?=\/|$)/, to);
const unknown = (path) => /[$*?`[]/.test(path);
/** Where a command runs, or null when that cannot be told. */
const folderOf = (c, cwd) => { const at = resolve(cwd, home(c.cwd)); return unknown(c.cwd.replace(/^\$\{?HOME\}?(?=\/|$)/, '~')) ? null : at; };

const isRecursiveRm = (c) => c.name === 'rm' && beforeDashes(c.cmd.slice(1)).some((a) => short(a, 'rR') || long(a, '--recursive', '--r'));
/** The home folder, a folder above it, or everything in one of those. Any /Users or /home counts: the command may run over ssh. */
const placeOf = (target, c, cwd) => {
  let path = home(target);
  if (!path.startsWith('/')) {
    const at = folderOf(c, cwd);
    if (at === null) return null;
    path = posix.join(at, path);
  }
  return posix.normalize(path).replace(/\/(?:\.?\*)$/, '').replace(/\/+$/, '') || '/';
};
function isHomeOrAbove(target, c, cwd) {
  const path = placeOf(target, c, cwd);
  if (path === null) return false;
  return path === '/' || homedir() === path || homedir().startsWith(`${path}/`) || /^\/(?:Users|home)(?:\/[^/]+)?$/.test(path) || path === '/root';
}

/** A folder of the system itself, by its exact name: what is inside one can be somebody's own. */
const isSystem = (path) => /^\/(?:bin|boot|dev|etc|lib|lib64|opt|root|sbin|srv|sys|usr|var|System|Library|Applications|private|nix|usr\/(?:bin|lib|local|share)|var\/lib|nix\/store)$/.test(path ?? '');
/** A whole folder in a home that holds somebody's own things: documents, projects, logins. One folder deeper is ordinary work. */
const KEPT = /^(?:Documents|Desktop|Downloads|Pictures|Photos|Music|Movies|Videos|Library|Projects|Developer|\w+_Workspace|\.ssh|\.gnupg|\.config|\.local|\.local\/share|\.claude|\.codex|\.t3|\.siso)$/;
function isKept(target, c, cwd) {
  const path = placeOf(target, c, cwd);
  if (path === null) return false;
  const inHome = path.startsWith(`${homedir()}/`) ? path.slice(homedir().length + 1) : /^\/(?:Users|home)\/[^/]+\/(.+)$/.exec(path)?.[1] ?? '';
  return KEPT.test(inHome) || isSystem(path) || isHomeOrAbove(target, c, cwd);
}
const DISK = /^\/dev\/(?:sd|hd|vd|xvd|nvme|mmcblk|r?disk|dm-|mapper\/|md)\w*/;
/** `find` that deletes all it meets. With a name, an age or a size to look for, it is a clean-up like any other. */
function findsAndDeletes(c, cwd) {
  if (c.name !== 'find') return false;
  const args = c.cmd.slice(1), first = args.findIndex((a) => /^[-(!]/.test(a)), roots = args.slice(0, first < 0 ? args.length : first).filter((a) => !/^-[HLP]$/.test(a));
  if (args.some((a) => /^-(?:i?name|i?path|i?wholename|i?regex|empty|[acm](?:time|min)|newer\w*|size|user|group|inum|perm|maxdepth)$/.test(a))) return false;
  const deletes = args.includes('-delete') || args.some((a, i) => /^-(?:exec|execdir|ok|okdir)$/.test(a) && /(?:^|\/)(?:rm|unlink|shred)$/.test(args[i + 1] ?? ''));
  return deletes && (roots.length ? roots : ['.']).some((a) => isKept(a, c, cwd));
}
/** Writing over a disk itself, not a file on it. */
function wipesDisk(c) {
  const args = c.cmd.slice(1);
  if (c.redirs.some((r) => />/.test(r.op) && DISK.test(String(r.target ?? '')))) return true;
  if (c.name === 'dd') return args.some((a) => a.startsWith('of=') && DISK.test(a.slice(3)));
  if (c.name === 'diskutil') return args.some((a) => /^(?:erase|zero|secureErase|partition|reformat)/i.test(a));
  return /^(?:mkfs(?:\.\w+)?|mke2fs|wipefs|blkdiscard|shred|tee|cp)$/.test(c.name) && !(c.name === 'wipefs' && !args.some((a) => short(a, 'a', 'ot') || long(a, '--all'))) && (c.name === 'cp' ? args.slice(-1) : args).some((a) => DISK.test(a));
}
const PRIVATE_KEY = /(?:^|\/)\.ssh\/(?:id_[\w-]+|\*)$/;

/** A repo nobody else works in: one in a temporary or scratch folder, or one this very command makes. */
const TEMPORARY = /^\$\(mktemp\b|^\$\{?TMPDIR\b|^(?:\/private)?\/(?:tmp|var\/folders)\/|\/scratchpad\//;
function isThrowaway(where, c, cwd) {
  const path = home(where.replace(/^\?\//, '')); // ?/x: after a cd the reader could not follow, x is as it was written
  const at = /^[/$]/.test(path) ? path : c.remote ? '' : resolve(cwd, path);
  return TEMPORARY.test(`${at}/`) || (process.env.TMPDIR ? `${at}/`.startsWith(`${process.env.TMPDIR.replace(/\/+$/, '')}/`) : false);
}
/** Where a git command's files are: --work-tree if it has one. */
const filesOf = (c) => {
  const at = c.cmd.findIndex((a) => /^--work-tree(?:=|$)/.test(a));
  return at < 0 ? c.cwd : c.cmd[at].split('=')[1] ?? c.cmd[at + 1] ?? c.cwd;
};
/** The commands of one line that run in a repo it made itself with `git init`. In a repo that is there already, init makes nothing. */
function inNewRepo(cmds, isThere) {
  const made = new Set(), inside = new Set();
  for (const c of cmds) {
    const git = gitCall(c);
    if (/^(?:cd|pushd|popd)$/.test(c.name)) for (const path of made) if (path.startsWith('?')) made.delete(path);
    if (git?.verb === 'init') {
      const to = git.args.find((a, i) => !a.startsWith('-') && !/^(?:-b|--initial-branch|--template|--separate-git-dir|--object-format)$/.test(git.args[i - 1] ?? ''));
      const at = to === undefined ? c.cwd : /^[/~]/.test(to) || c.cwd === '.' ? posix.normalize(to) : posix.join(c.cwd, to);
      if (!isThere({ ...c, cwd: at })) made.add(at);
    } else if (made.has(c.cwd)) inside.add(c);
  }
  return inside;
}

const isWholeTree = (path) => /^(?:\.\/?|:\/|:\(top\)|:|\*)$/.test(path);
/** Throws away every uncommitted change in the folder, however it is spelled. Naming files is an edit like any other. */
function dropsWholeTree({ verb, args }) {
  if (verb === 'checkout') return args.some(isWholeTree);
  if (verb === 'clean') return args.some((a) => short(a, 'f', 'e') || long(a, '--force', '--f')) && !args.some((a) => short(a, 'n', 'e') || long(a, '--dry-run', '--d')) && args.every((a, i) => a.startsWith('-') || isWholeTree(a) || args[i - 1] === '-e');
  const staged = args.some((a) => short(a, 'S', 's') || long(a, '--staged', '--st')), files = args.some((a) => short(a, 'W', 's') || long(a, '--worktree', '--w'));
  return verb === 'restore' && (files || !staged) && args.some(isWholeTree);
}
/** What a git command puts in the next commit: `paths`, `tracked` when it only takes files git has already, and `blanket` when
 *  it names no file of its own. Null for a command that stages nothing. */
function staging({ verb, args }) {
  const options = beforeDashes(args), after = args.slice(options.length + 1);
  if (verb === 'add' || verb === 'stage') {
    const tracked = options.some((a) => long(a, '--update', '--u') || short(a, 'u'));
    const all = tracked || options.some((a) => long(a, '--all', '--al') || long(a, '--no-ignore-removal', '--no-ignore-r') || short(a, 'A'));
    const named = [...options.filter((a) => !a.startsWith('-')), ...after], paths = all && named.length === 0 ? [':/'] : named;
    return { paths, tracked, blanket: paths.some(isWholeTree), forced: options.some((a) => long(a, '--force', '--f') || short(a, 'f')) };
  }
  if (verb !== 'commit') return null;
  const paths = [...after];
  let blanket = false;
  for (let i = 0; i < options.length; i++) {
    if (long(options[i], '--all', '--al') || short(options[i], 'a', 'mFCct')) blanket = true;
    if (COMMIT_VALUED.test(options[i])) i++;
    else if (!options[i].startsWith('-')) paths.push(options[i]);
  }
  return { paths: blanket ? [':/'] : paths, tracked: true, blanket };
}
/** An agent's own linked worktree: nobody else's work is in it to stage. One called main or live is a copy others share. */
function isOwnWorktree(folder) {
  for (let at = folder; at !== null; at = dirname(at) === at ? null : dirname(at)) {
    let git; try { git = lstatSync(join(at, '.git')); } catch { continue; }
    return git.isFile() && !/^(?:main|live)$/i.test(basename(at)) && /^gitdir:.*\/worktrees\//m.test(readFileSync(join(at, '.git'), 'utf8'));
  }
  return false;
}
/** A push to `lima-<name>:<repo>`, a test machine on this same Mac. A name with a dot in it is a host anyone can own. */
function toTestMachine({ args }) {
  const to = args.find((a, i) => !a.startsWith('-') && !/^(?:-o|--push-option|--receive-pack|--exec)$/.test(args[i - 1] ?? ''));
  return !args.some((a) => /^--repo\b/.test(a)) && /^(?:ssh:\/\/(?:[\w.-]+@)?lima-[\w-]+[:/]|(?:[\w.-]+@)?lima-[\w-]+:)/.test(to ?? '');
}

/** Programs every agent on a machine runs: ended by name, they end everybody's. */
const EVERYBODYS = /^(?:node|bun|deno|python[\d.]*|ruby|java|npm|npx|pnpm|yarn|tsx|tsc|vite|next|(?:ba|z|da)?sh|git|gh|ssh|claude|codex|gemini|agy|t3|chrome|chromium)$/i;
/** pkill, pgrep and killall words that pick processes by a word anywhere in the command, or by a program everybody runs.
 *  -P names one parent, so what it finds belongs to whoever started that one. */
function picksEverybodys(program, args) {
  if (/^(?:pkill|pgrep)$/.test(program) && args.some((a) => short(a, 'f', 'PgGstuUdF') || long(a, '--full', '--fu'))) return true;
  return /^(?:pkill|pgrep|killall|pidof)$/.test(program) && !args.some((a) => short(a, 'P') || long(a, '--parent', '--pa')) && args.some((a) => EVERYBODYS.test(a));
}
/** kill given the numbers that a search by name found, in $(..), a variable, a loop or a pipe to xargs. */
function killsWhatASearchFound(c, cmds) {
  if (c.name !== 'kill' || c.cmd.includes('-0')) return false; // -0 only asks whether it runs
  const searches = cmds.filter((s) => s !== c && (picksEverybodys(s.name, s.cmd.slice(1)) || s.name === 'ps'));
  const inWords = (s) => c.cmd.some((word) => /\$\(/.test(word) && word.includes(s.cmd.join(' ')));
  const inPipe = (s) => c.wrappers.includes('xargs') && s.pipe === c.pipe && s.stage < c.stage;
  return searches.some((s) => (inWords(s) || inPipe(s)) && (s.name !== 'ps' || cmds.some((g) => /^(?:[ef]?grep|rg|awk)$/.test(g.name) && g.pipe === s.pipe && g.stage > s.stage)));
}

const isArchive = (word) => {
  const name = word.replace(/\/$/, '').replace(/\.git$/, '');
  return /(?:^|[/:])siso-(?:archive|data)-[^/\s]*$/i.test(name) || /(?:^|[/:])SISO-DATA\/[^/\s]+$/i.test(name);
};
/** The login file of a coding agent. A product's own auth.json, such as a translation, is not one. */
const LOGIN_FILE = /(?:^|\/)(?:\.credentials\.json|(?:\.?codex[\w-]*|\.pi\/agent|opencode|\$\{?CODEX_HOME\}?)\/auth\.json|\.gemini\/oauth_creds\.json)$/;
const SHOWS = /^(?:cat|bat|less|more|head|tail|jq|yq|e?grep|rg|sed|g?awk|strings|xxd|od|hexdump|base64|nl|cut|sort|tac)$/;
/** Whether this shows a login file on the screen. Not when it goes to a file, to a program that shows nothing of it (`wc`), or
 *  into another command as $(...), and not when only the names in it are asked for. */
function printsLogin(c, cmds) {
  if (!SHOWS.test(c.name) || (c.depth > 0 && !c.remote)) return false;
  const args = c.cmd.slice(1);
  if (!args.some((a) => LOGIN_FILE.test(/^[/~$]/.test(a) ? a : posix.join(c.cwd, a)))) return false;
  if (c.name === 'jq' ? args.some((a) => /(?:^|[|\s])(?:keys|length|type|has\([^()]*\))\s*$/.test(a)) : /grep|rg/.test(c.name) && args.some((a) => short(a, 'clqL', 'ABCefm'))) return false;
  const pipe = cmds.filter((x) => x.pipe === c.pipe && x.depth === c.depth && x.stage >= c.stage), last = pipe.at(-1);
  return pipe.every((x) => SHOWS.test(x.name)) && !last.redirs.some((r) => /^&?>/.test(r.op) && r.fd !== '2' && !/^\/dev\/(?:stdout|stderr|tty)$/.test(r.target));
}
function cloned(c) {
  const git = gitCall(c);
  if (git?.verb === 'clone' || (git?.verb === 'submodule' && git.args.includes('add'))) return git.args;
  const words = c.name === 'gh' ? c.cmd.filter((w) => !w.startsWith('-')) : [];
  return words[1] === 'repo' && words[2] === 'clone' ? words.slice(3) : [];
}

/** One rule a line: its number, what it stops, why and what to do instead. `mine`: a repo nobody else works in. `own`: the
 *  agent's own worktree, asked only by the rule that needs it, as it reads the disk. */
const RULES = [
  ['W06', (c) => cloned(c).some(isArchive), 'siso-archive-*, siso-data-* and SISO-DATA repos are backups, some over 50 GB; read one file with `gh api`'],
  ['W07', (c, git, { mine }) => git?.verb === 'reset' && !mine && git.args.some((a) => long(a, '--hard', '--ha')), 'git reset --hard throws away uncommitted work, which may be another agent\'s; undo your own files by name'],
  ['W08', (c, git) => git?.verb === 'push' && !toTestMachine(git) && git.args.some((a) => /^--force(?:-|=|$)/.test(a) || short(a, 'f', 'o') || /^\+./.test(a)), 'a forced push can erase other people\'s commits; merge what is on the branch and push normally'],
  ['W08', (c, git, { cwd }) => git?.verb === 'worktree' && git.args[0] === 'remove' && git.args.some((a) => long(a, '--force', '--f') || short(a, 'f'))
    && !git.args.slice(1).every((a) => a.startsWith('-') || isThrowaway(a, c, cwd)), 'a forced worktree remove throws away its uncommitted work; read `git status` there, then remove it without force'],
  ['W09', (c, git, { mine }) => git !== null && !mine && dropsWholeTree(git), 'this throws away every uncommitted change in the folder, other agents\' too; undo your own files by name'],
  ['W10', (c, git, { cmds }) => (/^(?:pkill|killall)$/.test(c.name) && picksEverybodys(c.name, c.cmd.slice(1))) || killsWhatASearchFound(c, cmds), 'this ends every process with that name, other agents\' too; find yours with `pgrep -fl` and end it by number'],
  ['W11', (c, git, { cwd }) => (isRecursiveRm(c) && c.cmd.slice(1).some((a) => !a.startsWith('-') && isKept(a, c, cwd))) || findsAndDeletes(c, cwd), 'this deletes a whole home, project or system folder for good; name the folder inside it that you made'],
  ['W17', (c) => wipesDisk(c), 'this writes over a whole disk; work on a file or a folder instead'],
  ['W17', (c, git, { cwd }) => /^(?:chmod|chown|chgrp)$/.test(c.name) && c.cmd.slice(1).some((a) => short(a, 'R') || long(a, '--recursive', '--rec')) && c.cmd.slice(2).some((a) => !a.startsWith('-') && (isHomeOrAbove(a, c, cwd) || isSystem(placeOf(a, c, cwd)))),
    'this changes who may open every file in a home or system folder, and nothing can put that back; name the folder you made'],
  ['W17', (c) => /^(?:rm|shred|unlink)$/.test(c.name) && c.cmd.slice(1).some((a) => PRIVATE_KEY.test(a)), 'this deletes a private key, and what it opens is locked for good'],
  ['W17', (c) => c.name === 'crontab' && c.cmd.slice(1).some((a) => short(a, 'r', 'u')), 'this deletes every scheduled job; list them with `crontab -l` and take out the one you mean'],
  ['W12', (c, git, { fresh }) => git?.verb === 'stash' && !fresh && !/^(?:list|show|-h|--help)$/.test(git.args[0] ?? ''), 'every worktree shares one stash, so another agent can take yours; commit named files on your branch'],
  ['W13', (c, git, { mine, own }) => git !== null && !mine && staging(git)?.blanket === true && !own(), 'this stages everybody\'s work; name your files, or work in a worktree of your own'],
  ['W14', (c, git) => git?.verb === 'clone' && git.args.some((a) => long(a, '--shared', '--sha') || short(a, 's', 'obucj')) && git.args.some((a) => long(a, '--filter', '--fi')), 'git clone --shared with --filter starts git without end; use `git worktree add`, or --reference-if-able on a full mirror'],
  ['W16', (c, git, { cmds }) => printsLogin(c, cmds), 'this puts a login into the chat, where it is stored; check it with the program itself (`codex login status`), or read only its `keys`'],
];
/** For a command the reader could not finish: the same walls on the bare text, so that being unreadable is no way past. */
const LOOKS_LIKE = /\bgit\b[^\n;|&]*\s(?:reset\s[^\n;|&]*--hard|push\s[^\n;|&]*(?:--force|\s-f\b|\s\+\w)|stash\b(?!\s+(?:list|show)))|\brm\s+-\w*[rR]\w*\s+(?:[^\n;|&]*\s)?(?:~|\$\{?HOME\}?|\/)\/?\*?(?=[\s;|&)]|$)|\bpkill\b[^\n;|&]*\s-\w*f\b/;

const fenced = (house, houses, ...texts) => (houses?.fences ?? []).find((f) => f.house !== house && !(f.open ?? []).includes(house) && texts.some((t) => f.pattern.test(t)));

/**
 * Why this command is refused, or null. `disk` also looks at the repos it names (what is staged, what a folder holds).
 * `seat`: the seat's config folder, which names its house. `throwaway`: whether a folder is one nobody else works in.
 */
export function refusal(command, { cwd = process.cwd(), seat = '', houses = null, disk = true, throwaway = isThrowaway } = {}) {
  let read;
  try { read = normalize(command); } catch (e) { read = { cmds: [], broken: `the reader failed: ${String(e?.message ?? e).slice(0, 80)}` }; }
  const words = read.cmds.map((c) => [...c.cmd, ...c.redirs.map((r) => String(r.target ?? ''))].join('\n')).join('\n');
  const house = (houses?.seats?.houses?.find(([, pattern]) => pattern.test(seat)) ?? [houses?.seats?.fallback ?? 'siso'])[0];
  const fence = fenced(house, houses, command, words);
  if (fence) return `[W02] a ${house} seat may not touch ${fence.what}. ${houses.wallNote ?? ''}`.trim();
  const made = inNewRepo(read.cmds, (c) => { const at = disk && !c.remote ? folderOf(c, cwd) : null; return at !== null && existsSync(join(at, '.git')); });
  let entered = ''; // the last cd's own words (or git -C's), for when the reader only knows that it left
  for (const c of read.cmds) {
    if (c.name === 'cd') entered = c.cmd[1] ?? '';
    const git = gitCall(c), fresh = made.has(c), at = filesOf(c), went = git?.folder ?? entered, mine = fresh || throwaway(at === '?' && went.startsWith('$') ? went : at, c, cwd);
    const own = () => { const where = disk && !c.remote ? folderOf(c, cwd) : null; return where !== null && isOwnWorktree(where); };
    const hit = RULES.find(([, test]) => test(c, git, { cwd, fresh, mine, own, cmds: read.cmds }));
    if (hit) return `[${hit[0]}] ${hit[2]}.`;
  }
  if (read.broken && LOOKS_LIKE.test(command.replace(/["'\\]/g, ''))) return `[W15] this could not be read to its end (${read.broken}) and seems to undo or delete work; write it plainly, one command a line.`;
  if (!disk) return null;
  const here = read.cmds.filter((c) => !c.remote);
  return stagedState(here, cwd) ?? movedRepo(here, cwd);
}

const STATE_NAMES = [
  [/(?:^|\/)\.env(?:\.(?!example$|sample$|template$|dist$)[^/]+)?$/, 'an env file'],
  [/\.(?:sqlite3?|db)(?:-wal|-shm|-journal)?$/i, 'a database'],
  [/(?:^|\/)\.credentials\//, 'a file under .credentials/'],
  [/(?:^|\/)(?:id_rsa|id_ed25519|id_ecdsa)$|\.(?:pem|p12|pfx|key)$/, 'a private key'],
  [/(?:^|\/)(?:settings\.local\.json|credentials\.json|auth\.json|\.netrc)$/, 'a login file'],
  [/(?:^|\/)\.claude\/projects\/|(?:^|\/)\.codex\/sessions\//, 'a transcript'],
];

const LOCK_FILE = /(?:^|\/)(?:[\w.-]*[-.]lock(?:\.\w+)?|go\.sum|npm-shrinkwrap\.json)$/; // full of hashes; by name the scanner skips them itself

/** W03 and W04: a commit may not take a secret, a login, a database or a transcript into git. */
function stagedState(cmds, cwd) {
  const pending = new Map();
  for (const c of cmds) {
    const git = gitCall(c), stages = git && staging(git), repo = stages ? folderOf(c, cwd) : null;
    if (repo === null) continue;
    const known = (paths) => paths.map((p) => home(p)).filter((p) => p === '*' || !unknown(p)), had = pending.get(repo) ?? { any: [], tracked: [] };
    const now = { any: had.any, tracked: had.tracked, forced: had.forced || stages.forced }, takes = stages.tracked ? 'tracked' : 'any';
    now[takes] = [...now[takes], ...known(stages.paths)];
    if (git.verb !== 'commit') { pending.set(repo, now); continue; }
    const list = (...args) => {
      try { return execFileSync('git', ['-C', repo, ...args], { encoding: 'utf8', timeout: 4000, stdio: ['ignore', 'pipe', 'ignore'] }).split('\0').filter(Boolean); } catch { return []; }
    };
    const files = (paths, ...how) => (paths.length ? list('ls-files', ...how, '-z', '--', ...paths) : []);
    const has = new Set(files(now.any)), others = [...files(now.any, '--others', '--exclude-standard'), ...now.any.filter((p) => !has.has(p) && !isWholeTree(p))];
    const added = [...list('diff', '--cached', '--name-only', '--diff-filter=A', '-z'), ...others];
    for (const name of added) {
      const hit = STATE_NAMES.find(([pattern]) => pattern.test(name));
      if (hit) return `[W03] ${name} is ${hit[1]}; secrets and state stay out of git.`;
    }
    // Of a file git has already, only the lines this commit adds: an old line, such as a checksum in a lock file, is not its doing.
    // The same for a folder, with the whole of each new file in it when it is added; `add -f` may take an ignored file too, so
    // then the folder is read as it lies.
    const fresh = (paths) => files(paths, '--others', '--exclude-standard').filter((p) => !LOCK_FILE.test(p));
    const scanOf = (path) => {
      const folder = isFolder(path), lines = (folder ? now.forced : files([path]).length !== 1) ? null : newLines(repo, path);
      if (lines === null) return [[['dir', path]]];
      const added = folder && now.any.some((p) => resolve(repo, p) === path) ? fresh([path]) : [];
      return [[['stdin'], lines], ...(added.length ? [[['stdin'], textOf(repo, added)]] : [])];
    };
    // Scanned: what is staged already, each file named here, and for a blanket add the new lines of tracked files and the new files.
    const all = [...now.any, ...now.tracked], wide = all.some(isWholeTree), loose = now.any.some(isWholeTree) ? others.filter((p) => !LOCK_FILE.test(p)) : [];
    const scans = [[['git', '--staged', repo]], ...(wide ? [[['git', '--pre-commit', repo]]] : []), ...(loose.length ? [[['stdin'], textOf(repo, loose)]] : []),
      ...all.filter((p) => !isWholeTree(p)).map((p) => resolve(repo, p)).filter((p) => existsSync(p)).flatMap(scanOf)];
    for (const [args, text] of scans) {
      try {
        execFileSync(process.env.SISO_GITLEAKS || 'gitleaks', [args[0], '--no-banner', '--redact', '--exit-code', '42', ...args.slice(1)], { cwd: repo, timeout: 8000, input: text ?? '', stdio: ['pipe', 'ignore', 'ignore'] });
      } catch (error) {
        if (error.status === 42) return '[W04] gitleaks found a secret in what this commits; take it out, and change it if it was ever pushed.';
      }
    }
  }
  return null;
}

const isFolder = (path) => { try { return lstatSync(path).isDirectory(); } catch { return false; } };
/** The lines a commit of this file or folder adds, or null when that cannot be told: a link, or a repo with no commit yet. */
function newLines(repo, path) {
  try {
    if (!lstatSync(path).isFile() && !isFolder(path)) return null;
    return execFileSync('git', ['-C', repo, 'diff', 'HEAD', '-U0', '--no-ext-diff', '--no-color', '--', path], { encoding: 'utf8', timeout: 4000, maxBuffer: 64e6, stdio: ['ignore', 'pipe', 'ignore'] })
      .split('\n').filter((line) => line.startsWith('+') && !line.startsWith('+++ ')).map((line) => line.slice(1)).join('\n');
  } catch { return null; }
}

/** The text of these files, for the secret scan: 1 MB of each and 16 MB in all, as a secret sits in a small file. */
function textOf(repo, names) {
  const parts = [];
  let left = 16e6;
  for (const name of names) {
    if (left <= 0) break;
    try { const at = resolve(repo, name); if (lstatSync(at).isFile()) { const text = readFileSync(at).subarray(0, Math.min(1e6, left)); parts.push(text, Buffer.from('\n')); left -= text.length; } } catch { /* gone, or not ours to read */ }
  }
  return Buffer.concat(parts);
}

/** W05: a git repo or linked worktree is not moved or deleted while work in it would be lost. */
function movedRepo(cmds, cwd) {
  const tool = process.env.SISO_CAN_MOVE || join(homedir(), 'Projects', 'siso-os', 'bin', 'can-move');
  if (!existsSync(tool)) return null;
  for (const c of cmds) {
    const args = c.cmd.slice(1), operands = [];
    let intoFolder = false;
    for (let i = 0, only = false; i < args.length; i++) {
      const a = args[i];
      if (only || a === '-' || !a.startsWith('-')) operands.push(a);
      else if (a === '--') only = true;
      else if (a === '-t' || a === '--target-directory') { intoFolder = true; i++; }
      else if (a.startsWith('--target-directory=')) intoFolder = true;
      else if (a === '-S' || a === '--suffix') i++;
    }
    const targets = c.name === 'mv' ? (intoFolder ? operands : operands.slice(0, -1))
      : isRecursiveRm(c) || c.name === 'trash' || c.name === 'trash-put' ? operands
        : c.name === 'gio' && args[0] === 'trash' ? operands.slice(1) : [];
    const at = targets.length ? folderOf(c, cwd) : null;
    for (const target of targets.map((t) => home(t)).filter((t) => !unknown(t) && (at !== null || t.startsWith('/')))) {
      const why = folderRefusal(resolve(at ?? '/', target), tool, true);
      if (why) return why;
    }
  }
  return null;
}

function folderRefusal(folder, tool, top) {
  const stat = (p) => { try { return lstatSync(p); } catch { return null; } };
  if (!stat(folder)?.isDirectory()) return null;
  const git = stat(join(folder, '.git'));
  if (git?.isFile()) {
    const store = /^gitdir:\s*(.+)$/m.exec(readFileSync(join(folder, '.git'), 'utf8'));
    return store && existsSync(resolve(folder, store[1].trim())) ? `[W05] ${folder} is a linked worktree; use \`git worktree remove\` or \`git worktree move\`.` : null;
  }
  if (git?.isDirectory()) {
    try { execFileSync(tool, [folder], { encoding: 'utf8', timeout: 8000, stdio: ['ignore', 'pipe', 'pipe'] }); return null; } catch (error) {
      if (error.status !== 1) return null;
      const reasons = String(error.stdout || '').trim().split('\n').map((l) => l.trim()).filter((l) => l && l !== 'DO-NOT-MOVE');
      return `[W05] can-move says DO-NOT-MOVE for ${folder}: ${reasons.join('; ').slice(0, 400)}`;
    }
  }
  if (!top) return null;
  let inside = [];
  try { inside = readdirSync(folder, { withFileTypes: true }).filter((e) => e.isDirectory()).slice(0, 500); } catch { return null; }
  for (const one of inside) {
    const why = folderRefusal(join(folder, one.name), tool, false);
    if (why) return why;
  }
  return null;
}

const read = (payload) => ({ tool: String(payload?.tool_name || payload?.toolName || payload?.name || ''), input: payload?.tool_input || payload?.toolInput || payload?.input || {} });
const seatOf = () => `${process.env.CLAUDE_CONFIG_DIR || ''} ${process.env.CODEX_HOME || ''}`;
/** Which house a seat belongs to is in houses.mjs, which the public copy does not have. */
async function housesHere() {
  const file = new URL('./houses.mjs', import.meta.url);
  return existsSync(file) ? import(file.href) : null;
}

/** Why the command in a hook's message is refused, or null. */
export async function commandWall(payload) {
  const { tool, input } = read(payload);
  if (!/^(?:bash|exec|exec_command|functions\.exec)$/i.test(tool)) return null;
  const asked = typeof input === 'string' ? input : input.command ?? input.cmd ?? '';
  const why = refusal(Array.isArray(asked) ? asked.at(-1) ?? '' : String(asked), { cwd: payload.cwd || process.cwd(), seat: seatOf(), houses: await housesHere() });
  return why && `SISO safety wall ${why}`;
}
