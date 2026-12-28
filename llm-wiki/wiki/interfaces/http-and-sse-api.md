---
type: interface
title: HTTP and SSE API
status: implemented
audiences:
  - developer
tags:
  - type/interface
  - capability/http
  - status/implemented
last_verified: 2026-11-19
verified_against_commit: 3ed2966
---

# HTTP and SSE API

Django Ninja serves the versioned API at `/api/v1`. Schemas live with the routes. Handlers call `TalkToHarnessesService` and do not own harness processes.

## Unauthenticated

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness, and since 2026-12-28 when the process started (`started_at`, a date-time; `HealthProjection`): what a harness advertised in a probe before then may be out of date, as after an upgrade |
| `GET` | `/ready` | Database and service readiness |
| `GET` | `/docs`, `/openapi.json` | OpenAPI |

## Authenticated clusters

Harnesses, conversations, turns, queue, steer, interrupt, switch, runtime close (`POST /conversations/{id}/runtime/close`, 204; 409 `conversation_busy` while a turn, activity or switch is in flight or the runtime is held by another worker; `?release_sandbox=true` also stops the conversation's sandbox scope, keeping volumes, unless another runtime in the process uses it), interactions, approval rules, audits, search, retention, transcript export/import, token rotate/revoke, and `GET /conversations/{id}/events` SSE.

Two reads span conversations. `POST /turns/query` takes `conversation_ids`
(at least one; more than 1000 is 422 `invalid_state`), the keyset `before`/`before_id`, `since`, `statuses`,
`harness_kinds`, `text` (case-insensitive substring of the turn's
prompt; an empty filter list matches nothing), `text_before` (search only the
prompt's part before this marker's first occurrence, leaving out context the
client appended) and `limit` (1 to 200), and
returns `TurnSummaries` (`items`, `has_more`) ordered `created_at DESC, id
DESC`; each summary names its conversation's title (`conversation_title`,
as the conversation's shell does) and its usage's cost as a decimal, null
when unset or not a finite decimal. `GET /conversations/usage?ids=` (at most 200, else 422
`invalid_state`) returns one `ConversationUsage` per owned, non-deleted
conversation: turn count, first turn time, summed
`tokens`, `costs` per currency (decimal strings) and `uncosted_tokens` (rows
whose cost is unset or does not parse). It is registered before
`GET /conversations/{id}`. Both read the turn, message, tool and usage
projection rows in a fixed number of queries and change no state.

`GET /conversations/{id}/turns/{turn_id}/model-calls` returns the turn's
`TurnModelCalls`: what its harness sent its model on each call, as the
harness's own records show. `status` is `recorded`, `not_recorded` (the
harness keeps no records TTH reads) or `unavailable` (the turn is still
running or its records were not read), with a `reason`; a recorded turn's
`capture` lists its calls and every section they sent once, with its length
and the call of the conversation that sent it first (`first_turn_id`,
`first_call_index`), but not its text.
`GET /conversations/{id}/turns/{turn_id}/model-calls/{index}/sections` returns
one call's section texts (`ModelCallSections`). An unknown conversation, a
turn not in it, or a call not recorded is 404 `not_found`. See
[Model call capture](model-call-capture.md).

SSE uses `text/event-stream`, `Last-Event-ID` as conversation sequence, `Cache-Control: no-cache`, and `X-Accel-Buffering: no`.

## Related

- [HTTP API map](../maps/http-api.md)
- [Django HTTP and SSE surface](../capabilities/django-http-sse.md)
- [Official HTTP client interface](official-http-client.md)
- [Python application facade](python-application-facade.md)
- [Model call capture](model-call-capture.md)
