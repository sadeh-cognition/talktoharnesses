---
type: requirement
title: Fork Conversations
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
  - raw/product/fork-conversations-requirements.md
---

# Fork Conversations

## Intent

An owner can fork a conversation: a new conversation that begins with a copy of its history up to the fork and then goes its own way. Neither conversation changes the other afterwards. The approved [requirements](../../raw/product/fork-conversations-requirements.md) hold the request and the resolutions taken while building.

## Current behavior

`POST /conversations/{conversation_id}/fork` with `{"harness_id", "through_turn_id", "approval_subject"}` answers `201` with the new conversation's snapshot. The copy is the source's retained messages and tool results of the turns that have ended in any way, in order, under new turn, message and tool ids; a turn still queued, running or waiting is left out, with every row of it. `through_turn_id`, when given, names the last turn to copy: the turns after it are left out too. A turn the source does not have is not found, and one that has not ended is refused as an invalid state. System messages, which no transcript carries either, are left out. The source is read in one transaction and is not changed; it may be archived or busy.

The fork is created as an [import](export-and-import-transcripts.md) is: a candidate session starts on the named harness, is told the rendered handoff in one seeding turn (nothing, for a source without ended turns), and the conversation, its copied rows as completed turns, its binding and one `transcript_imported` event are committed together. The copied history is not limited to a transcript document's 5,000 entries. A failed seed closes the candidate and creates nothing. The fork follows the [same event-stream rule after commit](export-and-import-transcripts.md) as an import.

The fork has its own binding, native session, turns and event log. TalkToHarnesses records the requested cutoff and the last copied source turn ID in `fork_through_turn_id` and `fork_last_copied_turn_id`. It has no manual title; `title_derived` comes from the first prompt it received itself, and from its earliest copied prompt until then, so a new fork is titled as its source's first prompt and takes its own title with its first turn. `approval_subject`, when given, is the fork's.

An `Idempotency-Key` works as for an import, per source conversation (in a namespace disjoint from imports): a retry returns the fork the first attempt made, without reading the source again, and a retry naming another harness, `approval_subject`, or `through_turn_id` is an idempotency conflict. The official client's `fork_conversation` sends a key (a generated one when none is given) and waits at least `IMPORT_TIMEOUT_SECONDS`.

`transcript_imported` remains a bounded count notification (`turn_count`, `message_count`, `tool_count`) for imports and forks alike. `TurnProjection` carries `copied` (from `TurnRecord.copied`) so snapshot and turn-page readers can identify copied turns without replaying the log. `MessageProjection` and `ToolProjection` carry conversation-wide monotonic `order_index` shared across messages and tools (and snapshots return rows in canonical order directly); live turns written after a fork continue strictly above copied items.

A copied turn is marked (`TurnRecord.copied`, migration 0010) as history the conversation began with rather than a turn it ran. The conversation shows it, exports it and hands it off as any turn, but `POST /turns/query` and `GET /conversations/usage` leave it out, so a client that lists the turns agents ran, or counts them, does not see a source's turns again under each fork. This holds for imports from this change on; turns imported before it are not marked.

## Gap

This is not a provider-native thread fork, which stays out of scope: the fork's session knows the history as the handoff tells it, without the source session's hidden state. Seeding is a full model turn, so a fork takes as long as one.

## Acceptance criteria

- Forking creates a new owned conversation on the given harness with the source's ended turns copied in order under new ids.
- A turn that has not ended is not copied.
- With `through_turn_id`, the turns after it are not copied.
- The source is unchanged and stays usable; the fork has its own native session.
- The fork is titled by its first copied prompt until it receives one of its own.
- A keyed retry returns the first fork; an unknown or foreign source is not found.
- `TurnProjection.copied` marks copied turns, and message and tool projections carry conversation-wide `order_index` in canonical snapshot order.
- Copied turns are left out of turn summaries and of a conversation's turn count.

## Implementation evidence

- `src/talktoharnesses/application/seeding.py` (`ConversationSeeder`, delegated from `src/talktoharnesses/application/service.py`)
- `src/talktoharnesses/application/transcripts.py` (`copied_handoff`)
- `src/talktoharnesses/application/persistence.py`, `src/talktoharnesses/django/persistence.py` (`read_retained_handoff(..., ended_only=True, through_turn_id=...)`, bulk-materialized import/fork rows, canonical snapshot ordering)
- `src/talktoharnesses/django/materialize.py` uses `recompute_derived_title` from `src/talktoharnesses/django/search_materialize.py` and `ItemOrderAllocator` from `src/talktoharnesses/django/_materialize_handlers.py`.
- `src/talktoharnesses/django/models.py`, `src/talktoharnesses/django/migrations/0010_turn_copied.py` (`TurnRecord.copied`), which `_query_turn_summaries` and `_conversation_usage` in `src/talktoharnesses/django/persistence.py` leave out
- `src/talktoharnesses/django/api/routes.py`, `src/talktoharnesses/django/api/schemas.py` (`fork_conversation`, `ForkConversationBody`), `src/talktoharnesses/client.py` (`fork_conversation`)
- `src/talktoharnesses/domain/projections.py` and `src/talktoharnesses/django/projections.py` (`TurnProjection.copied`, `order_index`)

## Test evidence

- `tests/unit/application/test_conversation_fork.py` (`test_a_fork_follows_its_session_before_its_first_prompt`, for subscribing again after seeding)
- `tests/test_fork_persistence.py`
- `tests/unit/django/test_api_fork.py` (`test_first_turn_completes_after_the_fork_request_returns` forks over HTTP and verifies the first turn completes after the response returns.)
- `tests/unit/test_client.py` (`test_fork_conversation_is_keyed_and_outlasts_the_seed`)

## Related

- [Export and import transcripts](export-and-import-transcripts.md)
- [Persistent conversations](../capabilities/persistent-conversations.md)
- [HTTP API map](../maps/http-api.md)
