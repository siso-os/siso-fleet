import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { overlay } from '../hooks/lib/overlay.mjs';

const root = resolve(import.meta.dirname, '..');
const repoRoot = resolve(root, '..', '..');
const realTools = join(repoRoot, 'tools');

function run(relativePath, payload, args = [], environment = {}) {
  const env = { ...process.env };
  delete env.T3CODE_THREAD_ID;
  delete env.ANTIGRAVITY_CONVERSATION_ID;
  delete env.SISO_T3_DB;
  delete env.SISO_ALLOW_MULTI_WRITER;
  return spawnSync(process.execPath, [join(root, relativePath), ...args], {
    input: typeof payload === 'string' ? payload : JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...env, ...environment },
  });
}

function makeTempGitRepo(remoteUrl) {
  const dir = mkdtempSync(join(tmpdir(), 'siso-watch-guard-'));
  execFileSync('git', ['init', '-q'], { cwd: dir });
  execFileSync('git', ['remote', 'add', 'origin', remoteUrl], { cwd: dir });
  return dir;
}

function makeFakeT3Db({ threads = [], runs = [], providerThreads = [] }) {
  const dir = mkdtempSync(join(tmpdir(), 'siso-t3-db-'));
  const dbPath = join(dir, 't3.sqlite');
  const stmts = [
    'CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT PRIMARY KEY, project_id TEXT, title TEXT, deleted_at TEXT, archived_at TEXT, payload_json TEXT);',
    'CREATE TABLE orchestration_v2_projection_runs (run_id TEXT PRIMARY KEY, thread_id TEXT, status TEXT);',
    'CREATE TABLE orchestration_v2_projection_provider_threads (id TEXT PRIMARY KEY, thread_id TEXT, payload_json TEXT);',
  ];
  const q = (v) => (v === null || v === undefined ? 'NULL' : `'${String(v).replace(/'/g, "''")}'`);
  for (const t of threads) {
    stmts.push(`INSERT INTO orchestration_v2_projection_threads VALUES (${q(t.id)}, ${q(t.projectId)}, ${q(t.title)}, ${q(t.deletedAt ?? null)}, ${q(t.archivedAt ?? null)}, ${q(JSON.stringify(t.payload || {}))});`);
  }
  for (const r of runs) {
    stmts.push(`INSERT INTO orchestration_v2_projection_runs VALUES (${q(r.id)}, ${q(r.threadId)}, ${q(r.status)});`);
  }
  for (const pt of providerThreads) {
    stmts.push(`INSERT INTO orchestration_v2_projection_provider_threads VALUES (${q(pt.id)}, ${q(pt.threadId)}, ${q(JSON.stringify(pt.payload || {}))});`);
  }
  execFileSync('sqlite3', [dbPath, stmts.join('\n')]);
  return { dir, dbPath };
}

test('hooks.manifest.json registers watch-guard and model-guard across target hosts', () => {
  const manifest = JSON.parse(readFileSync(join(root, 'hooks.manifest.json'), 'utf8'));
  const ids = new Set(manifest.hooks.map((h) => h.id));
  assert.ok(ids.has('watch-guard'));
  for (const profileName of ['claude', 'codex', 'antigravity']) {
    const pre = manifest.profiles[profileName].events.PreToolUse.map((e) => e.hook);
    assert.ok(pre.includes('watch-guard'), `${profileName} missing watch-guard`);
  }
  assert.ok(manifest.profiles.antigravity.events.PreToolUse.some((e) => e.hook === 'model-guard'));
});

test('watch-guard blocks watch_pull_request and gh watch forms on auto-landed repos, never blocks safe commands', () => {
  const autoRepos = [
    'sisodias/siso-omarchy',
    'sisodias/siso',
    'siso-os/siso-ecosystem',
  ];
  for (const repo of autoRepos) {
    const res = run('hooks/watch-guard.mjs', {
      tool_name: 'mcp__t3-code__watch_pull_request',
      tool_input: { url: `https://github.com/${repo}/pull/123` },
    });
    assert.equal(res.status, 0);
    const out = JSON.parse(res.stdout).hookSpecificOutput;
    assert.equal(out.permissionDecision, 'deny', repo);
    assert.match(out.permissionDecisionReason, /omarchy-land|auto-land|bin\/land|--auto --squash/);
    // merge-guard refuses a hand merge there, so this guard may not send anybody to one (25 Dec 2026)
    if (/siso-omarchy/.test(out.permissionDecisionReason)) assert.doesNotMatch(out.permissionDecisionReason, /gh pr merge/);
  }

  // Deferred tool_call wrapper on Antigravity
  const deferred = run('hooks/watch-guard.mjs', {
    toolCall: {
      name: 'mcp_t3-code_a7dd9d11_tool_call',
      args: { name: 'watch_pull_request', arguments: { repository: 'sisodias/siso-omarchy', number: 605 } },
    },
  }, ['--agy']);
  assert.equal(JSON.parse(deferred.stdout).decision, 'deny');

  // Tricky gh watch forms (flags before subcommand, github.com/ prefix, chained after external repo)
  for (const cmd of [
    'gh pr checks 150 -R siso-os/siso-ecosystem --watch',
    'gh -R sisodias/siso pr checks 1 --watch',
    'gh -R github.com/sisodias/siso run watch 5',
    'gh pr view -R vercel/next.js 1 && gh pr checks 5 -R sisodias/siso --watch',
    `acp-mcp-call watch_pull_request '{"url":"https://github.com/sisodias/siso/pull/9"}'`,
  ]) {
    const res = run('hooks/watch-guard.mjs', { tool_name: 'Bash', tool_input: { command: cmd } });
    assert.equal(JSON.parse(res.stdout).hookSpecificOutput.permissionDecision, 'deny', cmd);
  }

  // Fallback to git origin when URL/repo omitted
  const autoDir = makeTempGitRepo('git@github.com:sisodias/siso-omarchy.git');
  const fromCwd = run('hooks/watch-guard.mjs', {
    tool_name: 'watch_pull_request',
    tool_input: { number: 608 },
    cwd: autoDir,
  });
  assert.equal(JSON.parse(fromCwd.stdout).hookSpecificOutput.permissionDecision, 'deny');

  // Harmless commands and external repos must NEVER be blocked
  for (const payload of [
    { tool_name: 'mcp__t3-code__watch_pull_request', tool_input: { url: 'https://github.com/acme/siso-tools/pull/9' }, cwd: autoDir },
    { tool_name: 'mcp__t3-code__watch_pull_request', tool_input: { url: 'https://github.com/vercel/next.js/pull/42' }, cwd: autoDir },
    { tool_name: 'Bash', tool_input: { command: 'gh pr merge 608 -R sisodias/siso-omarchy --auto --squash' }, cwd: autoDir },
    { tool_name: 'Bash', tool_input: { command: "rg 'gh run watch'" }, cwd: autoDir },
    { tool_name: 'Bash', tool_input: { command: 'git commit -m "block gh run watch on auto-landed repos"' }, cwd: autoDir },
    { tool_name: 'Bash', tool_input: { command: 'gh pr checks 1 --watch=false -R sisodias/siso' }, cwd: autoDir },
  ]) {
    const res = run('hooks/watch-guard.mjs', payload);
    assert.equal(res.stdout, '', JSON.stringify(payload));
  }
});

test('watch-guard: a partner repo is auto-landed only where the private overlay says so, with its own way to land', () => {
  const watch = (repository, SISO_OVERLAY) => {
    const { stdout } = run('hooks/watch-guard.mjs', { tool_name: 'mcp__t3-code__watch_pull_request', tool_input: { repository, number: 9 } }, [], SISO_OVERLAY === undefined ? {} : { SISO_OVERLAY });
    return stdout ? JSON.parse(stdout).hookSpecificOutput.permissionDecisionReason : null;
  };
  const dir = mkdtempSync(join(tmpdir(), 'siso-overlay-'));
  writeFileSync(join(dir, 'kit-hooks.json'), JSON.stringify({ auto_landed: { 'acme/shop': 'let bin/shop-land do it' } }));
  assert.equal(watch('Acme/Shop', '0'), null);
  assert.match(watch('Acme/Shop', dir), /auto-landed repo acme\/shop\. .*let bin\/shop-land do it\.$/);
  assert.match(watch('shop', dir), /bin\/shop-land/, 'the bare name');
  assert.equal(watch('acme/shop-two', dir), null);
  assert.match(watch('sisodias/siso', dir), /bin\/land/, 'our own repos stay');
  writeFileSync(join(dir, 'kit-hooks.json'), '{"auto_landed":');
  assert.match(watch('acme/shop', dir), /overlay .* is not a JSON object/, 'an overlay that cannot be read lets no watch through');
  for (const [repo, blocked] of overlay('kit-hooks-cases').watch ?? []) assert.equal(watch(repo) !== null, blocked, repo);
});

test('model-guard enforces scout tiering + shared-checkout writer cap while allowing worktrees, remote launches, Helium batches, and Antigravity', () => {
  const env = { SISO_MODEL_RULE_TOOLS: realTools };

  // Good scouts pass; heavy model / high effort on scout denied (incl. Bash acp-mcp-call & Antigravity --agy)
  assert.equal(run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'research', task: 'read', target: { providerInstanceId: 'antigravityTwo', model: 'gemini-helium', options: { thought_level: 'medium' } } },
  }, [], env).stdout, '');

  // Sonnet 5.5 may read on a Google login, whose allowance is its own; on a Claude login, or as Opus, it may not
  const scoutOn = (providerInstanceId, model, thought_level = 'medium') => run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'research', task: 'read', target: { providerInstanceId, model, options: { thought_level } } },
  }, [], env).stdout;
  assert.equal(scoutOn('antigravity', 'claude-sonnet-5-5'), '');
  assert.equal(scoutOn('antigravityTwo', 'claude-sonnet-5-5'), '');
  assert.match(scoutOn('sisoHubClaude', 'claude-sonnet-5-5'), /siso access plans/);
  assert.match(scoutOn('antigravity', 'claude-opus-5-5'), /"deny"/);
  assert.match(scoutOn('antigravity', 'claude-sonnet-5-5', 'high'), /medium or low effort/);

  const heavyScoutAcp = run('hooks/model-guard.mjs', {
    tool_name: 'Bash',
    tool_input: { command: `acp-mcp-call delegate_task '{"role":"research","task":"read","target":{"model":"claude-opus-5-6"}}'` },
  }, [], env);
  assert.equal(JSON.parse(heavyScoutAcp.stdout).hookSpecificOutput.permissionDecision, 'deny');

  const heavyScoutAgy = run('hooks/model-guard.mjs', {
    toolCall: { name: 'mcp_t3-code_a7dd9d11_delegate_task', args: { role: 'research', task: 'read', target: { model: 'claude-opus-5-6' } } },
  }, ['--agy'], env);
  assert.equal(JSON.parse(heavyScoutAgy.stdout).decision, 'deny');

  // Non-launch tool_call on Antigravity passes cleanly as {}
  const nonLaunchAgy = run('hooks/model-guard.mjs', {
    toolCall: { name: 'mcp_t3-code_a7dd9d11_tool_call', args: { name: 't3_thread_list', arguments: {} } },
  }, ['--agy'], env);
  assert.equal(nonLaunchAgy.stdout, '{}');

  // Two Helium threads via create_threads (no role field) are NOT blocked by writer cap
  const twoScouts = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__create_threads',
    tool_input: {
      threads: [
        { projectId: 'proj-siso', title: 'Scout A', target: { model: 'gemini-helium' } },
        { projectId: 'proj-siso', title: 'Review B', target: { model: 'gemini-helium' } },
      ],
    },
  }, [], env);
  assert.equal(twoScouts.stdout, '');

  // Two non-worktree Opus writers in the same project ARE blocked; with workspaceStrategy worktree ALLOWED
  const twoWriters = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__create_threads',
    tool_input: {
      threads: [
        { projectId: 'proj-siso', target: { model: 'claude-opus-5-6' } },
        { projectId: 'proj-siso', target: { model: 'claude-opus-5-6' } },
      ],
    },
  }, [], env);
  assert.equal(JSON.parse(twoWriters.stdout).hookSpecificOutput.permissionDecision, 'deny');

  const twoWorktreeWriters = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__create_threads',
    tool_input: {
      threads: [
        { projectId: 'proj-siso', workspaceStrategy: { type: 'worktree' }, target: { model: 'claude-opus-5-6' } },
        { projectId: 'proj-siso', workspaceStrategy: { type: 'worktree' }, target: { model: 'claude-opus-5-6' } },
      ],
    },
  }, [], env);
  assert.equal(twoWorktreeWriters.stdout, '');

  // Live SQLite: standing leads in DIFFERENT worktrees do NOT block each other; same-checkout writer DOES block unless worktree/remote/waived
  const { dbPath } = makeFakeT3Db({
    threads: [
      { id: 'shop-lead-1', projectId: 'proj-shop', title: '1 · Orders', payload: { worktreePath: '/wt/orders', modelSelection: { model: 'claude-opus-5-6' } } },
      { id: 'shop-lead-2', projectId: 'proj-shop', title: '2 · Shop app', payload: { worktreePath: '/wt/app', modelSelection: { model: 'claude-opus-5-6' } } },
      { id: 'same-wt-writer', projectId: 'proj-shop', title: 'Implement fix', payload: { worktreePath: '/wt/orders', modelSelection: { model: 'claude-opus-5-6' } } },
    ],
    runs: [
      { id: 'r1', threadId: 'shop-lead-1', status: 'running' },
      { id: 'r2', threadId: 'shop-lead-2', status: 'running' },
      { id: 'r3', threadId: 'same-wt-writer', status: 'waiting' },
    ],
  });

  // Same-checkout shared delegate is blocked (sees same-wt-writer in /wt/orders, even with status=waiting)
  const blocked = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'implementation', isolation: 'shared', task: 'edit', target: { model: 'claude-opus-5-6' } },
  }, [], { ...env, SISO_T3_DB: dbPath, T3CODE_THREAD_ID: 'shop-lead-1' });
  assert.equal(JSON.parse(blocked.stdout).hookSpecificOutput.permissionDecision, 'deny');
  assert.match(JSON.parse(blocked.stdout).hookSpecificOutput.permissionDecisionReason, /Implement fix/);

  // Worktree isolation delegate is ALLOWED even when same-wt-writer is running
  const wtAllowed = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'implementation', isolation: 'worktree', task: 'edit', target: { model: 'claude-opus-5-6' } },
  }, [], { ...env, SISO_T3_DB: dbPath, T3CODE_THREAD_ID: 'shop-lead-1' });
  assert.equal(wtAllowed.stdout, '');

  // Lead in /wt/app is NOT blocked by /wt/orders writers
  const otherWtLead = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'implementation', isolation: 'shared', task: 'edit app', target: { model: 'claude-opus-5-6' } },
  }, [], { ...env, SISO_T3_DB: dbPath, T3CODE_THREAD_ID: 'shop-lead-2' });
  assert.equal(otherWtLead.stdout, '');

  // Replacement thread launch (t3_thread_launch) is ALLOWED
  const replaceAllowed = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__t3_thread_launch',
    tool_input: { title: 'Fresh lead', modelSelection: { model: 'claude-opus-5-6' } },
  }, [], { ...env, SISO_T3_DB: dbPath, T3CODE_THREAD_ID: 'shop-lead-1' });
  assert.equal(replaceAllowed.stdout, '');

  // Remote launch is ALLOWED
  const remoteAllowed = run('hooks/model-guard.mjs', {
    tool_name: 'mcp__t3-code__delegate_task',
    tool_input: { role: 'implementation', task: 'edit', target: { environmentId: 'remote-env-1', model: 'claude-opus-5-6' } },
  }, [], { ...env, SISO_T3_DB: dbPath, T3CODE_THREAD_ID: 'shop-lead-1' });
  assert.equal(remoteAllowed.stdout, '');
});
