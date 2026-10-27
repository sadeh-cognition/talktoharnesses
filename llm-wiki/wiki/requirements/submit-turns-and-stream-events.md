---
type: requirement
title: Submit Turns and Stream Events
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/conversations
  - capability/http
  - status/implemented
last_verified: 2026-10-26
verified_against_commit: acd543e6115fe70d96b07f66f430958820aba2ec
sources:
  - raw/engineering/adr-0002-event-sequencing.md
---

# Submit Turns and Stream Events

## Intent

An owner can submit an idempotent turn and observe committed events in conversation-local order, including after reconnect.

## Current behavior

`POST /conversations/{id}/turns` accepts a prompt, optional model override, and `Idempotency-Key`. The command is persisted and executed by the conversation's runtime. Submitting, editing and cancelling a queued prompt, and resolving an interaction, rerun from a fresh snapshot, up to three times, when a worker commit (a closed session, process events) lands between their read and commit; before, the client got `409 optimistic_conflict`, for example on a turn submitted right after a harness switch. `GET /conversations/{id}/events` is an SSE stream. `Last-Event-ID` replays from the conversation sequence. Deltas buffer at most 50 ms and publish only after commit.

Every split applies a turn's model override to that turn only; the next turn without one returns to the harness's model. Claude Code switches its SDK client's model, Codex names the model on `turn/start` and names the thread's own model again on the next turn, and Grok calls ACP `session/set_model`, failing the turn's submit with `provider_incompatible` when Grok rejects the model. Grok answers a switch with a `config_option_update` session update, which the shared ACP allowlist (Grok and Cursor) now accepts and the normalizers ignore. Cursor, OpenCode, Muse and Prime Agent already applied overrides. Since 2026-10-26 Codex, Grok, Muse and Prime Agent track the session's own model and the one it runs on the same way (`TurnModels` in `tth-types/src/tth_types/turn_model.py`): a started or resumed session's baseline is the model it reports, else the configured one, because the configured model may be an alias the provider reports resolved (Prime Agent turns `claude-sonnet-4-5` into `anthropic/claude-sonnet-4-5`) and switching to it would fail or change the model on every resumed turn (Muse, which switches a resumed session to the configured model, takes that model as the baseline once the switch succeeds, and Prime Agent falls back only to a configured `provider/model` it can switch back to); an empty turn model names none; an override on a session whose model is unknown fails its submit with `provider_incompatible` instead of staying in place (Muse and Prime Agent left it silently before), and Prime Agent first reads its state again, since a session opened before its model was set may have settled on one since. Grok, Muse and Prime Agent also switch an overridden session back before they close, unless a turn is still running or the process has already exited; an override still in place when a runtime ends (always on Codex, which takes a model only with a turn; on the others after a close mid-turn, a forced termination or a crash) becomes the resumed session's baseline, a known gap until the proxy carries the baseline across runtimes. A worker that settles a delivered interaction answer rebases on a fresh snapshot when the turn's next events commit first; before, the conflict marked the delivered answer's outcome unknown. Grok and Cursor deduplicate ACP updates by stream offset per process: a session resumed in a new process numbers its offsets in a new epoch, because its `session/load` replay need not match the old stream's length, and before, every Cursor update after a resume collided with an offset the old process had seen and was dropped, so resumed turns completed empty. `assistant_message_completed` carries an optional `model`: the model the provider reports wrote the message, filled by Claude Code and OpenCode (as `providerID/modelID`) and absent where the provider reports none.

## Gap

No gap remains against the event-sequencing contract.

## Acceptance criteria

- Submit is idempotent for a repeated key on the same conversation.
- One active turn at a time; additional prompts may queue.
- SSE events use the conversation sequence as id.
- Reconnect with `Last-Event-ID` does not reorder committed events.
- Uncommitted delta batches may be lost on crash.

## Implementation evidence

- `src/talktoharnesses/application/service.py` (`submit_turn`, `replay_events`)
- `src/talktoharnesses/application/delta_batcher.py`
- `src/talktoharnesses/django/api/sse.py`
- `src/talktoharnesses/django/api/routes.py`
- `tth-claude/src/tth_claude/harness/adapter.py`, `tth-codex/src/tth_codex/harness/adapter.py`, `tth-grok/src/tth_grok/harness/adapter.py`, `tth-muse/src/tth_muse/harness/adapter.py`, `tth-prime-agent/src/tth_prime_agent/harness/adapter.py`, `tth-types/src/tth_types/turn_model.py` (per-turn model)
- `tth-types/src/tth_types/events.py` (`AssistantMessageCompletedPayload.model`), `tth-claude/src/tth_claude/harness/normalizer.py`, `tth-opencode/src/tth_opencode/harness/normalizer.py`

## Test evidence

- `tests/property/test_event_ordering.py`
- `tests/property/test_one_active_turn.py`
- `tests/e2e/test_phase5_api_gate.py`
- `tests/e2e/test_phase10_definition_of_done.py`
- `tests/unit/django/test_sse.py`
- `test_turn_model_override_*` in `tth-claude/tests/harness/test_adapter.py`, `tth-codex/tests/harness/test_adapter.py`, `tth-grok/tests/harness/test_adapter.py` and `tth-prime-agent/tests/harness/test_adapter.py`; `tth-types/tests/test_turn_model.py`; the restore-on-close and unknown-model tests in `tth-muse/tests/test_muse.py`, `tth-grok/tests/harness/test_adapter.py` and `tth-prime-agent/tests/harness/test_adapter.py`
- `test_completed_message_names_the_model_that_wrote_it` in `tth-claude/tests/harness/test_normalizer.py` and `tth-opencode/tests/harness/test_normalizer.py`
- `tests/live/gate.py` (`exercise_model_override`), checked against the provider's session records (`tests/live/native_records.py`) on Codex, Grok, Muse and Prime Agent

## Related

- [Persistent conversations and turns](../capabilities/persistent-conversations.md)
- [Conversation event](../domain/conversation-event.md)
- [Event sequencing decision](../decisions/event-sequencing.md)
- [HTTP and SSE API](../interfaces/http-and-sse-api.md)
