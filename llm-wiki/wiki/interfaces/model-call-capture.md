---
type: interface
title: Model Call Capture
status: implemented
audiences:
  - developer
tags:
  - type/interface
  - capability/adapters
  - capability/http
  - status/implemented
last_verified: 2026-11-23
verified_against_commit: 1d3a77afe7e27f2b1733d7e85648530583f38cdb
---

# Model Call Capture

A harness assembles every model request itself: its own instructions, its tool
definitions, the rules files it loads, the conversation so far and each tool's
output. TTH never sees those requests. Where a harness records them in its own
session files, its adapter reads them back once a turn ends, and TTH keeps and
serves them in one shape for every harness, so a reader can see the full
prompt of each model call, what each call repeated and what it sent new, and
how many of its input tokens the provider read from its prompt cache. The
records are read from the harness's own files, not from its network traffic.

## Wire shape

`tth_types.model_calls` holds the models. A request is a sequence of
`PromptSection`s (`kind` instructions, tools, message, tool_call,
tool_output, reasoning or other; `role`; a short `title`; the `text` as sent).
A section is identified by `digest`, the SHA-256 of its kind, role and text
(`section_digest`), and each `ModelCall` lists the digests it sent in order
with its `response_id`, `model`, `sent_at`, `completed_at` and
`ModelCallUsage` (input, cached input, output, reasoning output and total
tokens). `TurnModelCallsCapture` is one turn's calls and every section any of
them sent, once each, plus the section kinds the harness's records leave out
(`unrecorded`); it refuses a call naming a digest it does not list.

An adapter and TTH answer in the same envelope: a `status` of `recorded`,
`not_recorded` (the harness keeps no records TTH reads) or `unavailable` (the
records could not be read), a `reason`, and a `capture` set exactly when the
status is `recorded`. `TurnModelCallsReport` is an adapter's answer, whose
capture carries every section's text. `TurnModelCalls` is what TTH serves:
its `capture` (`RecordedModelCalls`) carries each section as a
`RecordedPromptSection`, with its length (`characters`) and the call of the
conversation that sent it first (`first_turn_id`, `first_call_index`) but not
its text, so reading a turn's calls does not carry the whole conversation's
text. `ModelCallSections` is one call's texts: every section it sent, once
each, in the order first sent.

## Adapters and splits

`tth_types.adapter.ModelCallReader` is an optional adapter capability,
`turn_model_calls(session, turn_id) -> TurnModelCallsReport`;
`tth_types.adapter.read_model_calls` asks an adapter for it and answers
`not_recorded` for one without it. Every split serves
`GET /v1/sessions/{sid}/turns/{turn_id}/model-calls` through that helper (the
route is vendored in every split's `api.py`). The proxy's
`RemoteHarnessAdapter.turn_model_calls` calls it and reports a split image
built before the route (a 404 that is no split error) as `unavailable`.

Every harness split now implements `ModelCallReader`, reading back from its own
on-disk session records:

- **Codex** (`tth-codex/src/tth_codex/harness/rollout.py`): reads the thread's
  rollout JSONL (the thread's `path`, else
  `$CODEX_HOME/sessions/**/rollout-*-<thread id>.jsonl`, since the SDK marks
  `path` unstable). The adapter records the Codex turn id of each TTH turn it
  submits; `rollout.await_turn_model_calls` waits up to 3 s for that turn's
  `task_complete` or `turn_aborted` to be written, redacts the records with the
  session's redaction patterns and parses the whole thread from its start. A
  section builder turns each context item into its sections, and a call reader
  follows the history and cuts it into calls:

  - `response_item` records are the model's context, in order: tool
    definitions (`additional_tools`, one tools section), messages (one section
    per content part, titled from their content: "Base instructions" for the
    developer message equal to the session's base instructions, "AGENTS.md",
    "Environment context", a leading tag's name, else "User message" and so
    on), tool calls and outputs (titled with the tool's name), reasoning (its
    summary, or a placeholder for encrypted reasoning) and compaction items.
    `configuration_update`, `world_state`, `turn_context` and `session_meta`
    are settings or bookkeeping, not prompt text. The base instructions are not
    added again when a developer message carries them; a thread an older Codex
    (before 0.165) started never carries them as a message, and they lead
    every call.
  - A response's items name the history it sampled
    (`sampled_through_sequence`); a response that sampled other history than the
    open call's is another call, and its input is the context whose
    `history_sequence` is at most that, plus every item recorded without a
    sequence number (everything an older Codex, before 0.169, recorded, and a
    compaction's replacement history). A `token_usage_record` closes the open
    call with its response id and usage. Turns delimit calls by `task_started`;
    history accumulates across the thread, so a turn's first call repeats the
    earlier turns' sections under the same digests.
  - A `compacted` record replaces the history with its `replacement_history`.
    The 144 compactions in rollouts Codex 0.114 to 0.167 wrote all carry one.

- **Claude Code** (`tth-claude/src/tth_claude/harness/model_calls.py`): reads
  `$CLAUDE_CONFIG_DIR/projects/*/<session_id>.jsonl` (default `~/.claude`).
  On CLI 2.1.300+ (including the 2.1.316 floor), `api-request-shape` carries
  the full `system` instructions and `tools` definitions, `api-request-blob`
  carries injected context messages, and `api-request` links via `requestRef`
  to `assistant` records with usage (cache reads folded into `input_tokens`)
  and `unrecorded=()`. Older files without `api-request-shape` fall back to
  reconstructing calls from `user`/`assistant` records with
  `unrecorded=(INSTRUCTIONS, TOOLS)`.
- **Antigravity** (`tth-antigravity/src/tth_antigravity/harness/model_calls.py`):
  reads `$ANTIGRAVITY_HOME/conversations/<session_id>.db` (default
  `~/.gemini/antigravity-cli`), decoding the protobuf `steps` rows
  (`USER_INPUT`, `PLANNER_RESPONSE`, `SYSTEM_MESSAGE`, `GENERIC` tool
  executions) and `gen_metadata` (model name, response id, usage with cache
  reads folded into `input_tokens`, plus the full request snapshot on the
  latest row: named system prompt sections in field 1.16 / full system prompt
  in field 1.1, tool declarations in field 1.8, and wrapped messages keyed by
  step index in field 1.2). Reports `unrecorded=()` when both instructions and
  tools are present in `gen_metadata`, falling back to reporting missing kinds
  in `unrecorded`.
- **Grok** (`tth-grok/src/tth_grok/harness/model_calls.py`): reads
  `$GROK_HOME/sessions/*/<session_id>/` (`chat_history.jsonl`,
  `tool_definitions.json`, fallback `system_prompt.txt`, `events.jsonl` for
  turn/loop spans and timestamps, and `usage.json` on single-call turns;
  multi-call turns leave per-call usage `None`). Reports `unrecorded=()` when
  both instructions and tool definitions are present.
- **Prime Agent** (`tth-prime-agent/src/tth_prime_agent/harness/model_calls.py`):
  reads the session's JSONL file (`session.native_session_id`), including
  `custom_message` context, `user`, `assistant` (with `provider/model`,
  `responseId` and usage with cache reads folded into `input_tokens`), and
  `toolResult` messages. Reports `unrecorded=(INSTRUCTIONS, TOOLS)`.
- **OpenCode** (`tth-opencode/src/tth_opencode/harness/model_calls.py`): reads
  `$XDG_DATA_HOME/opencode/opencode.db` (default `~/.local/share/opencode`),
  supporting both schema v1 (`message`/`part`, `unrecorded=(INSTRUCTIONS, TOOLS)`)
  and schema v2 (`session_message` plus `instruction_state`/`instruction_blob`,
  reporting `unrecorded=(INSTRUCTIONS,)` when `core/codemode` tools are stored).
- **Cursor** (`tth-cursor/src/tth_cursor/harness/model_calls.py`): reads
  `$CURSOR_CONFIG_DIR/acp-sessions/<session_id>/store.db` (fallback
  `chats/*/<session_id>/store.db`), walking the protobuf `latestRootBlobId`
  message DAG (`system`, `user`, `assistant`, `tool` JSON blobs). Reports
  `unrecorded=(TOOLS,)` (and `usage=None`, since Cursor omits token usage).
- **Muse Code** (`tth-muse/src/tth_muse/harness/model_calls.py`): reads
  `$XDG_DATA_HOME/muse/sessions/**/<session_id>/session.jsonl`, reconstructing
  `model_request_configured` (`base_instructions` and `run_context_messages`),
  `started`, `reminder_installed`, `model_input_trace_recorded`,
  `model_response_created`, committed reasoning/messages/tool calls/tool
  results, and `model_completed` usage. Reports `unrecorded=(TOOLS,)`.

## Storage and the HTTP reads

When a turn ends, the worker that ran it asks the turn's adapter in the
background (`application/model_calls.py`, `CommandProcessor._read_model_calls`),
after the turn's terminal events are committed and published, so a capture
delays nothing a client sees. An answer that fails, does not validate, takes
more than 45 s or names another turn is stored as `unavailable`. Closing the
runtime waits up to 10 s for reads still asking its session; a worker that
stops cancels them, and that turn reads as not captured.

The answer is stored beside the conversation, never in its event log, which
streams to every client (`django/model_call_store.py`): `TurnModelCallsRecord`
(one per turn: status, reason, unrecorded kinds), `ModelCallRecord` (one per
call: digests in order and usage) and `PromptSectionRecord` (one per section
and conversation: its text and length, once, with the first turn and call of
the conversation that sent it; a capture stored out of order moves the
section to the earlier turn). Deleting the conversation removes all three;
retention pruning removes the pruned turns' calls and moves the sections they
sent first to the first remaining call that sends them, or drops them
(migration `0009_model_calls`).

`GET /api/v1/conversations/{id}/turns/{turn_id}/model-calls`
(`TalkToHarnessesService.get_turn_model_calls`, client
`get_turn_model_calls(conversation_id, turn_id)`) returns `TurnModelCalls`:
the stored status and reason and, when recorded, the calls and every section
they sent once, in the order first sent, so a section an earlier turn sent
carries that turn's id. A turn still under way, a turn whose answer was never
stored, and one whose stored sections are incomplete are `unavailable`.
`GET /api/v1/conversations/{id}/turns/{turn_id}/model-calls/{index}/sections`
(`get_model_call_sections`, client `get_model_call_sections(conversation_id,
turn_id, index)`) returns that call's `ModelCallSections`. An unknown
conversation, one the owner cannot read, a turn not in it, or (for the
sections) a call not recorded is 404 `not_found`.

## Implementation evidence

`tth-types/src/tth_types/model_calls.py`, `tth-types/src/tth_types/adapter.py`,
every split's `api.py`, `shared/model_calls.py` (vendored across all splits),
`shared/protobuf.py` (vendored in Antigravity and Cursor),
`tth-codex/src/tth_codex/harness/rollout.py`,
`tth-claude/src/tth_claude/harness/model_calls.py`,
`tth-antigravity/src/tth_antigravity/harness/model_calls.py`,
`tth-grok/src/tth_grok/harness/model_calls.py`,
`tth-prime-agent/src/tth_prime_agent/harness/model_calls.py`,
`tth-opencode/src/tth_opencode/harness/model_calls.py`,
`tth-cursor/src/tth_cursor/harness/model_calls.py`,
`tth-muse/src/tth_muse/harness/model_calls.py`,
every split's `harness/adapter.py`,
`tth-types/src/tth_types/enums.py` (`TERMINAL_TURN_STATUSES`),
`src/talktoharnesses/remote/adapter.py`,
`src/talktoharnesses/application/model_calls.py`,
`src/talktoharnesses/application/command_processor.py`,
`src/talktoharnesses/runtime/manager.py`, `src/talktoharnesses/django/models.py`,
`src/talktoharnesses/django/persistence.py`,
`src/talktoharnesses/django/model_call_store.py`,
`src/talktoharnesses/django/api/routes.py` and `src/talktoharnesses/client.py`.

## Test evidence

`tests/test_model_calls.py`, `tests/unit/application/test_model_call_reads.py`,
`tests/unit/application/test_command_processor.py`,
`tests/unit/remote/test_remote_adapter.py`, `tests/unit/django/test_api.py`,
`tests/unit/test_client.py`, `tth-types/tests/test_model_calls.py`,
`tth-codex/tests/harness/test_rollout.py` (from a trimmed, scrubbed rollout of
Codex 0.169.0 in `tth-codex/tests/harness/data/`),
`tth-codex/tests/harness/test_model_calls.py`,
`tth-antigravity/tests/harness/test_model_calls.py`,
`tth-claude/tests/harness/test_model_calls.py`,
`tth-grok/tests/harness/test_model_calls.py`,
`tth-prime-agent/tests/harness/test_model_calls.py`,
`tth-opencode/tests/harness/test_model_calls.py`,
`tth-cursor/tests/harness/test_model_calls.py`,
`tth-muse/tests/test_model_calls.py`, the split route tests in
`tth-codex/tests/test_split_api.py`, `tth-claude/tests/test_split_api.py`,
`tth-grok/tests/test_split_api.py` and the other splits' copies, and the
`model calls` step (`check_model_calls` in `tests/live/model_calls.py`, called
from `tests/live/gate.py`).

In the 2026-11-22 live sandbox gate run (against private tag `model-calls`),
the `model calls` step verified recorded captures and create-turn token section
text over HTTP for all seven providers whose `create` turn completed:
`antigravity` (2 calls, 5 sections, `unrecorded=instructions,tools`; full gate
passed), `claude` (2 calls, 9 sections, full instructions and tools; full gate
passed), `codex` (2 calls, 14 sections; full gate passed), `cursor` (3 calls,
10 sections, `unrecorded=tools`; gate xfailed as expected on missing usage),
`muse` (1 call, 13 sections, `unrecorded=tools`; full gate failed only on
`rtk rules`), `opencode` (4 calls, 10 sections, `unrecorded=instructions,tools`;
full gate failed only on `gateway denials: egress_denied github.com`), and
`prime-agent` (1 call, 2 sections, `unrecorded=instructions,tools`; later resume
steps failed on empty provider replies). `grok` (CLI `1.0.77`,
`ahead_of_verified`) timed out on `create` before any turn finished, so its
live `model calls` read was not verified (unit and local-session tests cover
its reader).

## Related

- [Adapter protocol](adapter-protocol.md)
- [HTTP and SSE API](http-and-sse-api.md)
- [Official HTTP client interface](official-http-client.md)
- [Persistence and event sequencing](../architecture/persistence-and-event-sequencing.md)
- [Provider adapters](../architecture/provider-adapters.md)
- [Report harness token usage](../requirements/report-harness-token-usage.md)
