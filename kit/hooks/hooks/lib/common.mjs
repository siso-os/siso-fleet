import { execFileSync } from 'node:child_process';
import { closeSync, fstatSync, mkdirSync, openSync, readFileSync, readSync, renameSync, writeFileSync } from 'node:fs';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { overlay } from './overlay.mjs';

// For words only, never for a guard: an overlay that cannot be read counts as none here.
function ours() {
  try { return overlay('kit-hooks'); } catch { return {}; }
}

// What a hook calls the person these agents work for.
export function ownerName() {
  return ours().ask?.owner || 'the owner';
}

export async function readPayload() {
  let raw = '';
  for await (const chunk of process.stdin) raw += chunk;
  if (!raw.trim()) return null;
  try {
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

export function stateRoot() {
  return process.env.SISO_STATE_HOME || join(homedir(), '.siso');
}

export function safeId(value) {
  return String(value || 'unknown').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 120);
}

// Strip MCP server prefixes (`mcp__server__tool` or `mcp_server_sub_tool`) to recover the bare tool name.
export function stripToolName(name) {
  return typeof name === 'string' ? name.replace(/^mcp__.+?__/, '').replace(/^mcp_[^_]+_[^_]+_/, '') : '';
}

export function writeJsonAtomic(path, value) {
  mkdirSync(dirname(path), { recursive: true });
  const temporary = `${path}.${process.pid}.tmp`;
  writeFileSync(temporary, `${JSON.stringify(value, null, 2)}\n`, { mode: 0o600 });
  renameSync(temporary, path);
}

export function readJsonLines(path, maxBytes = 131072) {
  let descriptor;
  try {
    descriptor = openSync(path, 'r');
    const size = fstatSync(descriptor).size;
    const length = Math.min(size, maxBytes);
    const buffer = Buffer.alloc(length);
    readSync(descriptor, buffer, 0, length, size - length);
    return buffer.toString('utf8').split('\n').filter(Boolean).flatMap((line) => {
      try { return [JSON.parse(line)]; } catch { return []; }
    });
  } catch {
    return [];
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

export function *readJsonLinesReverse(path, chunkBytes = 1048576, maxRecordBytes = 8388608) {
  let descriptor;
  try {
    descriptor = openSync(path, 'r');
    let position = fstatSync(descriptor).size;
    let carry = '';
    let discardingOversizedRecord = false;
    while (position > 0) {
      const length = Math.min(position, chunkBytes);
      position -= length;
      const buffer = Buffer.alloc(length);
      readSync(descriptor, buffer, 0, length, position);
      let text = buffer.toString('utf8');
      if (discardingOversizedRecord) {
        const boundary = text.lastIndexOf('\n');
        if (boundary < 0) continue;
        text = text.slice(0, boundary);
        discardingOversizedRecord = false;
      }
      const lines = `${text}${carry}`.split('\n');
      carry = lines.shift() || '';
      if (carry.length > maxRecordBytes) {
        carry = '';
        discardingOversizedRecord = true;
      }
      for (let index = lines.length - 1; index >= 0; index -= 1) {
        if (!lines[index]) continue;
        try { yield JSON.parse(lines[index]); } catch { /* Skip malformed transcript records. */ }
      }
    }
    if (carry) {
      try { yield JSON.parse(carry); } catch { /* Skip a malformed first record. */ }
    }
  } catch {
    return;
  } finally {
    if (descriptor !== undefined) closeSync(descriptor);
  }
}

export function additionalContext(hookEventName, message) {
  process.stdout.write(JSON.stringify({
    hookSpecificOutput: { hookEventName, additionalContext: message }
  }));
}

export function denyPreTool(reason) {
  process.stdout.write(JSON.stringify({
    hookSpecificOutput: {
      hookEventName: 'PreToolUse',
      permissionDecision: 'deny',
      permissionDecisionReason: reason
    }
  }));
}

// The text of the agent's last reply: Claude Code's Stop input carries it; older inputs only have the transcript.
export function lastAssistantText(input, tailBytes = 262144) {
  if (typeof input?.last_assistant_message === 'string') return input.last_assistant_message;
  if (!input?.transcript_path) return '';
  let text = '';
  for (const event of readJsonLines(input.transcript_path, tailBytes)) {
    const message = event?.message;
    if (event?.type !== 'assistant' || !Array.isArray(message?.content)) continue;
    for (const block of message.content) if (block?.type === 'text' && block.text) text = block.text;
  }
  return text;
}

// True when the Claude process running this hook was started from another Claude session's shell: a `claude -p`
// worker, whose reply goes to a program. Claude Code gives a hook its own session's id and pid (CLAUDE_PID) even then,
// so the outer session shows only in the process tree. False when it can't tell.
export function startedByAgent(pid = Number(process.env.CLAUDE_PID) || process.ppid) {
  const look = (id) => {
    const [parent, ...name] = execFileSync('ps', ['-o', 'ppid=,comm=', '-p', String(id)],
      { encoding: 'utf8', timeout: 1000, stdio: ['ignore', 'pipe', 'ignore'] }).trim().split(/\s+/);
    return { parent: Number(parent), claude: /claude/i.test(name.join(' ').split('/').pop()) };
  };
  try {
    const self = look(pid);
    if (!self.claude) return false;
    for (let at = self.parent, hops = 0; at > 1 && hops < 12; hops += 1) {
      const above = look(at);
      if (above.claude) return true;
      at = above.parent;
    }
  } catch {
    return false;
  }
  return false;
}

// A T3 thread as the local t3 CLI shows it, or null when it can't be read (another machine, no CLI, a slow server).
export function t3Thread(threadId, cli = process.env.T3CODE_CLI_PATH) {
  if (!threadId || !cli) return null;
  try {
    const shown = JSON.parse(execFileSync(cli, ['thread', 'show', '--json', '--messages', '0', threadId],
      { encoding: 'utf8', timeout: 5000, stdio: ['ignore', 'pipe', 'ignore'] }));
    return shown.thread || shown;
  } catch {
    return null;
  }
}

// A house's standing team (DECISIONS 118): Markdown tables with the columns Persona | Domain | Thread | Model | Record,
// in ~/SISO_Workspace/_data/leads/siso-team.md and, before it, the private overlay's `team_files`, as paths under ~
// (SISO_TEAM_FILES, ':'-separated, overrides both). Each member is { persona, domain, thread, record, file }; the row whose Persona is "(lead)" is the team's
// lead. Missing or unreadable files give no members.
export function teamMembers() {
  const expand = (p) => p.replace(/^~(?=\/|$)/, homedir());
  const files = (process.env.SISO_TEAM_FILES ?? '').split(':').filter(Boolean).map(expand);
  if (process.env.SISO_TEAM_FILES === undefined) {
    files.push(...[...(ours().team_files ?? []), 'SISO_Workspace/_data/leads/siso-team.md'].map((file) => join(homedir(), file)));
  }
  const members = [];
  for (const file of files) {
    let text;
    try { text = readFileSync(file, 'utf8'); } catch { continue; }
    let columns = null;
    for (const line of text.split('\n')) {
      const row = line.trim();
      if (!row.startsWith('|')) { columns = null; continue; }
      const cells = row.replace(/^\||\|$/g, '').split('|').map((cell) => cell.trim());
      const names = cells.map((cell) => cell.toLowerCase());
      if (names.includes('persona') && names.includes('thread') && names.includes('record')) { columns = names; continue; }
      if (!columns || /^[\s:-]*$/.test(cells.join(''))) continue;
      const get = (name) => (cells[columns.indexOf(name)] || '').replace(/`/g, '').trim();
      const thread = get('thread');
      if (!/^[\w:.-]+$/.test(thread)) continue;
      members.push({ persona: get('persona'), domain: get('domain'), thread, record: get('record') ? expand(get('record')) : null, file });
    }
  }
  return members;
}
