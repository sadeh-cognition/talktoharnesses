---
type: interface
title: Python Application Facade
status: implemented
audiences:
  - developer
tags:
  - type/interface
  - audience/developer
last_verified: 2026-11-19
verified_against_commit: 3ed2966
---

# Python Application Facade

`TalkToHarnessesService` is the asynchronous facade over persistence, adapters, and durable commands. Django routes and custom hosts should use this type rather than provider adapters or ORM models.

Public application exports are `TalkToHarnessesService`, `Persistence`, `CommittedEventBroker`, `CommittedEventPublisher`, `ConversationWakeup`, and `StreamingTextRedactor`.

The service requires a persistence implementation to execute turns. It owns command processing, worker coordination, interaction brokering, search, retention preview, transcript import/export, and committed event publish.

Two owner-scoped reads span conversations: `query_turn_summaries(owner_id,
TurnSummaryQuery)` returns `TurnSummaries`, and `conversation_usage(owner_id,
ids)` returns a `ConversationUsage` per owned, non-deleted conversation (at
most 200 ids). The service bounds the ids of both, and of
`list_conversations`, with one check (`check_id_count`, `invalid_state`): at
most 1000 for a turn query, 200 otherwise. The turn-summary and
conversation-usage models live in `domain/turn_summaries.py` and are exported
from `talktoharnesses.domain`.
`TurnUsageProjection` is `TokenCounts` with a cost and currency, `UsageRecord`
adds its turn and conversation ids, and `ConversationUsage` sums tokens as
`TokenCounts`. `Persistence` declares both; the Django persistence reads the
projection rows and sums costs with `Decimal` in
`application/usage_totals.py`, which the in-memory test double shares.

`get_turn_model_calls(owner_id, conversation_id, turn_id)` returns the
turn's `TurnModelCalls`, and `get_model_call_sections(owner_id,
conversation_id, turn_id, index)` one call's `ModelCallSections`
([Model call capture](model-call-capture.md)). `Persistence` declares
`record_turn_model_calls`, which stores what the turn's adapter answered once
the turn ended, `get_turn_model_calls` and `get_model_call_sections`; the
command processor reads the adapter and records the answer in the background
after the turn's terminal events are committed (`application/model_calls.py`).

## Related

- [Layered architecture](../architecture/layered-architecture.md)
- [HTTP and SSE API](http-and-sse-api.md)
- [Persistent conversations and turns](../capabilities/persistent-conversations.md)
