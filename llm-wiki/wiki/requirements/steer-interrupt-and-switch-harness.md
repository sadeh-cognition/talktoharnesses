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
last_verified: 2026-10-25
verified_against_commit: bfb0cc75b994781cc6424c00a03e934531c0cadc
---

# Steer, Interrupt, and Switch Harness

## Intent

An owner can steer a running turn when the adapter supports it, interrupt work, and switch a conversation to another owned harness while keeping one conversation identity.

## Current behavior

`POST .../steer`, `POST .../interrupt`, and `POST .../switch` enqueue durable commands. Steer fails closed when `supports_steer` is false. Interrupt is published for adapters that implement it. Switch validates the target harness (a probe, and a model and mode it advertises; a Cursor model with parameters, such as `composer-2.5[fast=false]`, matches its model id, as effort lookup already did, and before 2026-10-17 every such switch failed `provider_incompatible`), closes the active binding, and opens a new binding on the same conversation. The new session is seeded with the retained transcript in one hidden turn, which a switch, a transcript import and a post-retention rotation share. The seed frames the transcript as context the model must not act on and asks for the reply `ready`; before, it sent the bare transcript, which a real model (Codex) read as requests to carry out, so it asked to run a command and the seed was rejected. The seed has its own budget (`handoff_seed_timeout`, 300 s), since a long conversation's seed is a full model turn; before, it shared the 60 s start budget and a switch of a long OpenCode conversation timed out.

A steer that arrives with no tool call left to deliver it after is run by Prime Agent and Muse Code as a run or native turn of its own, once the steered one ends: Prime Agent 0.7.1 queues it (`session_action_update`), sends `agent_end` and starts another run with the steer as its user message; Muse Code 1.4.12-R6909.1 completes the native turn and starts one whose `turnId` is the steer's command id. Both adapters hold the TTH turn open past that end while a steer they sent is undelivered, and carry the steer's run into the turn; a steer delivered inside the run (after a tool call) does not hold it, an interrupted or failed turn ends at once, and a held turn ends when the host goes idle without running the steer or refuses it (Muse's `turn/steer` must answer `accepted`, else the steer is queued). Before 2026-10-23 both ended the turn at the first end: Prime Agent's steer reply landed on the next turn, and Muse's steer turn was dropped.

Since 2026-10-23 Claude Code and OpenCode publish steer too. Claude Code queues a message sent mid-turn and, after the next tool result, hands it to the model in a form the model ignored in every live probe (CLI 2.1.88), so the adapter holds the steer and gives it to the model through its PostToolUse hook (`additionalContext`) after the next tool result; a turn that ends first runs the steer as its next query, and the turn's usage adds up both queries while its cost is the last result's running total. OpenCode 1.18.19 answers a message posted to the busy session (`prompt_async`) in the same busy period, with an assistant message whose parent is the steer, so the adapter posts the steer with the turn's model, agent and variant; a steer that lands as the session idles holds the turn until the next idle. Grok and Cursor (ACP) do not publish steer.

A switch commits against the conversation version it was prepared at. The outgoing runtime can commit meanwhile (a `provider_silence` warning while the candidate is seeded), so on a version conflict the switch reads the conversation again and commits on the new version, three commits in all (at most two retries), only when nothing changed but what committing events moves (the version, the event sequence, the update time, and the outgoing session's dedupe state, which the switch resets) and the retained handoff is still the one seeded; any other change, such as an archive or another accepted switch, still fails the switch. The handoff is compared by its message and tool counts and its highest turn and item indexes (`read_retained_handoff_mark`), which change whenever a turn adds rows or retention deletes them, so a retry does not reload the whole transcript under the row lock. Accepting a switch, running it, and archiving or deleting a conversation all wait on one idle check, `conversation_busy` in `src/talktoharnesses/domain/transitions.py`. Before 2026-10-25 such a warning failed a Cursor gate's switch with `optimistic_conflict`.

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
- `src/talktoharnesses/application/command_processor.py` (`_execute_switch`, `_reprepare_switch`)
- `src/talktoharnesses/remote/adapter.py`
- `tth-*/src/tth_*/harness/adapter.py`
- `tth-*/src/tth_*/harness/compatibility.py`
- `tth-opencode/src/tth_opencode/harness/normalizer.py` (`_session_error`)
- `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py` (`steer_sent`, held `agent_end`)
- `tth-muse/src/tth_muse/harness/normalizer.py` (`steer_sent`, held `turn/completed`)
- `tth-claude/src/tth_claude/harness/adapter.py` (`steer`, `_post_tool_use`, `_consume_response`)
- `tth-opencode/src/tth_opencode/harness/adapter.py` (`steer`) and `normalizer.py` (`steer_sent`)

## Test evidence

- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tests/e2e/test_phase8_switch_gate.py`
- `tests/unit/application/test_switch_harness.py` (`test_switch_commits_over_a_warning_committed_while_seeding`, `test_switch_fails_over_any_other_change_committed_while_seeding`, `test_switch_rejects_candidate_when_prepared_version_changes`); `tests/test_phase8_persistence.py` checks the persisted handoff mark against the handoff it stands for
- `tests/live/test_split_switch_sandbox_echo.py` (Claude Code to OpenCode across sandbox scopes and images, echo adapters)
- `tests/live/gate.py` (`exercise_switch` and `exercise_import`: a real provider takes the handoff seed and recalls the conversation; `exercise_steer`: the steered turn's reply must carry the steer's token)
- `tests/unit/live/test_gate.py` (`test_steer_fails_when_the_turn_only_completed`, `test_steer_fails_when_it_was_queued_as_a_new_turn`)
- `tests/unit/remote/test_remote_adapter.py`
- `tth-*/tests/test_adapter_conformance.py`
- `tests/live/test_*_live.py`
- `tth-opencode/tests/harness/test_normalizer.py` (`test_session_error_ends_the_turn_an_abort_as_interrupted`)
- `tth-prime-agent/tests/harness/test_normalizer.py` (`test_a_queued_steer_run_belongs_to_the_steered_turn`)
- `tth-muse/tests/test_muse.py` (`test_a_steer_muse_runs_as_its_own_native_turn_belongs_to_the_steered_turn`)
- `tth-claude/tests/harness/test_adapter.py` (`test_a_steer_runs_as_the_next_query_of_a_turn_without_tools`, `test_a_steer_reaches_the_model_through_the_next_tool_result`)
- `tth-opencode/tests/harness/test_normalizer.py` (`test_a_steer_posted_as_the_session_idles_runs_in_the_turn`)

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Turn and command](../domain/turn-and-command.md)
- [Create and manage conversations](create-and-manage-conversations.md)
