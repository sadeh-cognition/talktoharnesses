---
type: architecture
title: Persistence and Event Sequencing
status: implemented
audiences:
  - developer
tags:
  - type/architecture
  - audience/developer
last_verified: 2026-11-19
verified_against_commit: 3ed2966
---

# Persistence and Event Sequencing

The relational database is authoritative. Django ORM implements the `Persistence` protocol. Conversations, turns, messages, interactions, activities, process records, usage, and an append-only event log are stored together.

Each conversation allocates a monotonically increasing sequence in the same transaction that persists normalized state and `ConversationEvent`. Uniqueness on `(conversation_id, sequence)` rejects duplicates. Streaming deltas buffer at most 50 ms and publish only after commit. SSE replay uses that sequence.

A runtime refuses to execute a turn when no persistence implementation is configured.

What a turn's harness sent its model on each call is stored beside the
conversation, never in the event log, which streams to every client: one row
per turn, one per model call (the digests it sent and its usage) and one per
section and conversation, whose text is kept once. Conversation deletion
cascades to all three; retention pruning removes the pruned turns' calls and
moves the sections they sent first to the next call that sends them. See
[Model call capture](../interfaces/model-call-capture.md).

## Related

- [Persistence decision](../decisions/persistence.md)
- [Event sequencing decision](../decisions/event-sequencing.md)
- [Conversation event](../domain/conversation-event.md)
- [Submit turns and stream events](../requirements/submit-turns-and-stream-events.md)
- [Model call capture](../interfaces/model-call-capture.md)
