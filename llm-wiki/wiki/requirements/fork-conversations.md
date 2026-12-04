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
last_verified: 2026-12-04
verified_against_commit: 97ec6fb7aff5937dd1ce4f423733c3623f625cd4
sources:
  - raw/product/fork-conversations-requirements.md
---

# Fork Conversations

## Intent

An owner can fork a conversation: a new conversation that begins with a copy of its history up to the fork and then goes its own way. Neither conversation changes the other afterwards. The approved [requirements](../../raw/product/fork-conversations-requirements.md) hold the request and the resolutions taken while building.

## Current behavior

`POST /conversations/{conversation_id}/fork` with `{"harness_id", "approval_subject"}` answers `201` with the new conversation's snapshot. The copy is the source's retained messages and tool results of the turns that have ended in any way, in order, under new turn, message and tool ids; a turn still queued, running or waiting is left out, with every row of it. System messages, which no transcript carries either, are left out. The source is read in one transaction and is not changed; it may be archived or busy.

The fork is created as an [import](export-and-import-transcripts.md) is: a candidate session starts on the named harness, is told the rendered handoff in one seeding turn (nothing, for a source without ended turns), and the conversation, its copied rows as completed turns, its binding and one `transcript_imported` event are committed together. The copied history is not limited to a transcript document's 5,000 entries. A failed seed closes the candidate and creates nothing.

The fork has its own binding, native session, turns and event log, and no link to its source: TalkToHarnesses stores none. It has no manual title; `title_derived` comes from the first prompt it received itself, and from its earliest copied prompt until then, so a new fork is titled as its source's first prompt and takes its own title with its first turn. `approval_subject`, when given, is the fork's.

An `Idempotency-Key` works as for an import, per source: a retry returns the fork the first attempt made, without reading the source again, and a retry naming another harness is an idempotency conflict. The official client's `fork_conversation` sends a key (a generated one when none is given) and waits at least `IMPORT_TIMEOUT_SECONDS`.

`transcript_imported` carries `turn_ids`, the copied turns in conversation order (empty on events stored before the field existed), for imports and forks alike. `TurnProjection` carries `copied` (from `TurnRecord.copied`) so snapshot-only readers can identify copied turns without replaying the log. `MessageProjection` and `ToolProjection` carry `order_index`, the place of a row among its turn's messages and tools; a copied turn's rows share one timestamp, so it is their only order.

A copied turn is marked (`TurnRecord.copied`, migration 0010) as history the conversation began with rather than a turn it ran. The conversation shows it, exports it and hands it off as any turn, but `POST /turns/query` and `GET /conversations/usage` leave it out, so a client that lists the turns agents ran, or counts them, does not see a source's turns again under each fork. This holds for imports from this change on; turns imported before it are not marked.

## Gap

A fork copies every ended turn; forking up to an earlier turn is not built. This is not a provider-native thread fork, which stays out of scope: the fork's session knows the history as the handoff tells it, without the source session's hidden state. Seeding is a full model turn, so a fork takes as long as one.

## Acceptance criteria

- Forking creates a new owned conversation on the given harness with the source's ended turns copied in order under new ids.
- A turn that has not ended is not copied.
- The source is unchanged and stays usable; the fork has its own native session.
- The fork is titled by its first copied prompt until it receives one of its own.
- A keyed retry returns the first fork; an unknown or foreign source is not found.
- `transcript_imported` names the copied turns, and message and tool projections carry `order_index`.
- Copied turns are left out of turn summaries and of a conversation's turn count.

## Implementation evidence

- `src/talktoharnesses/application/service.py` (`fork_conversation`, `_seeded_once`, `_seed_conversation`, which `import_transcript` shares)
- `src/talktoharnesses/application/transcripts.py` (`copied_handoff`)
- `src/talktoharnesses/application/persistence.py`, `src/talktoharnesses/django/persistence.py` (`read_retained_handoff(..., ended_only=True)`)
- `src/talktoharnesses/django/materialize.py` (`_recompute_derived_title`)
- `src/talktoharnesses/django/models.py`, `migrations/0010_turn_copied.py` (`TurnRecord.copied`), which `_query_turn_summaries` and `_conversation_usage` in `django/persistence.py` leave out
- `src/talktoharnesses/django/api/routes.py`, `schemas.py` (`fork_conversation`, `ForkConversationBody`), `src/talktoharnesses/client.py` (`fork_conversation`)
- `tth-types/src/tth_types/events.py` (`TranscriptImportedPayload.turn_ids`), `src/talktoharnesses/domain/models.py` and `src/talktoharnesses/django/projections.py` (`order_index`)

## Test evidence

- `tests/unit/application/test_conversation_fork.py`
- `tests/test_fork_persistence.py`
- `tests/unit/django/test_api_fork.py`
- `tests/unit/test_client.py` (`test_fork_conversation_is_keyed_and_outlasts_the_seed`)

## Related

- [Export and import transcripts](export-and-import-transcripts.md)
- [Persistent conversations](../capabilities/persistent-conversations.md)
- [HTTP API map](../maps/http-api.md)
