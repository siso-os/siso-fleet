import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { test } from 'node:test';

const bin = resolve(import.meta.dirname, '..');
const offload = 'siso-remote-offload';
function fixture(t) {
  const dir = mkdtempSync(join(tmpdir(), 'wave9-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const file = path => join(dir, path);
  const write = (path, value, mode = 0o600) =>
    writeFileSync(file(path), typeof value === 'string' ? value : JSON.stringify(value), { mode });
  const read = path => readFileSync(file(path), 'utf8');
  const env = { ...process.env, HOME: dir, SISO_REMOTE_HEAVY: '1', GIT_CONFIG_NOSYSTEM: '1' };
  const git = (...args) => execFileSync('git', ['-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', ...args],
    { cwd: dir, env, encoding: 'utf8' });
  const run = (name, args, status = 0) => {
    const r = spawnSync(join(bin, name), args, { cwd: dir, env, encoding: 'utf8', timeout: 30_000 });
    assert.equal(r.status, status, String(r.error ?? '') + r.stderr + r.stdout);
    return r.stdout;
  };
  const json = (name, args = [], status) => JSON.parse(run(name, ['--json', ...args], status));
  return { dir, env, file, read, write, git, run, json };
}
test('offload classifier reuses the heavy hook and leaves interactive and narrow work local', t => {
  const { json } = fixture(t);
  for (const cmd of ['next build', 'cargo build', 'cargo test', 'tsc --noEmit', 'npm test', 'node --test', 'vitest run']) {
    assert.equal(json(offload, ['--dry-run', '--', ...cmd.split(' ')]).route, 'remote', cmd);
  }
  for (const cmd of ['git status', 'tsc --watch', 'npm test --watch=true', 'pytest one.py', 'next dev', 'cargo test -i']) {
    assert.equal(json(offload, ['--dry-run', '--', ...cmd.split(' ')]).route, 'local', cmd);
  }
});

test('SSH refusal fails open once, watch bypasses SSH, successful sync executes only in an isolated tree', t => {
  const { dir, env, git, file, write, run, read } = fixture(t);
  env.PATH = dir + ':' + env.PATH;
  git('init', '-q');
  git('remote', 'add', 'origin', 'https://example.invalid/team/demo.git');
  write('version', 'base');
  write('.gitignore', 'ssh\ncargo\nProjects/\nlog\n.env\n');
  git('add', '.');
  git('commit', '-qm', 'baseline');
  mkdirSync(file('Projects'));
  git('clone', '-q', '.', 'Projects/demo');
  write('version', 'delta');
  write('.env', 'excluded');
  write('cargo', `#!/bin/sh
echo run >> "$HOME/log"
test -f .env && echo local || echo remote
cat version
printf ' %s' "$2"
exit 9
`, 0o755);
  write('ssh', '#!/bin/sh\necho ssh >> "$HOME/log"\nexit 255\n', 0o755);
  const args = ['--host', 'acme-mac-mini', '--', 'cargo', 'build', 'arg with spaces'];
  assert.equal(run(offload, args, 9), 'local\ndelta arg with spaces');
  assert.equal(read('log'), 'ssh\nrun\n');
  run(offload, [...args, '--watch'], 9);
  assert.equal(read('log'), 'ssh\nrun\nrun\n');
  write('ssh', '#!/bin/sh\nfor last do :; done\nexec sh -c "$last"\n', 0o755);
  assert.equal(run(offload, args, 9), 'remote\ndelta arg with spaces');
  assert.equal(read('log'), 'ssh\nrun\nrun\nrun\n');
  assert.equal(read('Projects/demo/version'), 'base');
});
