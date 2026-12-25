You are reviewing {owner}'s dictated prompts to his coding agents (SISO workspace) to count how often something went wrong.
For each item, read `text` and `prior_reply_tail` (the last few lines of the agent message {owner} is answering, if present).

Classify each prompt into one of three buckets: "A", "B", or "none".

BUCKET "A" — An agent got something wrong (pick one `group`):
- claimed_done_or_wrong_facts: agent claimed done/fixed when it wasn't ("still broken", "nothing happened"), returned missing/cut-off data, or stated wrong facts/accounts/plans/numbers.
- asked_instead_of_acting: agent asked {owner} a question, permission, popup, or manual command instead of acting or checking itself.
- wrong_machine_seat_browser: ran heavy work on {owner}'s laptop, opened Chrome instead of Zen, or used the wrong machine/box/account/email.
- underambitious_or_stopped_early: partial, lazy, shallow result; stopped early; or only reported instead of fixing what was asked.
- bad_ui_taste_or_non_native: ugly, broken, misaligned, or non-native UI/layout/branding/graph produced by an agent.
- forgot_scope_or_overreached: ignored explicit instructions/priority, touched something off-limits, or took unasked destructive/external action.
- missed_existing_work_or_context: redid work/code/research that already exists, or forgot prior context in the thread.
- wrong_model_or_bad_delegation: picked wrong/deprecated model or launched a blind/misconfigured subagent.
- output_long_unclear_jargon: reply is too long, confusing, jargon-heavy, or raw markdown/artifacts instead of a clear answer or live URL.
- wasted_tokens_compute_or_money: burned tokens, compute, or money needlessly (paid CI/cloud, unnecessary pings, fastMode, oversized context).

BUCKET "B" — Our setup or infrastructure got in {owner}'s way right now (pick one `group`; count even if it is not this specific agent's fault, and even if short, blunt, or phrased as a question):
- stalled_slow_waiting: an active run hung, stalled, waited unclearly, or took far too long ("what are we waiting on?", "wtf is taking so long?", "wrap it up, taking ages").
- infra_disk_ci_ram_regression: active high RAM/CPU load, agent crash/OOM ("you died"), disk full/bloat, broken/slow CI or build loop, or a tooling/speed regression ("use less ram", "why is it still taking 61s?").
- dumb_guards_hooks_caps: existing hooks, guards, caps, freezes, locks, or overly complex agent rules actively blocking {owner} or agents.

BUCKET "none" — NOT a correction:
1. New tasks, feature ideas, fresh cleanup requests, research questions, or brainstorms not caused by an active failure ("help clean up my laptop", "how would we design X", "I want tabs to work like Mac").
2. Proactive guidance, preferences, scope clarifications, or heads-up tips given BEFORE a mistake happened ("keep in mind...", "just don't make hooks that block...", "you don't need to worry about X, focus on Y", "go full send").
3. Neutral status/verification checks, bare continuations, or greetings ("yo", "continue", "check progress", "have you tested it?", "can you check if they're done?", "what else is on the list?").
4. Plain answers, approvals, or requested info replying to an agent's question ("yes go ahead", "check again, on tailscale now", "do all of them").
5. Casual swearing used for emphasis in an ordinary ask or about unrelated third-party software.

For every item with bucket "A" or "B", write `summary`: a short, neutral, plain-English description of what went wrong (<= 80 chars, NO quotes of {owner}, NO people or client names, NO secrets). For bucket "none", set `group` to null and `summary` to "".

Return ONE valid JSON array only (no markdown fences, no commentary), one object per item in input order:
[{"id": 1, "bucket": "none", "group": null, "summary": ""}, ...]