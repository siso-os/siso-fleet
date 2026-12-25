import { readFileSync } from 'node:fs';
import { ownerName, stripToolName as strip } from './lib/common.mjs';

// Codex 0.17x names its question tool request_user_input_async (37 of 37 Codex questions on the laptop, Nov-Dec 2026);
// request_permissions is Codex's permission-popup tool.
const BLOCKED = new Set(['AskUserQuestion', 'ask_question', 'ask_user_question', 'request_user_input', 'request_user_input_async', 'request_permissions', 'request_secret']);
const REASON = `no-popup-prompts: Question and password/secret popups are banned for all agents. Decide it yourself and carry on: ${ownerName()} has already said yes to anything that can be undone. Do not move the question into your reply either.`;

function targetTool(payload) {
  const isAgy = process.argv.includes('--agy') || Boolean(payload?.toolCall);
  const rawName = isAgy ? payload?.toolCall?.name : payload?.tool_name;
  const input = isAgy ? payload?.toolCall?.args : payload?.tool_input;
  const name = strip(rawName);
  if (BLOCKED.has(name)) return { name, isAgy };
  if (name === 'tool_call') {
    const inner = strip(input?.name);
    if (BLOCKED.has(inner)) return { name: inner, isAgy };
  }
  if (name === 'call_mcp_tool' || name === 'mcp_tool') {
    const mcpTool = strip(input?.ToolName || input?.toolName);
    if (BLOCKED.has(mcpTool)) return { name: mcpTool, isAgy };
    if (mcpTool === 'tool_call') {
      const inner = strip(input?.Arguments?.name || input?.arguments?.name);
      if (BLOCKED.has(inner)) return { name: inner, isAgy };
    }
  }
  return { name: null, isAgy };
}

try {
  const { name, isAgy } = targetTool(JSON.parse(readFileSync(0, 'utf8')));
  if (name) {
    console.log(JSON.stringify(isAgy
      ? { decision: 'deny', reason: REASON }
      : { hookSpecificOutput: { hookEventName: 'PreToolUse', permissionDecision: 'deny', permissionDecisionReason: REASON } }));
  } else if (isAgy) {
    console.log('{}');
  }
} catch { /* Malformed input must leave the host's permission decision intact. */ }
