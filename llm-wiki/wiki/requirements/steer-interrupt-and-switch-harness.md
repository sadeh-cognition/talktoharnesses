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
last_verified: 2026-11-05
verified_against_commit: 9ce489146fc00e4259c039a2fe3297b826e88c22
---

# Steer, Interrupt, and Switch Harness

## Intent

An owner can steer a running turn when the adapter supports it, interrupt work, and switch a conversation to another owned harness while keeping one conversation identity.

## Current behavior

`POST .../steer`, `POST .../interrupt`, and `POST .../switch` enqueue durable commands. Steer fails closed when `supports_steer` is false. Interrupt is published for adapters that implement it. Switch validates the target harness (a probe, and a model and mode it advertises; a Cursor model with parameters, such as `composer-2.5[fast=false]`, matches its model id, as effort lookup already did, and before 2026-10-17 every such switch failed `provider_incompatible`), closes the active binding, and opens a new binding on the same conversation. The new session is seeded with the retained transcript in one hidden turn, which a switch, a transcript import and a post-retention rotation share. The seed frames the transcript as context the model must not act on and asks for the reply `ready`; before, it sent the bare transcript, which a real model (Codex) read as requests to carry out, so it asked to run a command and the seed was rejected. The seed has its own budget (`handoff_seed_timeout`, 300 s), since a long conversation's seed is a full model turn; before, it shared the 60 s start budget and a switch of a long OpenCode conversation timed out.

A steer that arrives with no tool call left to deliver it after is run by Prime Agent and Muse Code as a run or native turn of its own, once the steered one ends: Prime Agent 0.7.1 queues it (`session_action_update`), sends `agent_end` and starts another run with the steer as its user message; Muse Code 1.4.12-R6909.1 completes the native turn and starts one whose `turnId` is the steer's command id. Both adapters hold the TTH turn open past that end while a steer they sent is undelivered, and carry the steer's run into the turn; a steer delivered inside the run (after a tool call) does not hold it, an interrupted or failed turn ends at once, and a held turn ends when the host goes idle without running the steer or refuses it (Muse's `turn/steer` must answer `accepted`, else the steer is queued). Before 2026-10-23 both ended the turn at the first end: Prime Agent's steer reply landed on the next turn, and Muse's steer turn was dropped.

Since 2026-10-23 Claude Code and OpenCode publish steer too. Claude Code sends a steer to the CLI as a real user message (since 2026-10-31, CLI 2.1.316, the floor), marked `client_composed` so the CLI neither runs a leading `/` as a command nor expands an `@path`; the model gets it after the next tool result, or as a native turn of its own when the turn ends first. Every user message, prompt and steer, carries a uuid the adapter gives it, and the CLI reports each one's lifecycle under that uuid in `command_lifecycle` frames (`queued`, `started`, `completed`, `cancelled`). A turn ends when the CLI reports each of its messages ended: a native turn's result is held while any still runs, the turn continues when the CLI starts a steer's native turn, and its usage adds up every native turn while its cost is the last result's running total. An interrupt while a result is held ends the turn on that result; an interrupt sent while a new turn waits for leftovers ends that turn before its prompt reaches the CLI; a steer whose send fails is not awaited. A message an interrupted or failed turn leaves still runs as a native turn: the adapter interrupts it once when the CLI reports it started, and the PreToolUse hook denies every tool call outside a turn, in every mode. Two bounds cover a CLI that stops reporting: a held result ends its turn after 30 s without reports, and a new turn whose leftovers do not end within 60 s retires the session with `protocol_error` instead of starting; a CLI that reports no lifecycle at all has each result end its turn, and since 2026-11-05 a new turn waits at most 5 s for such a CLI's leftovers before it starts, instead of retiring the session (nothing would ever end them). A close while an interrupt is in flight answers that interrupt; only a caller that is itself cancelled sees the cancellation. Raw CLI frames are validated strictly at the boundary: a malformed frame or content block fails the session with `unsupported_native_event`, and a conversation reset (for example `/clear` in a prompt) fails it with `protocol_error`. Ownership: `TurnLifecycle` owns a turn's messages, held result, leftovers, interrupt and deadlines; `native_frames` reads the pinned SDK's raw message stream (the SDK client drops lifecycle frames) and validates each frame. Before 2026-10-31 the adapter delivered steers through its PostToolUse hook (CLI 2.1.316's model refuses that as a prompt injection) and matched `--replay-user-messages` echoes by text. OpenCode 1.18.19 answers a message posted to the busy session (`prompt_async`) in the same busy period, with an assistant message whose parent is the steer, so the adapter posts the steer with the turn's model, agent and variant; a steer that lands as the session idles holds the turn until the next idle. Grok and Cursor (ACP) do not publish steer.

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
- `tth-claude/src/tth_claude/harness/adapter.py` (`submit`, `steer`, `interrupt`), `lifecycle.py` (`TurnLifecycle`), `native_frames.py` (`native_transport`, `parse_native_frame`), `schemas.py` (`ClaudeCommandLifecycle`, `ClaudeContentBlock`) and `rtk_hook.py` (`build_pre_tool_use_hook`)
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
- `tth-claude/tests/harness/test_lifecycle.py` (`test_a_steer_goes_to_the_cli_as_a_user_message`, `test_a_steer_the_cli_runs_as_its_next_native_turn_stays_in_the_turn`, `test_an_interrupt_between_native_turns_ends_the_turn_with_its_cost`, `test_steers_left_by_an_interrupt_share_one_stop`, `test_an_interrupt_while_a_submit_waits_for_a_drain_interrupts_the_new_turn`, `test_a_drain_deadline_retires_the_session_before_late_output`, `test_a_cli_that_reports_no_lifecycle_ends_each_turn_on_its_result`, `test_close_during_a_public_interrupt_answers_it`), `tth-claude/tests/harness/test_turn_lifecycle.py` (`test_a_held_result_continues_when_the_turn_runs_another_native_turn`, `test_leftover_messages_of_one_native_turn_share_one_stop`, `test_a_drain_deadline_raises_a_protocol_error`, `test_a_cli_without_lifecycle_reports_holds_the_next_turn_only_briefly`), `tth-claude/tests/harness/test_native_frames.py` (`test_malformed_content_is_rejected_before_projection`, `test_raw_stream_preserves_lifecycle_usage_and_unknown_frame_policy`, `test_a_conversation_reset_fails_the_session_plainly`), `tth-claude/tests/harness/test_rtk_hook.py` (`test_pre_tool_use_hook_denies_every_tool_outside_a_turn`) and `tth-claude/tests/harness/test_session_grants_and_modes.py` (`test_accept_edits_denies_file_edits_outside_a_turn`)
- `tth-opencode/tests/harness/test_normalizer.py` (`test_a_steer_posted_as_the_session_idles_runs_in_the_turn`)

## Related

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Turn and command](../domain/turn-and-command.md)
- [Create and manage conversations](create-and-manage-conversations.md)
