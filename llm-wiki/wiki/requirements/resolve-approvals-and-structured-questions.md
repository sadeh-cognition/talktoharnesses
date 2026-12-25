---
type: requirement
title: Resolve Approvals and Structured Questions
status: partially-implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/interactions
  - status/partially-implemented
last_verified: 2026-11-28
verified_against_commit: 02ae68c43ab0ae65745b953f794f966db7ba0a83
---

# Resolve Approvals and Structured Questions

## Intent

When a harness requests an approval or structured question, the owner can list the pending interaction, optionally save a draft, and resolve it so the same turn continues.

## Current behavior

Pending interactions are listed per conversation. Approval resolution accepts `allow_once`, `allow_session`, `deny`, or `cancel`. Structured questions accept a canonical `answers` object. Resolution is a durable command. The first accepted answer wins. Yolo harnesses do not publish approval interactions.

OpenCode allows every command and file change unless its configuration says
otherwise, so until 2026-12-25 it never asked. Without `yolo`, its split now
reads each agent's own rules and starts the server with the same rules for
`bash` and `edit`, asking where they allowed
(`tth-opencode/src/tth_opencode/harness/permissions.py`). A project's `allow` in
`opencode.json` is asked too: "always allow" rules are what skip an approval.
What an agent is denied stays denied, such as Plan's edits. Other permissions
keep OpenCode's behavior. The configuration goes in `OPENCODE_CONFIG_CONTENT`,
the only layer over the project's; a value the host sets there is kept. Agents
are read when the session starts, and its server keeps their rules.

`allow_session` allows the approved call for the rest of that native session
and is never written to provider settings. Codex answers `acceptForSession` and
Muse `approvedForSession`. Claude Code's PreToolUse hook forces every call
through `can_use_tool`, which skips the CLI's own session rules, so the adapter
holds the grant itself: the same tool with exactly the same input is allowed
unasked, and any other command still asks. CLI permission suggestions are
re-scoped to `session`. Before, Claude Code answered `allow_session` like
`allow_once`. Grok and Cursor hold the grant the same way (`acp/grants.py` in
each split): they answer the ACP request with its `allow_once` option and allow
the same tool call (kind, title and input, without the model's description)
unasked for the rest of the native session. Cursor's permission requests carry
no `rawInput`, so its input is the one the tool call reported before; a call
whose input is unknown grants nothing. Until a code review (2026-10-18) showed
it, Cursor's grants were keyed on kind and title alone, so allowing an MCP call
titled `server: tool` for the session allowed that tool with any arguments. They never select an ACP "always"
option, for `deny` either: Cursor saves an `allow_always` answer as a
command-prefix entry (`Shell(python3)`) in `~/.cursor/cli-config.json`, which
every conversation in the sandbox shares, and Grok's covers every bash command.
Before 2026-10-14 both selected `allow_always`, so a session grant reached later
conversations. Antigravity holds the grant the same way; agy's permission
requests offer only one-time allow and deny, and its tool input carries the
model's per-call `toolSummary` and `WaitMsBeforeAsync`, which the grant leaves
out so the same command asked again is covered. OpenCode and Prime Agent do not
offer it.

Antigravity's `ask_question` arrives as an ACP `elicitation/create` form: one
schema property per question (`q1`, `q2`, ...; a string `oneOf` for one answer,
an array for several) and an optional `<question>_other` free-form property. The
split publishes it as a structured question whose options are the form's
choices and whose `allowOther` follows the free-form property, and answers
`accept` with the chosen option values, or the written answer under the
free-form key; a property with no choices is a free-text question, whose written
answer is its own value. `cancel` answers the form `cancel` after
`session/cancel`.

`cancel` denies the request and ends the turn as `turn_interrupted`. Claude
Code marks the turn interrupted when its deny interrupts the CLI (before, the
CLI's error result ended it as `turn_failed`); OpenCode rejects the permission
and aborts the session; Muse sends its `abort` choice, which refuses only that
request, and then `turn/interrupt`; Codex answers `cancel`; Grok answers ACP
`cancelled`; Cursor sends `session/cancel` and then answers every pending
request `cancelled`, ACP's cancellation order, because Cursor reads a
`cancelled` answer alone as a rejection and finishes the turn; Antigravity
does the same. Before,
OpenCode and Muse treated `cancel` like `deny` and the turn carried on, and
so did Cursor until 2026-10-17.

The Codex MCP approval fix adds support for `mcpServer/elicitation/request`
when Codex marks a confirmation as `codex_approval_kind: mcp_tool_call` and
requests an empty form. It emits an approval named `mcp__<server>__<tool>` so
consumers can apply their existing MCP policies. `allow_once`, `deny`, and
`cancel` become native `accept`, `decline`, and `cancel` actions; acceptance
returns empty content. Interrupting or closing the session cancels the request.
No session or permanent grant is offered.

Claude Code's `AskUserQuestion` is published as a structured question whether
or not the harness is yolo; before, a non-yolo harness turned it into an
approval that could not carry the answers. A Codex command or file change whose
approval was declined completes with a `failure` tool outcome, not `success`;
so does a Cursor tool call whose approval was denied (Cursor reports a rejected
shell call `completed` with no output, and a rejected MCP call with
`rawOutput.rejected`). Before 2026-10-17 Cursor's denied calls completed as
`success`.
Codex 0.159 adds `isBlocking` to `item/tool/requestUserInput`; the strict
schema rejected it, so every Codex structured question failed its turn with
`unsupported_native_event` until the field was accepted.

Every provider live gate that drives a shell command denies one turn's
approvals: the turn must settle cleanly, the command must not run, and no tool
for it may report success. Claude Code and Codex carry on and complete the
turn; Grok ends it with ACP stop reason `cancelled`, which TTH reports as
`turn_interrupted` although no interrupt was requested. Each gate also asks one structured question through the
kind's native question tool and checks that the chosen option reaches the model.
Cursor Agent offers its model no `AskQuestion` tool over ACP (2026.08.11 in the
sandbox and 2026.09.23 on a host, with Composer, Claude, GPT and Gemini models
and in every mode; the model reports the tool unavailable), so the Cursor gate
states no question tool. The Cursor adapter still answers
`cursor/ask_question`, which the CLI's ACP layer would send. Prime Agent asked
through a TypeScript extension TTH injected (`request_user_input.ts`, answered
over RPC `extension_ui_request`) until 0.10 (2026-10-31), a native build that
loads no extensions and sends no UI requests, so its gate states no question
tool either. Should one still come, the adapter answers a dialog (`select`,
`confirm`, `input`, `editor`) cancelled, so the run does not wait on it, and
ignores the rest (`notify`, `setStatus`); before, any such request failed the
session as an unsupported event
(`tth-prime-agent/tests/harness/test_adapter.py`,
`test_extension_ui_dialogs_are_cancelled_and_notices_ignored`).

Muse approval receipt requests and approval notifications remain distinct.
Decision delivery is deduplicated before IO; repeated answers share the original
outcome. SDK-style retries retain the command identity and apply only to explicit
overload/backpressure errors. Internal errors remain visible.

A harness waits on an answer for as long as it takes, so an answer lost between
the proxy and its split would stall the turn for good. The proxy sends an answer
again after an attempt that may not have reached the split: any transport
failure (including a connection error or timeout), or a 502, 503 or 504 without
the split's error body, which the scope's gateway returns when it cannot get the
split's response. Up to six attempts have delays of 0.2, 0.5, 1, 2 and 4 seconds
between them; each attempt also takes its own request time (90-second read/write
timeouts and a 10-second connect timeout). Every split shares the original
delivery task for identical answers to an interaction and replays its success
or failure, including when an HTTP caller disconnects while native delivery
continues. A changed duplicate answer is rejected with `idempotency_conflict`.
An `invalid_state` refusal remains a failure, including after an uncertain
transport attempt; it never acknowledges an earlier answer. When delivery still fails, the answer
command's outcome is unknown. The interaction's turn ends as `outcome_unknown`
(delivery phase `answer_delivery`) only while it is still the active turn, and
not after a refusal the split answers before asking its harness (`invalid_state` or `idempotency_conflict` for an answer: `DELIVERY_REFUSALS` in `src/talktoharnesses/domain/errors.py`, the rule turn submissions follow) or a cancellation. The public message says
the answer may not have reached the harness, since delivery is uncertain. The first answer stays the interaction's resolution. On
2026-11-05 an Agentbahn Strict Code Review run hung: the gateway answered an
auto-approved `allow_once` with a 502 about five seconds after the previous
answer, likely the split's 5-second keep-alive closing the connection the
gateway reused, and the proxy neither retried nor ended the turn.

## Gap

A turn Grok ends because its tool was denied is reported as `turn_interrupted`,
the same as an owner's interrupt. Whether a denial-ended turn needs its own
outcome is an open product question.

General MCP data forms and URL elicitations remain unsupported. They must not
be mistaken for tool approvals. Codex 0.159 puts the tool name only in its
confirmation message, so the adapter requires that exact native message format
and matching server identity.

Muse Code `1.0.3-R2198.1` can reject approval decisions after resume with
MSP `-32603` and an approval-ledger durability error. This reproduces with Meta's
SDK outside TTH and Docker. SDK-aligned handling passes protocol tests, but the
live gate detects answer commands with unknown native outcomes even when turns
finish and enough interaction requests appear. Deterministic closed-loop test evidence (adapter request through resolve through `answer_interaction` under a running command worker) is proposed in [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md) and is not present yet.

## Acceptance criteria

- Pending approvals and structured questions are owner-visible on the conversation.
- Resolve submits a decision or answers and resumes the turn.
- Duplicate resolves do not apply a second answer.
- `allow_session` covers the approved request for the rest of the native session only; a new conversation asks again.
- `cancel` denies the request and ends the turn as interrupted.
- Draft updates persist without resolving.
- Unsupported interaction kinds fail harness execution rather than silently succeeding.

## Implementation evidence

- `tth-codex/src/tth_codex/harness/schemas.py`, `normalizer.py`, and `adapter.py`
  (MCP tool confirmation parsing, canonical approval, and native response;
  declined items complete as failures).
- `tth-claude/src/tth_claude/harness/adapter.py` (`_ask_user_question`, used by
  both permission callbacks).

- `tth-muse/src/tth_muse/harness/` (Muse Code MSP integration)
- `tth-antigravity/src/tth_antigravity/harness/adapter.py` (`elicitation_questions`,
  `elicitation_content`, `_grant_view`) and `acp/schemas/antigravity_ext.py`
  (the permission and elicitation shapes agy 1.4.12 sends).
- `tth-cursor/src/tth_cursor/acp/grants.py` and `tth-grok/src/tth_grok/acp/grants.py`
  (the session grants), used by each split's `harness/adapter.py`; `acp/normalizer.py`
  (`map_approval_decision` selects only one-time ACP options).
- `tth-cursor/src/tth_cursor/harness/adapter.py` (`answer_interaction` turns `cancel`
  into `interrupt`) and `acp/normalizer.py` (`on_approval_answered`: a denied tool
  call completes as a failure).

- `src/talktoharnesses/application/service.py` (`list_pending_interactions`, `update_interaction_draft`, `resolve_interaction`)
- `src/talktoharnesses/application/interaction_broker.py`
- `src/talktoharnesses/remote/adapter.py` (`answer_interaction` retries on
  `SplitDeliveryUncertain`) and `src/talktoharnesses/application/command_processor.py`
  (`_fail_answer_delivery`, which commits the command and its waiting turn
  together after retiring the runtime; `_with_answer_outcome_unknown` shares
  the command transition, and `_commit_outcome_unknown` includes eligible
  queued-submit release in the same commit and retries before publication).
- Every split's `sessions.py` (`SessionEntry.answer_interaction`) owns replay
  of the original delivery task; `api.py` delegates answer requests to it.
- `src/talktoharnesses/domain/questions.py`
- `src/talktoharnesses/django/api/routes.py`

## Test evidence

- `tth-codex/tests/harness/test_mcp_approvals.py` covers brokered decisions,
  interruption, and rejection of data forms or mismatched server identities.
- `tth-codex/tests/harness/test_adapter.py` (`test_declined_item_completes_as_a_failure`,
  and the `requestUserInput` test, which sends `isBlocking`).
- `tth-claude/tests/harness/test_adapter.py`
  (`test_ask_user_question_is_published_as_a_structured_question`, default and yolo).
- `tests/live/helpers.py` (`exercise_structured_question`, `exercise_denied_approval`).
- `tth-antigravity/tests/harness/test_adapter.py` (approval actions, allow-for-session
  across `toolSummary`, cancel, elicitation answers and cancellation) and
  `tth-antigravity/tests/acp/test_antigravity_fixtures.py` (recorded agy frames).

- `tth-cursor/tests/harness/test_session_grants.py` (also
  `test_cancel_cancels_the_prompt_and_every_pending_request`,
  `test_a_grant_covers_the_input_the_tool_call_reported` and
  `test_a_call_without_a_known_input_grants_nothing`) and
  `tth-grok/tests/harness/test_session_grants.py`.
- `tth-cursor/tests/acp/test_normalizer.py`
  (`test_a_rejected_shell_call_completes_as_a_failure`).
- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tests/e2e/test_phase6_approvals_gate.py`
- `tests/property/test_interaction_resolution.py`
- `tests/unit/remote/test_remote_adapter.py` (`test_delivery_retries_only_uncertain_attempts`,
  whose cases, run for answers and turn submissions alike, cover an answer the gateway failed to forward, a lost
  acknowledgement sent again, an `invalid_state` refusal after an uncertain
  attempt that stays a failure, a first refusal and a split failure that are not
  sent again, and the last retry) and `tests/unit/application/test_command_processor_answers.py`
  (`test_an_answer_the_harness_never_got_ends_its_turn_as_outcome_unknown`,
  `test_an_answer_the_harness_no_longer_waits_for_leaves_its_turn_running`,
  `test_cancelled_answer_leaves_the_waiting_turn_active`,
  `test_failed_answer_does_not_end_an_unrelated_turn`,
  `test_checkpoint_failure_after_answer_delivery_leaves_turn_active` (with and
  without a conflicting failure commit), and
  `test_terminal_settlement_and_queued_release_are_atomic`,
  `test_terminal_settlement_preserves_queued_release_eligibility`, and
  `test_failed_answer_retires_busy_runtime_before_next_submit`).
- All seven split-session suites contain
  `test_duplicate_answer_replays_original_outcome` (success and failure),
  `test_answer_delivery_survives_a_lost_http_caller`, and
  `test_changed_duplicate_answer_is_refused`:
  `tth-claude/tests/test_split_sessions.py`,
  `tth-codex/tests/test_split_sessions.py`,
  `tth-cursor/tests/test_split_sessions.py`,
  `tth-grok/tests/test_split_sessions.py`,
  `tth-muse/tests/test_split_sessions.py`,
  `tth-opencode/tests/test_split_sessions.py`, and
  `tth-prime-agent/tests/test_split_sessions.py`.
- `tests/unit/domain/test_questions.py`
- `tests/unit/django/test_approval_api.py`

`tests/orchestration/` is proposed by [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md) and is not in the tree at the inspected commit.

## Related

- [Approvals and structured questions](../capabilities/approvals-and-questions.md)
- [Apply approval rules](apply-approval-rules.md)
- [Interaction](../domain/interaction.md)
- [Resolve a pending approval](../journeys/resolve-a-pending-approval.md)
- [Orchestration Interaction Test Harness](../analyses/orchestration-interaction-test-harness.md)
