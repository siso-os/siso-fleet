// One test a wall: what it stops, spelled the ways agents and shells spell it, and the ordinary work beside it that it lets by.
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { chmodSync, cpSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import test from 'node:test';
import { refusal } from '../hooks/lib/safety.mjs';

const HOOKS = resolve(import.meta.dirname, '../hooks');
// This machine's own can-move and gitleaks decide nothing here: the two tests that need one bring their own.
process.env.SISO_CAN_MOVE = join(tmpdir(), 'no-can-move-here');
process.env.SISO_GITLEAKS = join(tmpdir(), 'no-gitleaks-here');
delete process.env.T3CODE_THREAD_ID; // nor do the chats open on it: model-guard counts the writers beside this thread

const SHARED = '/srv/work/shop';
const wall = (command, options = {}) => refusal(command, { cwd: SHARED, disk: false, ...options })?.slice(1, 4) ?? null;
const stops = (id, ...commands) => { for (const c of commands) assert.equal(wall(c), id, c); };
const passes = (...commands) => { for (const c of commands) assert.equal(wall(c), null, c); };
const inTemp = (check) => { const dir = mkdtempSync(join(tmpdir(), 'safety-')); try { return check(dir); } finally { rmSync(dir, { recursive: true, force: true }); } };

test('the three commands that walked past the old guard are stopped, and every other way a shell hides a word', () => {
  stops('W08', 'git push --force origin main', 'git pu"sh" --force origin main', "g'i't push --force", 'env A=1 /usr/bin/git push -f', 'bash -c "git push -f"',
    "ssh mini 'git push --force'", 'X=push; git $X --force', '(git push --force)', 'eval "git push --force"', 'true && git push -qf', 'git push origin +main',
    `node -e 'require("child_process").execSync("git push --force")'`, 'git push --force-with-lease', 'git push \\\n  --force');
  stops('W11', 'rm -rf ~/', 'r"m" -rf ~/');
});

test('the same words in a message, an echo, a search or a file stop nothing', () => {
  passes('echo "git push --force"', "rg 'git reset --hard' docs", 'git commit -m "git stash is refused now" -- a.ts', "git commit -F - <<'E'\nno rm -rf ~ and no git add -A\nE",
    "cat > note.md <<'E'\ngit push --force\nE", 'gh pr comment 5 --body "pkill -f node"', 'git log --grep="push --force"');
});

test('W06: a backup repo is never cloned', () => {
  stops('W06', 'git clone https://github.com/sisodias/siso-archive-old.git', 'gh repo clone sisodias/siso-data-people', 'git submodule add git@github.com:SISO-DATA/x', 'cd /tmp && git clone --depth 1 git@github.com:SISO-DATA/x.git y');
  passes('git clone https://github.com/sisodias/siso-omarchy', 'gh api repos/sisodias/siso-archive-old/readme', 'git -C siso-archive-old log');
});

test('W07: uncommitted work is not reset away', () => {
  stops('W07', 'git reset --hard', 'git reset --hard HEAD~1', 'git -C ../x reset -q --hard origin/main', 'git reset --har');
  passes('git reset --soft HEAD~1', 'git reset HEAD a.ts', 'cd /tmp/probe && git reset --hard HEAD', 'git help reset');
});

test('W08: no forced worktree remove, but a copy in a temporary or scratch folder may go', () => {
  stops('W08', 'git worktree remove -f ../other', 'git worktree remove --force ~/Projects/x-wt', 'git worktree remove ../a --force');
  passes('git worktree remove ../other', 'git worktree remove --force /tmp/probe', 'git worktree remove --force /private/tmp/claude-501/x/scratchpad/wt', 'S=$(mktemp -d /tmp/p.XXXX); git worktree remove --force $S/wt',
    'git push -q origin picture/floor-1218', 'git push -u origin HEAD', 'git push -o force origin main');
});

test('W08: a forced push to a test machine on this Mac goes ahead, and to nothing that only looks like one', () => {
  passes('git push -q -f lima-acme-ci:station/shop.git HEAD:refs/heads/main', 'git push --force ssh://ci@lima-ci/srv/shop.git main', 'git push -o x -f lima-ci:shop.git');
  stops('W08', 'git push -f origin lima-ci:main', 'git push -f lima-ci.example.com:shop.git', 'git push -f lima-ci/shop.git', 'git push -f lima-ci', 'git push -f --repo=origin lima-ci:shop.git', 'git push -f mini:lima-ci:shop.git');
});

test('W09: a whole folder is not wiped back in any spelling, and a named file is an edit like any other', () => {
  stops('W09', 'git checkout -- .', 'git checkout -q -- .', 'git checkout .', 'git checkout HEAD -- .', 'git restore .', 'git restore --staged --worktree .', 'git clean -fd', 'git clean -xdf .', 'git clean --force -d');
  passes('git checkout -- src/a.ts', 'git restore src/a.ts', 'git restore --staged .', 'git clean -nd', 'git clean -fd dist', 'git checkout main', 'git checkout -b x', 'cd /tmp/probe && git checkout -- .',
    'D=/tmp/tree; git --work-tree=$D checkout HEAD -- .');
});

test('W10: processes are ended by number, not by a word in their command', () => {
  stops('W10', 'pkill -f node', 'pkill -9 -f "vite dev"', 'pkill --full node', 'pkill -fl node', 'sudo pkill -f x');
  stops('W10', 'killall node', 'killall -9 node', 'pkill node', 'pkill -x python3.12', 'kill $(pgrep -f vite)', 'kill -9 `pgrep -f vite`', 'kill "$(pgrep node)"',
    'pids=$(pgrep -f vite); kill $pids', 'for p in $(pgrep -f vite); do kill "$p"; done', 'pgrep -f vite | xargs kill', 'pgrep -f vite | xargs -r sudo kill -TERM',
    "ps aux | grep vite | awk '{print $2}' | xargs kill -9", "kill $(ps aux | awk '/vite/{print $2}')", "ssh mini 'killall node'");
  passes('pkill -x my-tool', 'killall my-tool', 'pgrep -fl node', 'kill 123', 'pgrep -fl node; kill 123', 'ps aux | grep node; kill 123', 'kill $!', 'kill "$(cat /tmp/my.pid)"',
    'kill -0 $(pgrep -f vite)', 'kill $(pgrep -x my-tool)', 'pkill -P 123 node', 'pgrep -P 123 | xargs kill', 'kill $(lsof -ti:3000)', 'lsof -ti tcp:3000 | xargs kill', 'grep -rn "killall node" docs');
});

test('W11: the home folder, what holds it and the disk are never deleted', () => {
  stops('W11', 'rm -rf /', 'rm -rf /*', 'rm -rf ~', 'rm -r -f ~', 'rm -rf "$HOME"', 'rm -rf ${HOME}/*', `rm -rf ${homedir()}`, 'rm -rf {/tmp/x,~}', 'cd ~ && rm -rf *', 'cd ~/x && rm -rf ../.*', 'rm --recursive --force ~', 'sudo rm -rf /Users', "ssh worker 'rm -rf /Users/someone'", "ssh worker 'cd ~ && rm -rf *'",
    'rm -rf -- ~', 'find . -name x -exec rm -rf / \\;', 'rm -r ~/');
  passes('rm -rf /tmp/build', 'rm -rf ~/Projects/shop/dist', 'rm -rf node_modules', 'cd /tmp/x && rm -rf *', 'rm ~/note.txt', 'rm -rf "$DIR"', 'rm -rf /Users/someone/x');
});

test('W11: nor is a whole folder of documents, projects or logins, or one of the system', () => {
  stops('W11', 'rm -rf ~/Documents', 'rm -rf ~/Documents/', 'rm -rf ~/Documents/*', 'rm -rf ~/SISO_Workspace', 'rm -rf ~/Projects', 'cd ~ && rm -rf Projects', 'rm -rf /Users/someone/Desktop', 'rm -rf ~/.ssh', 'rm -rf ~/.config', 'sudo rm -rf /etc', 'rm -rf /usr/*',
    'find / -delete', 'find ~ -type f -delete', 'find ~/Documents -exec rm -rf {} +', 'cd ~/Projects && find . -delete', "ssh mini 'rm -rf ~/Projects'", 'bash -c "rm -rf ~/Documents"');
  passes('rm -rf ~/Projects/shop', 'rm -rf ~/Documents/old', 'rm -rf ~/.cache', 'rm -rf ~/.config/my-tool', 'rm -rf ~/SISO_Workspace/_data/scratch/x', 'rm -rf /usr/local/lib/mine', 'rm -rf Documents', 'rm -rf /srv/work/shop/etc', 'find . -delete',
    'find ~ -name .DS_Store -delete', 'find ~/Downloads -mtime +30 -delete', 'find /tmp/x -delete', 'find ~ -type f', 'echo "rm -rf ~/Documents"', "rg 'rm -rf ~/Projects' docs");
});

test('W17: a disk is not written over, a home not opened to everybody, a key or every scheduled job not deleted', () => {
  stops('W17', 'dd if=/dev/zero of=/dev/nvme0n1', 'sudo dd if=x.iso of=/dev/disk4 bs=1m', 'mkfs.ext4 /dev/sda1', 'mkfs -t ext4 /dev/sdb', 'wipefs -a /dev/sda', 'cat x > /dev/sda', 'diskutil eraseDisk APFS X disk4', 'shred /dev/sda',
    'chmod -R 777 /', 'chmod -R 000 ~', 'sudo chown -R me ~', 'chown -R me:me /usr', 'chmod --recursive 777 /etc', 'shred -u ~/.ssh/id_ed25519', 'rm ~/.ssh/id_rsa', 'rm ~/.ssh/*', 'crontab -r', 'crontab -u me -r');
  passes('dd if=/dev/zero of=/tmp/x bs=1M count=1', 'dd if=/dev/sda of=disk.img', 'mkfs.ext4 disk.img', 'wipefs /dev/sda', 'echo x > /dev/null', 'cat a > /dev/stderr', 'diskutil list', 'cp /dev/sda disk.img', 'chmod -R 755 dist', 'chmod 700 ~', 'chmod -R 700 ~/.ssh',
    'chown -R me ~/Projects/shop', 'rm ~/.ssh/known_hosts', 'rm ~/.ssh/id_rsa.pub', 'crontab -l', 'crontab jobs.txt', 'echo "mkfs.ext4 /dev/sda"', 'git commit -m "crontab -r is refused" -- a.ts');
});

test('W12: the one stash all worktrees share is not used, and may be read', () => {
  stops('W12', 'git stash', 'git stash&&git pull', 'bash -c "git stash"', 'sh -lc "git stash pop"', '(git stash)', 'git stash push -u -m x', 'cd /tmp/wt && git stash');
  passes('git stash list', 'git stash show -p', 'git stash --help', 'bash -c "git stash list"', 'git init -q /tmp/n && cd /tmp/n && git stash');
});

test('W13: files are staged by name', () => {
  stops('W13', 'git add -A', 'git add .', 'git add --all', 'git add -u', 'git add -A .', 'git -C repo add -A', 'git add .;git commit -m x', 'git commit -am "fix"', 'git commit -a -m fix', 'git commit --all -m fix', 'git add :/', "git add '*'", 'git add -f .', 'git stage .');
  passes('git add src/a.ts docs/b.md', 'git add -A src/', 'git add -u lib', 'git commit -m "add -A support" -- a.ts', 'git commit --amend --no-edit', 'git commit -m -a', 'git commit -ma', 'git add -p src/a.ts', 'git status .',
    'cd $(mktemp -d) && git add -A', 'git -C $(mktemp -d /tmp/x.XXXX) add -A', 'git init -q . && git add -A', 'git init /srv/new && cd /srv/new && git add . && git commit -qam one');
  stops('W13', 'git init -q /srv/new; cd /srv/work/shop && git add -A', 'cd $A; git init; cd $B; git add -A', 'cd $(mktemp -d) && git -C $B add -A');
});

test('W13: in a worktree of its own an agent stages as it likes; not in the shared checkout, in main or live, or where nobody can look', () => inTemp((dir) => {
  const git = (...args) => execFileSync('git', ['-C', join(dir, 'shop'), '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { stdio: 'ignore' });
  const asked = (at, command = 'git add -A') => refusal(command, { cwd: join(dir, at), throwaway: () => false })?.slice(1, 4) ?? null;
  execFileSync('git', ['init', '-q', join(dir, 'shop')]);
  git('commit', '-q', '--allow-empty', '-m', 'x');
  for (const name of ['mine', 'main', 'live']) git('worktree', 'add', '-q', '--detach', join(dir, name));
  for (const name of ['mine/src', 'module']) mkdirSync(join(dir, name));
  writeFileSync(join(dir, 'module/.git'), 'gitdir: ../shop/.git/modules/module\n');
  for (const command of ['git add -A', 'git add .', 'git commit -qam x', 'git add -A && git commit -m x']) assert.equal(asked('mine', command), null, command);
  assert.equal(asked('mine/src'), null, 'a folder inside it');
  assert.equal(asked('shop', 'cd ../mine && git add -A'), null);
  for (const at of ['shop', 'main', 'live', 'module']) assert.equal(asked(at), 'W13', at);
  assert.equal(asked('mine', 'git -C ../shop add -A'), 'W13');
  assert.equal(asked('mine', 'cd "$SOMEWHERE" && git add -A'), 'W13');
  assert.equal(asked('mine', `ssh mini 'git -C ${dir}/mine add -A'`), 'W13', 'the same path on another machine is another folder');
  assert.equal(asked('mine', 'git reset --hard'), 'W07', 'only staging is let by there');
  writeFileSync(join(dir, 'mine/.env'), 'A=1\n');
  for (const command of ['git add -A && git commit -m x', 'git add . && git commit -m x']) assert.equal(asked('mine', command), 'W03', command);
  assert.equal(asked('mine/src', 'git add . && git commit -m x'), null, 'the env file is not in this folder');
  assert.equal(asked('mine', 'git add -u && git commit -m x'), null, 'git does not have the env file yet');
}));

test('git init makes a repo new only where there was none', () => inTemp((dir) => {
  const stash = () => refusal('git init -q; git stash', { cwd: dir })?.slice(1, 4) ?? null;
  assert.equal(stash(), null);
  execFileSync('git', ['init', '-q', dir]);
  assert.equal(stash(), 'W12');
}));

test('W14: a shared clone with a filter is stopped, and each alone is fine', () => {
  stops('W14', 'git clone --no-checkout --shared --filter=blob:none /a.git /b', 'git clone -s --filter=tree:0 /a.git /b', 'git -c protocol.version=2 clone -ns --filter blob:none /a.git /b', "ssh mini 'git clone --shared --filter=blob:none /a.git /b'");
  passes('git clone --filter=blob:none https://github.com/org/repo b', 'git clone --shared /a.git b', 'git clone --reference-if-able /a.git --filter=blob:none https://github.com/org/repo b');
});

test('W16: a coding agent\'s login file is not shown in the chat, and may be used, counted or listed', () => {
  stops('W16', 'cat ~/.codex/auth.json', 'cat ~/.claude-two/.credentials.json', 'cd ~/.codex && cat auth.json', 'cat "$CODEX_HOME/auth.json"', "ssh mini 'cat ~/.codex/auth.json'",
    'cat ~/.codex/auth.json | head -5', 'cat ~/.codex/auth.json 2>/dev/null', 'jq -r .tokens.access_token ~/.config/seats/codex-one/auth.json', 'grep token ~/.pi/agent/auth.json');
  passes('ls -la ~/.codex/auth.json', 'jq keys ~/.codex/auth.json', "jq '.tokens | keys' ~/.codex/auth.json", 'cat ~/.codex/auth.json | wc -c', 'grep -c token ~/.codex/auth.json',
    'cat ~/.codex/auth.json > /tmp/copy', 'T=$(jq -r .x ~/.codex/auth.json) curl https://x', 'cat locales/en/auth.json', 'jq . src/auth.json', "git commit -m 'cat ~/.codex/auth.json'", 'cat ~/.codex/config.toml');
});

test('W15: a command that cannot be read to its end is stopped only when it seems to undo or delete work', () => {
  const deep = (inner) => { let c = inner; for (let i = 0; i < 80; i++) c = `$(${c})`; return `echo ${c}`; };
  assert.equal(wall(deep('git push --force')), 'W15');
  assert.equal(wall(deep('ls')), null);
});

test('W02: a house does not reach another house\'s logins, however the path is written', () => {
  const houses = { seats: { fallback: 'siso', houses: [['b', /claude-b\b/]] }, wallNote: '', fences: [{ house: 'a', open: ['siso'], pattern: /A_Workspace\/\.credentials/, what: "A's logins" }] };
  const from = (seat, command) => wall(command, { houses, seat });
  for (const c of ['cat ~/A_Workspace/.credentials/x', 'cat ~/A_Workspace/.cred"entials"/x', 'D=~/A_Workspace; cat $D/.credentials/x', 'cat < ~/A_Workspace/.crede\\ntials/x']) assert.equal(from('.config/claude-b', c), 'W02', c);
  assert.equal(from('.config/claude-b', 'ls ~/A_Workspace/docs'), null);
  assert.equal(from('.config/claude-c', 'cat ~/A_Workspace/.credentials/x'), null, 'a house the fence is open to');
});

test('W03 and W04: a commit takes no env file, database or found secret, also from a folder named whole', () => inTemp((dir) => {
  const git = (...args) => execFileSync('git', ['-C', dir, '-c', 'user.name=t', '-c', 'user.email=t@x.invalid', ...args], { stdio: 'ignore' });
  const commit = (command) => refusal(command, { cwd: dir })?.slice(1, 4) ?? null;
  git('init', '-q');
  mkdirSync(join(dir, 'conf'));
  for (const [name, text] of [['.env', 'A=1\n'], ['conf/live.sqlite3', 'x'], ['.env.example', 'A=\n'], ['app.js', 'let x\n']]) writeFileSync(join(dir, name), text);
  assert.equal(commit('git add .env && git commit -m x'), 'W03');
  assert.equal(commit('git add conf && git commit -m x'), 'W03', 'the database is inside the folder');
  assert.equal(commit('git add app.js .env.example && git commit -m x'), null);
  git('add', '-f', '.env');
  assert.equal(commit('git commit -m x'), 'W03', 'staged earlier');
  git('rm', '-q', '--cached', '.env');
  const leaks = join(dir, '.git/leaks'); // where git does not see it
  writeFileSync(leaks, '#!/bin/sh\nexit 42\n'); chmodSync(leaks, 0o755);
  const none = process.env.SISO_GITLEAKS;
  process.env.SISO_GITLEAKS = leaks;
  try {
    assert.equal(commit('git add app.js && git commit -m x'), 'W04');
    // This one finds a secret only in text that is piped to it: the new files of a blanket add.
    writeFileSync(leaks, '#!/bin/sh\n[ "$1" = stdin ] && grep -q "let x" && exit 42\nexit 0\n');
    assert.equal(commit('git add app.js conf/../app.js && git commit -m x'), null);
    rmSync(join(dir, 'conf'), { recursive: true }); rmSync(join(dir, '.env'));
    assert.equal(commit('git add . && git commit -m x'), 'W04');
    writeFileSync(join(dir, 'app.js'), 'y\n'); writeFileSync(join(dir, 'package-lock.json'), 'let x\n');
    assert.equal(commit('git add . && git commit -m x'), null, 'a lock file is all hashes');
    // And this one only in the new lines of files git has.
    writeFileSync(leaks, '#!/bin/sh\n[ "$2 $1" = "--no-banner git" ] && case "$*" in *--pre-commit*) exit 42;; esac\nexit 0\n');
    assert.equal(commit('git commit -am x'), 'W04');
    // Of a file git has already, only the lines the commit adds are looked at, whether it is named to add or to commit.
    writeFileSync(join(dir, 'kit.lock'), 'old secret\nversion 1\n'); git('add', 'kit.lock'); git('commit', '-q', '-m', 'x');
    writeFileSync(leaks, '#!/bin/sh\n[ "$1" = stdin ] && { grep -q secret && exit 42; exit 0; }\n[ "$1" = dir ] && grep -q secret "$6" && exit 42\nexit 0\n');
    writeFileSync(join(dir, 'kit.lock'), 'old secret\nversion 2\n');
    for (const c of ['git add kit.lock && git commit -m x', 'git commit -m x kit.lock']) assert.equal(commit(c), null, `${c}: the secret is an old line`);
    writeFileSync(join(dir, 'kit.lock'), 'old secret\nnew secret\n');
    for (const c of ['git add kit.lock && git commit -m x', 'git commit -m x kit.lock']) assert.equal(commit(c), 'W04', c);
    writeFileSync(join(dir, 'fresh.txt'), 'a secret\n');
    assert.equal(commit('git add fresh.txt && git commit -m x'), 'W04', 'every line of a new file is new');
    // A folder is read the same way: what the commit adds in it, not what lay there before or what git leaves alone.
    writeFileSync(leaks, '#!/bin/sh\n[ "$1" = stdin ] && { grep -q secret && exit 42; exit 0; }\n[ "$1" = dir ] && grep -rq secret "$6" && exit 42\nexit 0\n');
    mkdirSync(join(dir, 'lib')); writeFileSync(join(dir, 'lib/old.js'), 'old secret\n1\n'); writeFileSync(join(dir, '.gitignore'), 'cache\n');
    git('add', 'lib', '.gitignore'); git('commit', '-q', '-m', 'x');
    writeFileSync(join(dir, 'lib/old.js'), 'old secret\n2\n'); writeFileSync(join(dir, 'lib/cache'), 'a secret git ignores\n'); writeFileSync(join(dir, 'lib/new.js'), 'plain\n');
    const whole = ['git add lib && git commit -m x', 'git add -A lib && git commit -m x', 'git add -u lib && git commit -m x', 'git commit -m x lib'];
    for (const c of whole) assert.equal(commit(c), null, `${c}: nothing it adds is a secret`);
    assert.equal(commit('git add -f lib && git commit -m x'), 'W04', 'a forced add takes the ignored file');
    writeFileSync(join(dir, 'lib/new.js'), 'a secret\n');
    for (const c of whole.slice(0, 2)) assert.equal(commit(c), 'W04', `${c}: a new file`);
    for (const c of whole.slice(2)) assert.equal(commit(c), null, `${c}: takes no new file`);
    writeFileSync(join(dir, 'lib/new.js'), 'plain\n'); writeFileSync(join(dir, 'lib/old.js'), 'old secret\nnew secret\n');
    for (const c of whole) assert.equal(commit(c), 'W04', `${c}: a new line`);
  } finally { process.env.SISO_GITLEAKS = none; }
}));

test('W05: a linked worktree is not deleted or moved by hand, and a plain folder may be', () => inTemp((dir) => {
  for (const name of ['store', 'wt', 'plain', 'holds', 'holds/wt']) mkdirSync(join(dir, name));
  for (const at of ['wt', 'holds/wt']) writeFileSync(join(dir, at, '.git'), `gitdir: ${join(dir, 'store')}\n`);
  const canMove = join(dir, 'can-move');
  writeFileSync(canMove, '#!/bin/sh\nexit 0\n'); chmodSync(canMove, 0o755);
  const none = process.env.SISO_CAN_MOVE;
  process.env.SISO_CAN_MOVE = canMove;
  try {
    for (const c of [`rm -rf ${dir}/wt`, 'r"m" -rf wt', 'mv wt elsewhere', 'rm -rf holds', `cd ${dir}/holds && rm -r wt`]) assert.equal(refusal(c, { cwd: dir })?.slice(1, 4), 'W05', c);
    for (const c of ['rm -rf plain', 'mv plain wt', 'ls wt']) assert.equal(refusal(c, { cwd: dir }), null, c);
  } finally { process.env.SISO_CAN_MOVE = none; }
}));

const ask = (hooks, name, payload, env = {}) => {
  const r = spawnSync(process.execPath, [join(hooks, name)], { input: typeof payload === 'string' ? payload : JSON.stringify(payload), encoding: 'utf8', env: { ...process.env, SISO_MERGE_GUARD_GH: join(tmpdir(), 'no-gh-here'), ...env } });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout === '' ? null : JSON.parse(r.stdout).hookSpecificOutput;
};
const bash = (command) => ({ tool_name: 'Bash', cwd: SHARED, tool_input: { command } });

test('every seat meets the walls in merge-guard: a refusal says why and what to do, anything else says nothing', () => {
  const said = ask(HOOKS, 'merge-guard.mjs', bash('git pu"sh" --force'));
  assert.equal(said.permissionDecision, 'deny');
  assert.match(said.permissionDecisionReason, /^SISO safety wall \[W08\] a forced push can erase .* push normally\.$/);
  assert.match(ask(HOOKS, 'merge-guard.mjs', bash('git stash; gh pr merge 5')).permissionDecisionReason, /^merge guard: /, 'the merge check speaks first');
  for (const quiet of ['{broken', '', 'null', '"text"', { tool_name: 'Read', tool_input: { file_path: '/x' } }, bash('ls'), { tool_name: 'Bash' }]) assert.equal(ask(HOOKS, 'merge-guard.mjs', quiet), null, JSON.stringify(quiet));
});

test('W02: the house table comes from the private overlay, no overlay fences nothing, and one that cannot be read fences everything', () => inTemp((dir) => {
  const put = (text) => writeFileSync(join(dir, 'kit-hooks.json'), text);
  const say = (command, env = {}) => ask(HOOKS, 'merge-guard.mjs', bash(command), { SISO_OVERLAY: dir, CLAUDE_CONFIG_DIR: '/h/.config/claude-b', CODEX_HOME: '', ...env })?.permissionDecisionReason ?? null;
  const table = { houses: { seats: { houses: [['b', 'claude-b\\b']] }, fences: [{ house: 'a', open: ['siso'], pattern: 'A_Workspace/\\.credentials', what: "A's logins" }], wallNote: 'Ask A.' } };
  put(JSON.stringify(table));
  assert.match(say('cat ~/a_workspace/.credentials/x'), /\[W02\] a b seat may not touch A's logins\. Ask A\.$/);
  assert.equal(say('ls ~/A_Workspace/docs'), null);
  assert.equal(say('cat ~/A_Workspace/.credentials/x', { CLAUDE_CONFIG_DIR: '/h/.claude' }), null, 'a house the fence is open to');
  for (const off of ['0', 'none', 'OFF', 'false', '', join(dir, 'not-there')]) assert.equal(say('cat ~/A_Workspace/.credentials/x', { SISO_OVERLAY: off }), null, off);
  const bad = structuredClone(table), gone = structuredClone(table);
  bad.houses.fences[0].pattern = '(';
  delete gone.houses.fences[0].pattern;
  for (const broken of ['', '{"houses":', 'null', '[]', '"text"', JSON.stringify(bad), JSON.stringify(gone)]) {
    put(broken);
    assert.match(say('git status') ?? 'let through', /\[W02\].*cannot be read/, broken);
  }
  rmSync(join(dir, 'kit-hooks.json'));
  mkdirSync(join(dir, 'kit-hooks.json')); // there, and no file
  assert.match(say('ls') ?? 'let through', /cannot be read \(EISDIR\)/);
}));

test('a crash in the safety part stops no command, and loosens neither the merge check nor the model rule', () => inTemp((dir) => {
  cpSync(HOOKS, dir, { recursive: true });
  for (const broken of ["throw new Error('at the start');", "export const commandWall = () => { throw new Error('later'); };", 'export const commandWall = async () => { null.x; };', 'not javascript at all', '']) {
    writeFileSync(join(dir, 'lib/safety.mjs'), broken);
    for (const command of ['ls', 'git status', 'git push --force']) assert.equal(ask(dir, 'merge-guard.mjs', bash(command)), null, `${broken}: ${command}`);
    assert.match(ask(dir, 'merge-guard.mjs', bash('gh pr merge 5 -R o/r --squash')).permissionDecisionReason, /^merge guard: GitHub could not be read/, broken);
    const launch = (model) => ask(dir, 'model-guard.mjs', { tool_name: 'mcp__t3-code__delegate_task', tool_input: { model, providerInstanceId: 'x' } });
    assert.match(launch('claude-opus-4-7').permissionDecisionReason, /legacy model/, broken);
    assert.notEqual(launch('claude-opus-5-6')?.permissionDecision, 'deny', broken);
  }
}));
