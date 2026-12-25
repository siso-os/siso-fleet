#!/usr/bin/env node
// Writes hooks/lib/shell-normalize.mjs from Bedrock's .agents/hooks/shell-normalize.ts, the one place that reads a command
// the way the shell does. Usage: sync-shell-reader.mjs <bedrock checkout> <git ref> <hooks folder>. Never edit the output.
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { writeFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { join } from 'node:path';

const [repo, ref, hooks] = process.argv.slice(2);
if (!hooks) {
  console.error('usage: sync-shell-reader.mjs <bedrock checkout> <git ref> <hooks folder>');
  process.exit(2);
}
const FILE = '.agents/hooks/shell-normalize.ts';
const git = (...args) => execFileSync('git', ['-C', repo, ...args], { encoding: 'utf8', maxBuffer: 1e8 });
const commit = git('rev-parse', `${ref}^{commit}`).trim();
const body = stripTypeScriptTypes(git('show', `${commit}:${FILE}`)).replace(/[ \t]+$/gm, '').replace(/\n{3,}/g, '\n\n');
const sha = createHash('sha256').update(body).digest('hex');
writeFileSync(join(hooks, 'lib', 'shell-normalize.mjs'), `// GENERATED from siso-os/siso-ecosystem ${FILE} at ${commit}.
// Do not edit: fix it there, then run sync-shell-reader.mjs. body-sha256: ${sha}
${body}`);
console.log(`shell-normalize.mjs from ${commit.slice(0, 10)}, ${body.length} bytes`);
