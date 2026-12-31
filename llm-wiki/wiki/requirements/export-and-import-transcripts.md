---
type: requirement
title: Export and Import Transcripts
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/conversations
  - status/implemented
last_verified: 2026-12-31
verified_against_commit: b918e0b275a647d4c4cadaac50cef1a3441471d9
sources:
  - raw/engineering/search-retention-transcripts.md
---

# Export and Import Transcripts

## Intent

An owner can export a canonical transcript document and import one onto a harness to create a new conversation. Native session ids and workspace files are not part of the document.

## Current behavior

`GET /conversations/{id}/transcript` returns `TranscriptDocument`. `POST /conversations/import` creates a conversation from a document and harness id, emitting a transcript-imported event. Import does not resume a provider-native session.

Once the import is committed, the proxy follows the new session's event
stream while it waits for its first prompt. The split's detach grace starts
when a subscriber leaves, as after a seeding turn. Following the session
after commit keeps it open past that grace.

The session's background tasks run independently of the HTTP request that
created the import or [fork](fork-conversations.md). They can still save
events and close an idle session after Django releases the request's database
executor. Previously the first event could fail with
`CurrentThreadExecutor already quit or is broken` and leave the turn running.

A document's tool names are at most 255 characters, the length of the stored
tool name. Tool events now shorten a longer name to that length, ending it
with `…` (`limit_tool_name` in tth-types), and export shortens one retained
before that change; the tool's arguments keep the full text. Cursor titles a
shell call with its whole command, so before 2026-10-17 a Cursor conversation
that ran a command longer than 255 characters could not be exported
(`500 internal_error`).

## Gap

No gap remains against the documented portability contract.

## Acceptance criteria

- Export includes canonical messages and tools for the conversation.
- Import creates a new owned conversation bound to the given harness.
- Native session identifiers are not required to import.
- Import fails closed on invalid documents.

## Implementation evidence

- `src/talktoharnesses/application/service.py` (`export_transcript`, `import_transcript`)
- `src/talktoharnesses/domain/transcripts.py`
- `src/talktoharnesses/application/transcripts.py`
- `src/talktoharnesses/application/seeding.py` (`ConversationSeeder`) commits the import before calling `CommandProcessor.adopt_candidate` in `src/talktoharnesses/application/command_processor.py`.
- `CommandProcessor.ensure_pump` and `src/talktoharnesses/runtime/manager.py` (`_install_runtime`, `_arm_idle_timer`) start each session task through `create_detached_task` in `src/talktoharnesses/_tasks.py` with a fresh `contextvars.Context`.

## Test evidence

- `tests/unit/application/test_conversation_fork.py` (`test_a_fork_follows_its_session_before_its_first_prompt` exercises the shared fork and import seeding path.)
- `tests/unit/django/test_api_fork.py` (`test_first_turn_completes_after_the_fork_request_returns` verifies the adopted event pump persists the first turn after the HTTP fork request's executor exits.)
- `tests/runtime/test_candidate_runtime.py` (`test_promoted_candidate_idle_reap_outlives_request_executor` and `test_promoted_candidate_lifecycle_pump_outlives_request_executor` verify idle reaping and process-exit persistence after the promoting request's executor exits.)
- `tests/unit/application/test_transcript_import.py` (`test_export_shortens_a_tool_name_over_the_transcript_limit`)
- `tth-types/tests/test_events.py`
- `tests/unit/domain/test_transcripts.py`
- `tests/unit/django/test_api.py`

## Related

- [Search, retention, and transcripts](../capabilities/search-retention-transcripts.md)
- [Create and manage conversations](create-and-manage-conversations.md)
- [Persistent conversations and turns](../capabilities/persistent-conversations.md)
- [Fork conversations](fork-conversations.md)
