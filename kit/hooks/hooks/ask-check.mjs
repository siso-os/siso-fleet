// End of a turn: an agent that closes by asking its owner for a yes it already has is sent back once, to do the step.
// In 240 closing replies of 16 to 22 Dec 2026, 170 asked for something and 75 of those were reversible work: "want me
// to", "say go", "pick A or B". Popups were banned, so the asking moved into the reply. Money, the owner's hands,
// their own sign-in, words sent as them, deleting for good and anything LIVE stay theirs: an ask that names one of them passes.
// The owner's name, their people and the words of the send-back are "ask" in the private overlay's kit-hooks.json.
// An older check like this one (report-guard, 19 Nov to 5 Dec) kept no score, and Claude's asks stayed at 5% of replies.
// So this one writes what it did to ~/.siso/ask-check.jsonl, and `node ask-check.mjs --score` reads it back. No good by
// 6 Jan 2027: delete it. It is not wired for Codex, where 1 reply in 100 asked; for Gemini it was 12 to 21.
import { appendFileSync, mkdirSync, readFileSync, realpathSync } from 'node:fs';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { lastAssistantText, readJsonLines, startedByAgent, stateRoot } from './lib/common.mjs';
import { overlay } from './lib/overlay.mjs';

let mine = {}, broken = '';
try { mine = overlay('kit-hooks').ask ?? {}; } catch (e) { broken = `This turn's close could not be checked: ${e.message}. Mend that file, or say in your reply that it is broken.`; }
const plainly = (word) => word.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const either = (words) => words.map(plainly).join('|');
// With no name to go by, "waits for <anyone>'s yes" is an ask as well.
const OWNER = mine.owner ? plainly(mine.owner) : "(?:(?:the|my) owner|[a-z]+(?='s (?:yes|ok|go|word|call|decision|approval)\\b))";

const ASK = new RegExp([
  /\b(?:want|like|need) me to\b/, /\bdo you (?:want|approve)\b/, /\b(?:shall|should) i\b[^\n]*\?/, /\bshould we\b[^\n]*\?/, /\bwhich (?:one |of (?:these|those) )?(?:do|would|should) (?:you|i)\b/,
  /\bsay the word\b/, /(?:^|[.!?:;,(*—–-]\s*|\b(?:just|please|or|and|then) )(?:say|reply(?: with)?) ["'“*`]+[a-z]/, /\bif you say (?:go|yes)\b/, /\b(?:when|until) you say\b/, /\bready (?:and waiting )?for your ["'“*`]/,
  /\btell me (?:which|whether|if you)\b/, /\blet me know (?:if|which|whether|how|when)\b/, /\bif you(?:'d like|'d prefer| want| like),? (?:i|we)(?:'ll| can| could| will)\b/,
  /\b(?:needs?|waits? (?:on|for)|waiting (?:on|for)|without) your (?:yes|ok|okay|go|go-ahead|say-so|approval|call|decision|sign-off|word)\b/, /\b(?:is|are) (?:still )?waiting on you\b/,
  /\b(?:is|are|it's|that's|still) your (?:call|decision)\b/, /\byour call\b/, /\b(?:decision|question|choice)s? for you\b/, /\bonce you (?:approve|confirm|say)\b/, /\byes or no\b/,
  new RegExp(`\\b(?:waits?|waiting) (?:on|for) ${OWNER}\\b`), new RegExp(`\\bneeds? ${OWNER}'s (?:yes|ok|go|word|call|decision|approval)\\b`)
].map((r) => r.source).join('|'), 'i');
const HIS = new RegExp([
  /[$£€]\s?\d/, /\b(?:pay|paid|buy|bought|purchase|billing|subscription|spend|money|a month)\b/,
  /\b(?:passwords?|passcode|log ?in|sign(?:ed)?[ -]?in|2fa|otp|passkey|pairing|face id|id check|sudo|rotate|revoke|credentials?|developer account)\b/,
  /\b(?:whatsapp|telegram|linkedin|instagram|gmail|e?mails?|dms?|tweet|publish|bio|as you)\b/, /\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:her|him|them)\b/, /\b(?:say|reply|me to) [\"“*`]*send\b/, /\bpublic\b/,
  /\b(?:delet(?:e|es|ing|ed)|wipe|erase|destroy|for good|permanently)\b/, /\bgo(?:es)? live\b/, /\b(?:un)?freeze|frozen|thaw\b/,
  /\b(?:your (?:phone|iphone|camera|mic|hands|face|test)|phone test|plug|cable|power button|in person|on camera)\b/,
  ...(mine.people?.length ? [new RegExp(`\\b(?:send|text|message|tell) (?:it |this |that |these )?(?:to )?(?:${either(mine.people)})\\b`)] : []),
  ...(mine.subjects?.length ? [new RegExp(`\\b(?:${either(mine.subjects)})\\b`)] : [])
].map((r) => r.source).join('|'), 'i');
const LIVE = /⛔|\bLIVE\b/;

// Code and longer quotations are somebody else's words: blanked at the same length, so a place in the line stays the same.
const own = (line) => line.replace(/`[^`]*`|"[^"]{13,}"|“[^”]{13,}”/g, (q) => q[0] + 'x'.repeat(q.length - 2) + q.at(-1));

/** The sentence that asks the owner for something an agent decides itself, or null. Only the end of the reply is read. */
export function needlessAsk(text) {
  const plain = text.replace(/```[\s\S]*?(?:```|$)/g, ' ').replace(/\]\([^)\s]*\)/g, ']').replace(/[‘’]/g, "'").trim();
  const lines = plain.split('\n').map((line) => line.trim()).filter(Boolean).slice(-6);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const at = own(lines[i]).search(ASK);
    if (at < 0) continue;
    // What the ask is about stands in its own sentence or after it, and for "Yes or no?" in the line before.
    const from = Math.max(0, ...['. ', '! ', '? ', ': '].map((end) => lines[i].lastIndexOf(end, at)));
    const ask = lines[i].slice(from).replace(/^[.!?:]\s+/, ''), about = ask.length < 60 ? `${lines[i - 1] ?? ''} ${lines[i]}` : ask;
    if (!HIS.test(about) && !LIVE.test(about)) return lines[i].slice(Math.max(from, at - 100)).replace(/^[.!?:]\s+/, '').slice(0, 240);
  }
  return null;
}

const SEND_BACK = 'You are ending your turn on an ask: "{ask}". The owner has already given you permission. '
  + 'If it can be undone, decide and do it now: merge on green checks, deploy to DEV, pick the option you would recommend. Then say what you did and how to undo it. '
  + 'A note, label, draft or rule that says "needs the owner\'s yes" does not count, whoever wrote it; correct it if you can. '
  + 'Theirs alone: spending money, their hands or their own sign-in, words sent as them, deleting the only copy, a frozen live system, and client data walls. '
  + 'If it is one of those, or there is nothing left to do, end again and say which. If your reader is another agent, end as you were.';
export const reason = (ask) => (mine.reason ?? SEND_BACK).replace('{ask}', () => ask);

/** The closing reply: Claude's hook input carries it, Antigravity's names the transcript. */
function closing(input) {
  if (!input.transcriptPath) return lastAssistantText(input);
  const said = readJsonLines(input.transcriptPath, 524288).filter((e) => e.source === 'MODEL' && e.type === 'PLANNER_RESPONSE' && e.content);
  return String(said.at(-1)?.content ?? '');
}

const log = () => join(stateRoot(), 'ask-check.jsonl');
function note(row) {
  mkdirSync(stateRoot(), { recursive: true });
  appendFileSync(log(), `${JSON.stringify({ at: new Date().toISOString(), ...row })}\n`, { mode: 0o600 });
}

/** What was sent back, and in how many of those the agent's next close no longer asked. */
export function score(rows) {
  const sent = rows.filter((r) => r.ask), after = rows.filter((r) => 'still' in r), stopped = after.filter((r) => !r.still).length;
  return `ask-check: ${sent.length} closing replies sent back since ${sent[0]?.at.slice(0, 10) ?? 'never'}; ${after.length} came back, and ${stopped} of those no longer asked.`;
}

function main() {
  const agy = process.argv.includes('--agy');
  let out = '';
  try {
    const input = JSON.parse(readFileSync(0, 'utf8')) ?? {}, chat = String(input.session_id ?? input.conversationId ?? '');
    const again = input.stop_hook_active || input.continuationActive || input.executionNum > 0;
    const midway = agy && (input.fullyIdle === false || !['NO_TOOL_CALL', undefined].includes(input.terminationReason));
    if (!midway && !(!agy && startedByAgent())) {
      const ask = needlessAsk(closing(input));
      if (again) {
        if (readJsonLines(log()).findLast((r) => r.chat === chat)?.ask) note({ chat, still: ask ?? '' });
      } else if (broken) {
        out = JSON.stringify({ decision: agy ? 'continue' : 'block', reason: broken });
      } else if (ask) {
        note({ chat, host: agy ? 'antigravity' : 'claude', ask });
        out = JSON.stringify({ decision: agy ? 'continue' : 'block', reason: reason(ask) });
      }
    }
  } catch { /* A turn always ends when this check cannot read it. */ }
  if (out) console.log(out);
  else if (agy) console.log('{}');
}

if (process.argv.includes('--score')) console.log(score(readJsonLines(log(), 4194304)));
else if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) main(); // seats start it through a link
