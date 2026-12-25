// siso-cert-remote.test.ts: every fence of siso-cert-remote.sh, offline. No network, no GCP: --dry-run plus temp git
// fixtures, and (for the live-path fences) stub `gcloud`/`ssh`/`scp` on PATH that only append their argv to a log.
//   node --test siso-cert-remote.test.ts
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { chmodSync, mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync, mkdirSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const CLI = join(HERE, '..', 'siso-cert-remote');
const SOURCE = readFileSync(CLI, 'utf8');
/** The sandbox this run must land in: the overlay's project (the checkout's own when SISO_OVERLAY is unset), else the CLI's default. */
const PROJECT = ((): string => {
  const place = process.env.SISO_OVERLAY ?? join(HERE, '..', '..');
  if (['', '0', 'none', 'off', 'false', '/dev/null'].includes(place.toLowerCase())) return 'siso-dev-sandbox';
  const file = ['.', 'factory/overlay'].map((d) => join(place, d, 'bin-siso-cert-remote.json')).find((f) => existsSync(f));
  return (file && (JSON.parse(readFileSync(file, 'utf8')) as { project?: string }).project) || 'siso-dev-sandbox';
})();
/** The Mini's real ssh target is private, so the Mini tests name their own. */
const MINI_HOST = 'runner@ci-host';
const temps: string[] = [];
process.on('exit', () => { for (const t of temps) rmSync(t, { recursive: true, force: true }); });

function tmp(prefix: string): string {
  const d = mkdtempSync(join(tmpdir(), prefix));
  temps.push(d);
  return d;
}

function git(repo: string, ...args: string[]): string {
  const r = spawnSync('git', ['-C', repo, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false', ...args], { encoding: 'utf8' });
  assert.equal(r.status, 0, `git ${args.join(' ')}: ${r.stderr}`);
  return r.stdout.trim();
}

/** A committed repo holding `files`. */
function fixture(files: Record<string, string> = { 'README.md': 'hi\n' }): string {
  const repo = tmp('scr-repo-');
  git(repo, 'init', '-q');
  for (const [p, body] of Object.entries(files)) {
    mkdirSync(dirname(join(repo, p)), { recursive: true });
    writeFileSync(join(repo, p), body);
  }
  git(repo, 'add', '-A');
  git(repo, 'commit', '-qm', 'fixture');
  return repo;
}

/** A PATH dir with gcloud/ssh/scp stubs that log argv; GCLOUD_* env picks their answers. */
function stubs(): { bin: string; log: string } {
  const bin = tmp('scr-bin-');
  const log = join(bin, 'calls.log');
  writeFileSync(log, '');
  const gcloud = `#!/usr/bin/env bash
printf 'gcloud %s\\n' "$*" >> "${log}"
case "$*" in
  *"instances describe"*"provisioningModel"*"labels.workload"*) printf '%s\\t%s\\t%s\\n' "\${STUB_MODEL:-SPOT}" "\${STUB_WORKLOAD:-siso-cert}" "\${STUB_SA:-}" ;;
  *"instances describe"*"provisioningModel"*) echo "\${STUB_MODEL:-SPOT}" ;;
  *"instances describe"*"labels.workload"*) echo "\${STUB_WORKLOAD:-siso-cert}" ;;
  *"instances describe"*"serviceAccounts"*) echo "\${STUB_SA:-}" ;;
  *"instances list"*) [ -n "\${STUB_LIST:-}" ] && printf '%s\\n' "$STUB_LIST" ;;
  *"compute ssh"*"job.sh"*) exit "\${STUB_JOB_RC:-0}" ;;
  *"config get-value"*) echo "" ;;
esac
exit 0
`;
  for (const [name, body] of [['gcloud', gcloud], ['ssh', `#!/usr/bin/env bash\nprintf 'ssh %s\\n' "$*" >> "${log}"\nexit 0\n`], ['scp', `#!/usr/bin/env bash\nprintf 'scp %s\\n' "$*" >> "${log}"\nexit 0\n`]] as const) {
    writeFileSync(join(bin, name), body);
    chmodSync(join(bin, name), 0o755);
  }
  return { bin, log };
}

function cli(args: string[], env: Record<string, string> = {}) {
  const r = spawnSync('bash', [CLI, ...args], {
    encoding: 'utf8',
    env: { ...process.env, SISO_LAPTOP_GUARD: '', ...env },
    timeout: 60_000,
  });
  return { code: r.status, out: r.stdout ?? '', err: r.stderr ?? '', all: `${r.stdout ?? ''}${r.stderr ?? ''}` };
}

test('dry-run certify emits the Spot, no-SA, hard-cap, labelled create and the delete cleanup', () => {
  const repo = fixture();
  const r = cli(['certify', '--repo', repo, '--version', '2.7.0', '--lane', 'rel-27', '--dry-run']);
  assert.equal(r.code, 0, r.all);
  const create = r.out.split('\n').find((l) => l.includes('gcloud compute instances create'));
  assert.ok(create, r.out);
  for (const flag of ['--provisioning-model=SPOT', '--instance-termination-action=DELETE', '--max-run-duration=3600s',
    '--no-service-account', '--no-scopes', '--machine-type=c4d-standard-16', `--project=${PROJECT}`,
    '--zone=europe-west4-a', '--image-family=siso-cert', `--labels=purpose=${PROJECT},workload=siso-cert,lane=rel-27`]) {
    assert.ok(create.includes(flag), `create lacks ${flag}: ${create}`);
  }
  assert.match(r.out, new RegExp(`gcloud compute instances delete siso-cert-rel-27-[0-9a-f]{8} --project=${PROJECT} --zone=europe-west4-a --delete-disks=all --quiet`));
  // the delete is the last gcloud call: cleanup runs after everything else
  const gcloudLines = r.out.split('\n').filter((l) => l.includes(' gcloud '));
  assert.match(gcloudLines.at(-1) ?? '', /instances delete/);
  // only the two receipts come back
  const back = r.out.split('\n').filter((l) => /gcloud compute scp siso-cert-/.test(l));
  assert.equal(back.length, 2, r.out);
  assert.ok(back[0]?.endsWith(`${repo}/docs/flywheel/RUN-2.7.0.json --project=${PROJECT} --zone=europe-west4-a`));
  assert.ok(back[1]?.includes(`${repo}/.siso/cert-summary-2.7.0.json`));
  // dry-run leaves no temp ref behind
  assert.equal(git(repo, 'for-each-ref', 'refs/siso-cert'), '');
});

test('the project comes from the overlay, as a folder or a checkout; without one it is the public default', () => {
  const repo = fixture();
  const folder = tmp('scr-overlay-');
  const checkout = tmp('scr-checkout-');
  mkdirSync(join(checkout, 'factory/overlay'), { recursive: true });
  writeFileSync(join(folder, 'bin-siso-cert-remote.json'), '{"project": "acme-dev-sandbox"}');
  writeFileSync(join(checkout, 'factory/overlay/bin-siso-cert-remote.json'), '{"project": "client-dev-sandbox"}');
  for (const [overlay, project] of [[folder, 'acme-dev-sandbox'], [checkout, 'client-dev-sandbox'], ['0', 'siso-dev-sandbox'], ['', 'siso-dev-sandbox']] as const) {
    const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--dry-run'], { SISO_OVERLAY: overlay });
    assert.equal(r.code, 0, r.all);
    const create = r.out.split('\n').find((l) => l.includes('gcloud compute instances create')) ?? '';
    assert.ok(create.includes(`--project=${project} `) && create.includes(`--labels=purpose=${project},`), `overlay ${overlay}: ${create}`);
  }
});

test('--size maps to the machine type and parallelism', () => {
  const repo = fixture();
  const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--size', '16g', '--dry-run']);
  assert.equal(r.code, 0, r.all);
  assert.match(r.out, /--machine-type=c4d-standard-4/);
  assert.match(r.out, / 1\.0\.0 4 linux'/);
});

test('the source installs one unconditional trap cleanup EXIT INT TERM before creating the VM', () => {
  const trapAt = SOURCE.indexOf('trap cleanup EXIT INT TERM');
  const createAt = SOURCE.indexOf('run gcloud compute instances create');
  assert.ok(trapAt > 0 && createAt > trapAt, 'trap must precede create');
  assert.match(SOURCE, /gcloud compute instances delete "\$NAME" --project="\$PROJECT" --zone="\$ZONE" --delete-disks=all --quiet/);
});

for (const project of ['acme-prod', 'my-live-proj', 'ACME-PROD-1x']) {
  test(`refuses --project ${project} (exit 2)`, () => {
    const repo = fixture();
    const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--project', project, '--dry-run']);
    assert.equal(r.code, 2, r.all);
    assert.doesNotMatch(r.out, /instances create/);
  });
}

const BAD: Array<[string, string[]]> = [
  ['--lane with uppercase', ['--lane', 'Bad_Lane']],
  ['--lane with shell', ['--lane', 'x;rm']],
  ['--lane too long', ['--lane', 'a'.repeat(31)]],
  ['--version not semver', ['--version', '1.2']],
  ['--version injection', ['--version', '1.2.3;id']],
  ['--size unknown', ['--size', '128g']],
  ['--zone malformed', ['--zone', 'europe west2']],
  ['--target unknown', ['--target', 'laptop']],
  ['unknown flag', ['--yolo']],
  ['--ref option-like', ['--ref', '--upload-pack=x']],
  ['missing value', ['--lane']],
];
for (const [label, extra] of BAD) {
  test(`refuses ${label} (exit 2)`, () => {
    const repo = fixture();
    const base = ['certify', '--repo', repo, '--version', '1.0.0', '--dry-run'];
    const r = cli([...base, ...extra]);
    assert.equal(r.code, 2, `${label}: ${r.all}`);
    assert.doesNotMatch(r.out, /instances create/);
  });
}

test('refuses a missing --version, a missing --repo and an unknown command (exit 2)', () => {
  const repo = fixture();
  assert.equal(cli(['certify', '--repo', repo, '--dry-run']).code, 2);
  assert.equal(cli(['certify', '--version', '1.0.0', '--dry-run']).code, 2);
  assert.equal(cli(['frobnicate']).code, 2);
  assert.equal(cli(['certify', '--repo', tmp('scr-nogit-'), '--version', '1.0.0', '--dry-run']).code, 2);
});

for (const secret of ['.env', 'secret.pem', 'deploy/tls.key', 'certs/client.p12', '.credentials/gcp.json', 'app/.env.production']) {
  test(`refuses a commit that tracks ${secret} (exit 2)`, () => {
    const repo = fixture({ 'README.md': 'x\n', [secret]: 'not-a-real-secret\n' });
    const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--dry-run']);
    assert.equal(r.code, 2, r.all);
    assert.match(r.err, /secret-shaped/);
    assert.ok(r.err.includes(secret), r.err);
    assert.doesNotMatch(r.out, /instances create|bundle create/);
  });
}

test('allows .env.example (a template, not a secret)', () => {
  const repo = fixture({ '.env.example': 'KEY=\n' });
  assert.equal(cli(['certify', '--repo', repo, '--version', '1.0.0', '--dry-run']).code, 0);
});

test('refuses a dirty working tree, but accepts --ref to a committed sha', () => {
  const repo = fixture();
  writeFileSync(join(repo, 'README.md'), 'edited\n');
  const dirty = cli(['certify', '--repo', repo, '--version', '1.0.0', '--dry-run']);
  assert.equal(dirty.code, 2, dirty.all);
  assert.match(dirty.err, /uncommitted/);
  const sha = git(repo, 'rev-parse', 'HEAD');
  const pinned = cli(['certify', '--repo', repo, '--version', '1.0.0', '--ref', sha, '--dry-run']);
  assert.equal(pinned.code, 0, pinned.all);
  assert.ok(pinned.out.includes(sha), pinned.out);
  assert.equal(cli(['certify', '--repo', repo, '--version', '1.0.0', '--ref', 'nope-not-a-ref', '--dry-run']).code, 2);
});

test('refuses certify --target mini and explains Linux parity needs gcp-spot (exit 2)', () => {
  const repo = fixture();
  const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--target', 'mini', '--dry-run']);
  assert.equal(r.code, 2, r.all);
  assert.match(r.err, /Linux parity/);
  assert.match(r.err, /bwrap/);
  assert.match(r.err, /--target gcp-spot/);
  assert.doesNotMatch(r.out, /ssh|gcloud/);
});

test('test --target mini --dry-run prints a clean ssh USER@HOST command and no gcloud', () => {
  const repo = fixture();
  const r = cli(['test', '--repo', repo, '--target', 'mini', '--lane', 'fast', '--dry-run', '--', 'npm', 'run', 'test:node'], { SISO_CERT_MINI_HOST: MINI_HOST });
  assert.equal(r.code, 0, r.all);
  const sshLines = r.out.split('\n').filter((l) => l.startsWith('[dry-run] ssh '));
  assert.equal(sshLines.length, 2, r.out);
  for (const l of sshLines) assert.match(l, /^\[dry-run\] ssh -T -n -o BatchMode=yes runner@ci-host '/);
  assert.match(sshLines[1] ?? '', /^\[dry-run\] ssh -T -n -o BatchMode=yes runner@ci-host 'export GIT_PAGER=cat PAGER=cat LESS=-FRX; .*job\.sh test .* - 8 mac npm run test:node'$/);
  assert.match(r.out, /\[dry-run\] scp -q .*repo\.bundle .*job\.sh runner@ci-host:SISO_Workspace\/_data\/scratch\/siso-cert-remote\/runs\/fast-/);
  assert.doesNotMatch(r.out, /gcloud/);
});

test('test --target gcp-spot needs a command and runs it on a Spot VM that is deleted', () => {
  const repo = fixture();
  assert.equal(cli(['test', '--repo', repo, '--dry-run']).code, 2);
  const r = cli(['test', '--repo', repo, '--lane', 'heavy', '--dry-run', '--', 'npm', 'run', 'test:cold']);
  assert.equal(r.code, 0, r.all);
  assert.match(r.out, /--provisioning-model=SPOT/);
  assert.match(r.out, /job\.sh test siso-cert\/repo\.bundle [0-9a-f]{40} [0-9a-f]{40} - 16 linux npm run test:cold'/);
  assert.match(r.out, /instances delete siso-cert-heavy-/);
});

test('destroy lists and checks only labels.workload=siso-cert (VMs of another workload cannot match)', () => {
  const r = cli(['destroy', '--lane', 'rel-27', '--dry-run']);
  assert.equal(r.code, 0, r.all);
  assert.match(r.out, /'--filter=labels\.workload=siso-cert AND labels\.lane=rel-27'/);
  assert.match(SOURCE, /if \[ "\$wl" != siso-cert \]; then die 3 "refusing to delete/);
  assert.equal(cli(['destroy', '--dry-run']).code, 2);
  assert.equal(cli(['destroy', '--lane', 'x', '--project', 'acme-live', '--dry-run']).code, 2);
});

test('destroy refuses a listed VM whose workload label is not siso-cert and deletes nothing (stub gcloud)', () => {
  const { bin, log } = stubs();
  const r = cli(['destroy', '--lane', 'rel-27'], { PATH: `${bin}:${process.env.PATH}`, STUB_LIST: 'acme-v3-web europe-west2-b', STUB_WORKLOAD: 'acme-v3' });
  assert.equal(r.code, 3, r.all);
  assert.match(r.err, /refusing to delete acme-v3-web/);
  assert.doesNotMatch(readFileSync(log, 'utf8'), /instances delete/);
});

test('destroy deletes a matching siso-cert VM (stub gcloud)', () => {
  const { bin, log } = stubs();
  const r = cli(['destroy', '--lane', 'rel-27'], { PATH: `${bin}:${process.env.PATH}`, STUB_LIST: 'siso-cert-rel-27-abcdef12 europe-west2-b' });
  assert.equal(r.code, 0, r.all);
  assert.ok(readFileSync(log, 'utf8').includes(`instances delete siso-cert-rel-27-abcdef12 --project=${PROJECT} --zone=europe-west2-b --delete-disks=all --quiet`));
});

test('live path: a VM that drifts from SPOT is deleted at once (exit 3, stub gcloud)', () => {
  const { bin, log } = stubs();
  const repo = fixture();
  const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--lane', 'drift'], { PATH: `${bin}:${process.env.PATH}`, STUB_MODEL: 'STANDARD' });
  assert.equal(r.code, 3, r.all);
  const calls = readFileSync(log, 'utf8');
  assert.match(calls, /instances delete siso-cert-drift-[0-9a-f]{8} .*--delete-disks=all --quiet/);
  assert.doesNotMatch(calls, /job\.sh/);
  assert.equal(git(repo, 'for-each-ref', 'refs/siso-cert'), '', 'temp bundle ref removed');
});

test('live path: a VM with a service account or the wrong label is deleted (exit 3, stub gcloud)', () => {
  for (const env of [{ STUB_SA: 'x@example.com' }, { STUB_WORKLOAD: 'acme-v3' }]) {
    const { bin, log } = stubs();
    const r = cli(['certify', '--repo', fixture(), '--version', '1.0.0'], { PATH: `${bin}:${process.env.PATH}`, ...env });
    assert.equal(r.code, 3, r.all);
    assert.match(readFileSync(log, 'utf8'), /instances delete/);
  }
});

test('live path: a failing remote job keeps its exit code and the VM is still deleted (stub gcloud)', () => {
  const { bin, log } = stubs();
  const repo = fixture();
  const r = cli(['certify', '--repo', repo, '--version', '1.0.0', '--lane', 'boom'], { PATH: `${bin}:${process.env.PATH}`, STUB_JOB_RC: '7' });
  assert.equal(r.code, 7, r.all);
  const calls = readFileSync(log, 'utf8').trim().split('\n');
  assert.match(calls.at(-1) ?? '', /^gcloud compute instances delete siso-cert-boom-/);
  assert.ok(calls.some((c) => /compute ssh .*tar -C ~\/siso-cert -xf -/.test(c)), 'bundle and job were shipped');
  assert.equal(git(repo, 'for-each-ref', 'refs/siso-cert'), '');
});

test('live path: a passing run deletes the VM and exits 0 (stub gcloud)', () => {
  const { bin, log } = stubs();
  const r = cli(['certify', '--repo', fixture(), '--version', '1.0.0'], { PATH: `${bin}:${process.env.PATH}` });
  assert.equal(r.code, 0, r.all);
  assert.match(readFileSync(log, 'utf8').trim().split('\n').at(-1) ?? '', /instances delete/);
});

test('the shipped bundle holds exactly the committed tree (git bundle round trip)', () => {
  const repo = fixture({ 'a.txt': 'a\n', 'src/b.ts': 'export {}\n' });
  const sha = git(repo, 'rev-parse', 'HEAD');
  const tree = git(repo, 'rev-parse', 'HEAD^{tree}');
  git(repo, 'update-ref', 'refs/siso-cert/t', sha);
  const out = tmp('scr-bundle-');
  git(repo, 'bundle', 'create', join(out, 'r.bundle'), 'refs/siso-cert/t');
  git(repo, 'update-ref', '-d', 'refs/siso-cert/t');
  const clone = join(out, 'c');
  // exactly what the remote job does
  git(out, 'init', '-q', clone);
  git(clone, 'fetch', '-q', join(out, 'r.bundle'), '+refs/*:refs/bundle/*');
  git(clone, 'checkout', '-q', sha);
  assert.ok(cli(['job-script']).out.includes("git fetch -q \"$bundle\" '+refs/*:refs/bundle/*'"));
  assert.equal(git(clone, 'rev-parse', 'HEAD^{tree}'), tree);
});

test('the remote job pins verify.yml tools by sha256 and runs every producer and gate', () => {
  const r = cli(['job-script']);
  assert.equal(r.code, 0);
  for (const pin of ['551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb', 'gitleaks_8.30.1_linux_x64',
    '8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8', 'actionlint_1.7.12_linux_amd64',
    'kamal-proxy@v0.10.4', 'wrangler@4.158.0', 'postgres@sha256:e742a2668255221388004f3a42b6150a2103f5054ab3a4a93ae9e4f01e551c35',
    'postgres:18-bookworm', 'bubblewrap', 'restic', 'python3-yaml', 'shellcheck', 'gcc', 'sha256sum -c -']) {
    assert.ok(r.out.includes(pin), `job lacks ${pin}`);
  }
  for (const step of ['step_bg audit ', 'step_bg every-test-runs ', '--runs 2000', '--k 3', '--concurrency=$pk_conc', '--runs 3',
    'SISO_TIME_SCALE=2', 'step_bg mutants ', '--jobs "$half"', 'docs/flywheel/RUN-$version.json', 'step flywheel-fresh ',
    'step bench ', 'siso-vault.ts check', 'siso-grade.ts --repo . --json', 'HEAD^{tree}']) {
    assert.ok(r.out.includes(step), `job lacks ${step}`);
  }
  assert.doesNotMatch(r.out, /npm run verify -- /, 'verify runs unfiltered');
  assert.match(r.out, /siso-check\.ts --push --no-cache --runs 3/, 'push check runs unfiltered 3x');
});

test('shellcheck: 0 findings on the CLI and on the remote job script', () => {
  const sc = spawnSync('shellcheck', [CLI], { encoding: 'utf8' });
  assert.equal(sc.error, undefined, 'shellcheck must be installed');
  assert.equal(sc.status, 0, sc.stdout);
  const job = cli(['job-script']).out;
  const jsc = spawnSync('shellcheck', ['-s', 'bash', '-'], { input: job, encoding: 'utf8' });
  assert.equal(jsc.status, 0, jsc.stdout);
});

test('zero secrets: no key material, tokens or private keys in the CLI or this suite', () => {
  const self = readFileSync(fileURLToPath(import.meta.url), 'utf8');
  for (const text of [SOURCE, self]) {
    assert.doesNotMatch(text, /-----BEGIN [A-Z ]*PRIVATE KEY-----|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{36}|ya29\.[A-Za-z0-9_-]{20}|AIza[0-9A-Za-z_-]{35}/);
  }
  assert.ok(!existsSync(join(HERE, '.env')));
});

test('doctor reports the laptop guard state', () => {
  const { bin } = stubs();
  const off = cli(['doctor'], { PATH: `${bin}:${process.env.PATH}` });
  assert.match(off.out, /SISO_LAPTOP_GUARD is not set/);
  const on = cli(['doctor'], { PATH: `${bin}:${process.env.PATH}`, SISO_LAPTOP_GUARD: '1', SISO_TEST_MAX_CONCURRENCY: '2', SISO_CERT_MINI_HOST: MINI_HOST });
  assert.match(on.out, /ok {4}SISO_LAPTOP_GUARD=1 .*max concurrency 2/);
  assert.match(on.out, /ok {4}ssh runner@ci-host/);
});

test('the remote job itself: clones the bundle offline, checks the tree, keeps the command exit code, writes a summary', () => {
  const repo = fixture({ 'a.txt': 'a\n' });
  const sha = git(repo, 'rev-parse', 'HEAD');
  const tree = git(repo, 'rev-parse', 'HEAD^{tree}');
  const home = tmp('scr-job-');
  git(repo, 'update-ref', 'refs/siso-cert/t', sha);
  git(repo, 'bundle', 'create', join(home, 'repo.bundle'), 'refs/siso-cert/t');
  git(repo, 'update-ref', '-d', 'refs/siso-cert/t');
  writeFileSync(join(home, 'job.sh'), cli(['job-script']).out);
  const job = (t: string, cmd: string) => spawnSync('bash', [join(home, 'job.sh'), 'test', join(home, 'repo.bundle'), sha, t, '-', '2', 'mac', cmd], { encoding: 'utf8', cwd: home });
  const ok = job(tree, 'test "$(cat a.txt)" = a');
  assert.equal(ok.status, 0, ok.stdout + ok.stderr);
  const summary = JSON.parse(readFileSync(join(home, 'cert-summary--.json'), 'utf8'));
  assert.equal(summary.ok, true);
  assert.equal(summary.tree, tree);
  assert.deepEqual(summary.steps.map((s: { name: string }) => s.name), ['test']);
  assert.ok(!existsSync(join(home, 'work')), 'the clone is removed');
  // Both remote launchers pass the job directory relative to the login directory.
  const run = 'nested/run dir';
  mkdirSync(join(home, run), { recursive: true });
  writeFileSync(join(home, run, 'repo.bundle'), readFileSync(join(home, 'repo.bundle')));
  const relative = spawnSync('bash', ['job.sh', 'test', join(run, 'repo.bundle'), sha, tree, '-', '2', 'mac',
    'test "$(cat a.txt)" = a'], { encoding: 'utf8', cwd: home });
  assert.equal(relative.status, 0, relative.stdout + relative.stderr);
  assert.equal(JSON.parse(readFileSync(join(home, run, 'cert-summary--.json'), 'utf8')).tree, tree);
  assert.ok(!existsSync(join(home, run, 'work')));
  const bad = job(tree, 'exit 5');
  assert.equal(bad.status, 1, 'a failing step fails the job');
  assert.match(bad.stdout, /=== test: exit 5/);
  const drift = job('0'.repeat(40), 'true');
  assert.equal(drift.status, 3, 'a tree that does not match the bundle is refused');
});
