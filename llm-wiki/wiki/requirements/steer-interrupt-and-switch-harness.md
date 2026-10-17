---
type: requirement
title: Steer, Interrupt, and Switch Harness
status: implemented
audiences:
  - product
  - developer
tags:
  - type/requirement
  - capability/adapters
  - status/implemented
last_verified: 2026-10-11
verified_against_commit: bc3e7f5f57c92f3e734a8340367f9d17d2e76ea4
---

# Steer, Interrupt, and Switch Harness

## Intent

An owner can steer a running turn when the adapter supports it, interrupt work, and switch a conversation to another owned harness while keeping one conversation identity.

## Current behavior

`POST .../steer`, `POST .../interrupt`, and `POST .../switch` enqueue durable commands. Steer fails closed when `supports_steer` is false. Interrupt is published for adapters that implement it. Switch validates the target harness (a probe, and a model and mode it advertises; a Cursor model with parameters, such as `composer-2.5[fast=false]`, matches its model id, as effort lookup already did, and before 2026-10-17 every such switch failed `provider_incompatible`), closes the active binding, and opens a new binding on the same conversation. The new session is seeded with the retained transcript in one hidden turn, which a switch, a transcript import and a post-retention rotation share. The seed frames the transcript as context the model must not act on and asks for the reply `ready`; before, it sent the bare transcript, which a real model (Codex) read as requests to carry out, so it asked to run a command and the seed was rejected. The seed has its own budget (`handoff_seed_timeout`, 300 s), since a long conversation's seed is a full model turn; before, it shared the 60 s start budget and a switch of a long OpenCode conversation timed out.

OpenCode 1.18 reports an abort that lands before any output as `session.error` with `MessageAbortedError`. The OpenCode normalizer ends the root session's turn on it, as `turn_interrupted` for an abort and `turn_failed` (carrying the error name and message) for any other error; a subagent session's error stays in that subagent. Before, the event was rejected as unsupported, the split's event stream reconnected, and the interrupted turn never reached a terminal event.

## Gap

No gap remains against adapter-owned capability flags. Nested activity is unpublished for adapters that do not emit `activity_started`.

When the OpenCode adapter's event stream drops on an event it cannot normalize, it reconnects and resyncs, but a terminal event that arrived meanwhile is not recovered, so the turn can hang. Handling `session.error` removes the known trigger; the resync itself is unchanged.

## Acceptance criteria

- Steer is rejected when the adapter does not support it.
- Interrupt stops the in-flight turn through the adapter and records command settlement.
- Switch keeps one conversation id, one active binding, and continues event sequence.
- Unsupported operations fail closed rather than no-op success.

## Implementation evidence

- `tth-muse/src/tth_muse/harness/` (Muse Code MSP integration)

- `src/talktoharnesses/application/service.py` (`steer`, `interrupt`, `switch_harness`)
- `src/talktoharnesses/remote/adapter.py`
- `tth-*/src/tth_*/harness/adapter.py`
- `tth-*/src/tth_*/harness/compatibility.py`
- `tth-opencode/src/tth_opencode/harness/normalizer.py` (`_session_error`)

## Test evidence

- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tests/e2e/test_phase8_switch_gate.py`
- `tests/live/test_split_switch_sandbox_echo.py` (Claude Code to OpenCode across sandbox scopes and images, echo adapters)
- `tests/live/gate.py` (`exercise_switch` and `exercise_import`: a real provider takes the handoff seed and recalls the conversation)
- `tests/unit/remote/test_remote_adapter.py`
- `tth-*/tests/test_adapter_conformance.py`
- `tests/live/test_*_live.py`
- `tth-opencode/tests/harness/test_normalizer.py` (`test_session_error_ends_the_turn_an_abort_as_interrupted`)

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Turn and command](../domain/turn-and-command.md)
- [Create and manage conversations](create-and-manage-conversations.md)
