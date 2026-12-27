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
last_verified: 2026-12-27
verified_against_commit: d8933f0d61fe141804375d56de58ce682e42ea14
---

# Steer, Interrupt, and Switch Harness

## Intent

An owner can steer a running turn when the adapter supports it, interrupt work, and switch a conversation to another owned harness while keeping one conversation identity.

## Current behavior

`POST .../steer`, `POST .../interrupt`, and `POST .../switch` enqueue durable commands. Steer fails closed when `supports_steer` is false. Interrupt is published for adapters that implement it. Switch validates the target harness (a probe, and a model and mode it advertises; a Cursor model with parameters, such as `composer-2.5[fast=false]`, matches its model id, as effort lookup already did, and before 2026-10-17 every such switch failed `provider_incompatible`), closes the active binding, and opens a new binding on the same conversation. The new session is seeded with the retained transcript in one hidden turn, which a switch, a transcript import and a post-retention rotation share. The seed frames the transcript as context the model must not act on and asks for the reply `ready`; before, it sent the bare transcript, which a real model (Codex) read as requests to carry out, so it asked to run a command and the seed was rejected. The seed has its own budget (`handoff_seed_timeout`, 300 s), since a long conversation's seed is a full model turn; before, it shared the 60 s start budget and a switch of a long OpenCode conversation timed out.

A steer that arrives with no tool call left to deliver it after is run by Prime Agent and Muse Code as a run or native turn of its own, once the steered one ends: Prime Agent 0.7.1 queues it (`session_action_update`), sends `agent_end` and starts another run with the steer as its user message; Muse Code 1.4.12-R6909.1 completes the native turn and starts one whose `turnId` is the steer's command id. Both adapters hold the TTH turn open past that end while a steer they sent is undelivered, and carry the steer's run into the turn; a steer delivered inside the run (after a tool call) does not hold it, an interrupted or failed turn ends at once, and a held turn ends when the host goes idle without running the steer or refuses it (Muse's `turn/steer` must answer `accepted`, else the steer is queued). Before 2026-10-23 both ended the turn at the first end: Prime Agent's steer reply landed on the next turn, and Muse's steer turn was dropped.

Since 2026-10-23 Claude Code and OpenCode publish steer too. Claude Code sends a steer to the CLI as a real user message (since 2026-10-31, CLI 2.1.316), marked `client_composed` so the CLI neither runs a leading `/` as a command nor expands an `@path`; the model gets it after the next tool result, or as a native turn of its own when the turn ends first. Every user message, prompt and steer, carries a uuid the adapter gives it, and the CLI reports each one's lifecycle under that uuid in `command_lifecycle` frames (`queued`, `started`, and the states that end the message: `completed`, `cancelled`, and, for one the CLI never runs, `discarded` and `refused`; a message may skip `queued` or `started`, or never be reported ended). Each native turn's result names the messages it took in (`user_message_uuids`, or on some error results only the last of them, in `user_message_uuid`): the one that started it, reported `completed` after the result, and any handed over while it ran, reported `completed` just before it. The next result settles a message already reported `completed` whether it names it or not (it lists 64 at most, and an interrupted or error result may list none), so a message the CLI has already ended is never left over for the next turn to wait on. A turn ends on the result that leaves it no message; one whose messages the CLI all dropped (`cancelled`, `discarded` or `refused`) gets no result and fails with `provider_error` (a prompt withdrawn before it starts, for one). A native turn's result is held while any other message remains, the turn continues when the CLI starts a steer's native turn, and its usage adds up every native turn while its cost is the last result's running total. An interrupt while a result is held ends the turn on that result; an interrupt sent while a new turn waits for leftovers ends that turn before its prompt reaches the CLI; a steer whose send fails is not awaited, and ends the turn if the CLI dropped its every other message. A message an interrupted or failed turn leaves still runs as a native turn: the adapter interrupts it once when the CLI reports it started, and the PreToolUse hook denies every tool call outside a turn, in every mode. Two bounds cover a CLI that stops reporting: a held result ends its turn after 30 s without reports, and a new turn whose leftovers do not end within 60 s retires the session with `protocol_error` instead of starting; the pinned CLI always reports lifecycles, so there is no mode for one that does not. A result whose `origin` names a message the CLI injected itself (any kind but `human`; the adapter's own messages carry none) ends no turn unless it names one of the turn's messages or follows one reported `completed`, which the injected native turn then answered; and any result that names only an earlier turn's messages is ignored (that turn's stream failed just before it). Otherwise, during a turn it closes one of the turn's native turns, whose usage counts in it, and outside one it belongs to nothing. Resumed after its process died with background work running, CLI 2.1.316 reports that work in a `task-notification` native turn that runs without the model (a result with no tokens), at times before it reports the turn's prompt `queued`; before 2026-11-21 that result ended the turn with no reply (Agentbahn runs 36 and 269). Nothing resumes a session between turns, so the adapter starts the CLI with `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1` and `CLAUDE_CODE_DISABLE_CRON=1`, which make the Agent tool and Bash run in the foreground and remove the cron tools, and disallows `ScheduleWakeup`, `Monitor` and `Workflow`, which only wait to be woken later; before 2026-11-21 a model could start a command in the background, arm a `Monitor` on it, end its turn saying it would finish when the monitor reported, and never be woken (Agentbahn run 269). A close while an interrupt is in flight answers that interrupt; only a caller that is itself cancelled sees the cancellation. Raw CLI frames are validated strictly at the boundary: a malformed frame or content block fails the session with `unsupported_native_event`, and a conversation reset (for example `/clear` in a prompt) fails it with `protocol_error`. Ownership: `TurnLifecycle` owns a turn's messages, held result, leftovers, interrupt and deadlines; `native_frames` reads the pinned SDK's raw message stream (the SDK client drops lifecycle frames) and validates each frame. Before 2026-10-31 the adapter delivered steers through its PostToolUse hook (CLI 2.1.316's model refuses that as a prompt injection) and matched `--replay-user-messages` echoes by text. OpenCode 1.18.19 answers a message posted to the busy session (`prompt_async`) in the same busy period, with an assistant message whose parent is the steer, so the adapter posts the steer with the turn's model, agent and variant; a steer that lands as the session idles holds the turn until the next idle. Grok, Cursor and Antigravity (ACP) do not publish steer; Antigravity interrupts with `session/cancel`, which agy answers with stop reason `cancelled`.

A switch commits against the conversation version it was prepared at. The outgoing runtime can commit meanwhile (a `provider_silence` warning while the candidate is seeded), so on a version conflict the switch reads the conversation again and commits on the new version, three commits in all (at most two retries), only when nothing changed but what committing events moves (the version, the event sequence, the update time, and the outgoing session's dedupe state, which the switch resets) and the retained handoff is still the one seeded; any other change, such as an archive or another accepted switch, still fails the switch. The handoff is compared by its message and tool counts and its highest turn and item indexes (`read_retained_handoff_mark`), which change whenever a turn adds rows or retention deletes them, so a retry does not reload the whole transcript under the row lock. Accepting a switch, running it, and archiving or deleting a conversation all wait on one idle check, `conversation_busy` in `src/talktoharnesses/domain/transitions.py`. Before 2026-10-25 such a warning failed a Cursor gate's switch with `optimistic_conflict`.

Since 2026-11-07 ([conversation sandbox policy refresh amendment](../../raw/product/conversation-policy-refresh-amendment.md)), `POST .../sandbox-policy/refresh` (`TalkToHarnessesService.refresh_sandbox_policy`, client `refresh_sandbox_policy`) accepts a switch whose target is the binding's own configuration on its sandbox policy's latest revision, keeping its source harness id, which may since have been deleted. It needs an idle conversation and an Idempotency-Key like a switch, and answers 204 with no command when the binding already runs the latest revision; that answer needs neither an idle conversation nor a ready worker, since callers such as Agentbahn refresh before every resumed turn. The command's payload is marked `sandbox_policy_refresh`, so a key replays only as the request it was accepted for: a refresh key returns its refresh whatever the binding has become since, and a key reused across a refresh and a harness switch is an idempotency conflict. The worker runs it as any switch: candidate under the new revision, handoff seed, then `harness_switched` or `harness_switch_failed`.

Since 2026-11-07, while an accepted switch or refresh has not settled (`switch_in_flight`), accepting another switch, another refresh or a new turn is refused with `conversation_busy`, whether the turn is submitted or steered into an idle conversation (which queues it). The worker retries a switch failure's commit over a concurrent commit (a silence warning from the outgoing runtime, say), so a failed switch does not stay in flight and refuse every turn until the worker restarts. The refresh flag is written only on a refresh's command, so a plain switch's row stays readable by builds from before it. A switch copies the binding when it is accepted and the worker claims commands in no set order, so a second switch could undo or repeat the first, and a turn could run on the outgoing binding (the egress failure the refresh exists to fix). Callers wait for `harness_switched` or `harness_switch_failed` before the next turn. The worker still defers a claimed switch while a turn runs, for turns accepted before this guard.

OpenCode 1.18 reports an abort that lands before any output as `session.error` with `MessageAbortedError`. The OpenCode normalizer ends the root session's turn on it, as `turn_interrupted` for an abort and `turn_failed` (carrying the error name and message) for any other error; a subagent session's error stays in that subagent. Before, the event was rejected as unsupported, the split's event stream reconnected, and the interrupted turn never reached a terminal event.

## Gap

No gap remains against adapter-owned capability flags. Nested activity is unpublished for adapters that do not emit `activity_started`.

When the OpenCode adapter's event stream drops on an event it cannot normalize, it reconnects and resyncs, but a terminal event that arrived meanwhile is not recovered, so the turn can hang. Handling `session.error` removes the known trigger; the resync itself is unchanged.

## Acceptance criteria

- Steer is rejected when the adapter does not support it.
- Interrupt stops the in-flight turn through the adapter and records command settlement.
- Switch keeps one conversation id, one active binding, and continues event sequence.
- Unsupported operations fail closed rather than no-op success.
- A refresh moves an idle conversation onto its sandbox policy's latest revision through a switch that keeps the rest of the binding, and does nothing when the binding already runs that revision.

## Implementation evidence

- `tth-muse/src/tth_muse/harness/` (Muse Code MSP integration)
- `tth-antigravity/src/tth_antigravity/harness/adapter.py` (`interrupt`, `steer`)

- `src/talktoharnesses/application/service.py` (`steer`, `interrupt`, `switch_harness`, `refresh_sandbox_policy`, `_accept_switch`)
- `src/talktoharnesses/django/api/routes.py` (`refresh_sandbox_policy`) and `src/talktoharnesses/client.py` (`refresh_sandbox_policy`)
- `src/talktoharnesses/application/command_processor.py` (`_execute_switch`, `_reprepare_switch`)
- `src/talktoharnesses/remote/adapter.py`
- `tth-*/src/tth_*/harness/adapter.py`
- `tth-*/src/tth_*/harness/compatibility.py`
- `tth-opencode/src/tth_opencode/harness/normalizer.py` (`_session_error`)
- `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py` (`steer_sent`, held `agent_end`)
- `tth-muse/src/tth_muse/harness/normalizer.py` (`steer_sent`, held `turn/completed`)
- `tth-claude/src/tth_claude/harness/adapter.py` (`submit`, `steer`, `interrupt`, `_build_options`, `_CLI_ENVIRONMENT`, `_DISALLOWED_TOOLS`), `lifecycle.py` (`TurnLifecycle`, `_on_injected_result`), `native_frames.py` (`native_transport`, `parse_native_frame`), `schemas.py` (`ClaudeCommandLifecycle`, `ClaudeContentBlock`, `ClaudeResultMessage.injected`) and `rtk_hook.py` (`build_pre_tool_use_hook`)
- `tth-opencode/src/tth_opencode/harness/adapter.py` (`steer`) and `normalizer.py` (`steer_sent`)

## Test evidence

- `tth-muse/tests/test_muse.py`
- `tests/live/test_muse_sandbox_live.py`

- `tests/e2e/test_phase8_switch_gate.py`
- `tests/unit/application/test_switch_harness.py` (`test_refresh_with_nothing_to_adopt_does_not_wait_for_an_idle_conversation`, `test_only_a_refresh_persists_the_refresh_flag`, `test_switch_failure_settles_over_a_commit_that_raced_it`, `test_refresh_accepts_a_switch_to_the_latest_revision_idempotently`, `test_refresh_requires_an_idle_conversation`, `test_nothing_else_is_accepted_while_a_refresh_is_in_flight`, `test_refresh_replay_matches_the_request_not_the_binding`, `test_worker_moves_the_binding_onto_the_latest_revision` (which also finds nothing more to refresh on the latest revision), `test_switch_commits_over_a_warning_committed_while_seeding`, `test_switch_fails_over_a_change_committed_while_seeding` (retained history pruned, archival, a second switch)); `tests/test_phase8_persistence.py` checks the persisted handoff mark against the handoff it stands for
- `tests/live/test_split_switch_sandbox_echo.py` (Claude Code to OpenCode across sandbox scopes and images, echo adapters)
- `tests/live/gate.py` (`exercise_switch` and `exercise_import`: a real provider takes the handoff seed and recalls the conversation; `exercise_steer`: the steered turn's reply must carry the steer's token)
- `tests/unit/live/test_gate.py` (`test_steer_failures`, cases `fails-when-the-turn-only-completed` and `fails-when-queued-as-a-new-turn`)
- `tests/unit/remote/test_remote_adapter.py`
- `tests/unit/django/test_api.py` (`test_refresh_sandbox_policy_route`) and `tests/unit/test_client.py` (`test_commands_wait_out_a_recovering_worker`, `test_refresh_sandbox_policy_on_the_latest_revision_returns_none`)
- `tth-*/tests/test_adapter_conformance.py`
- `tests/live/test_*_live.py`
- `tth-opencode/tests/harness/test_normalizer.py` (`test_session_error_ends_the_turn_an_abort_as_interrupted`)
- `tth-prime-agent/tests/harness/test_normalizer.py` (`test_a_queued_steer_run_belongs_to_the_steered_turn`)
- `tth-muse/tests/test_muse.py` (`test_a_steer_muse_runs_as_its_own_native_turn_belongs_to_the_steered_turn`)
- `tth-claude/tests/harness/test_lifecycle.py` (`test_a_steer_goes_to_the_cli_as_a_user_message`, `test_a_steer_the_cli_runs_as_its_next_native_turn_stays_in_the_turn`, `test_an_interrupt_between_native_turns_ends_the_turn_with_its_cost`, `test_steers_left_by_an_interrupt_share_one_stop`, `test_an_interrupt_while_a_submit_waits_for_a_drain_interrupts_the_new_turn`, `test_a_drain_deadline_retires_the_session_before_late_output`, `test_a_cli_that_never_reports_the_steer_ended_ends_the_turn_on_its_result`, `test_close_during_a_public_interrupt_answers_it`, `test_a_native_turn_the_cli_injects_before_the_prompt_ends_no_turn`, `test_an_injected_native_turn_during_a_turn_stays_in_it`, `test_an_injected_native_turn_between_turns_belongs_to_none`), `tth-claude/tests/harness/test_adapter.py` (`test_start_runs_no_background_work_a_turn_would_not_see`), `tth-claude/tests/harness/test_turn_lifecycle.py` (`test_a_held_result_continues_when_the_turn_runs_another_native_turn`, `test_leftover_messages_of_one_native_turn_share_one_stop`, `test_a_drain_deadline_raises_a_protocol_error`, `test_a_message_completed_mid_turn_waits_for_the_result_that_names_it`, `test_a_result_settles_a_completed_message_its_list_leaves_out`, `test_an_earlier_turns_late_result_leaves_the_next_turn_alone`), `tth-claude/tests/harness/test_native_frames.py` (`test_malformed_content_is_rejected_before_projection`, `test_raw_stream_preserves_lifecycle_usage_and_unknown_frame_policy`, `test_a_conversation_reset_fails_the_session_plainly`, `test_a_result_names_whether_the_cli_injected_its_message`), `tth-claude/tests/harness/test_rtk_hook.py` (`test_pre_tool_use_hook_denies_every_tool_outside_a_turn`) and `tth-claude/tests/harness/test_session_grants_and_modes.py` (`test_accept_edits_denies_file_edits_outside_a_turn`)
- `tth-opencode/tests/harness/test_normalizer.py` (`test_a_steer_posted_as_the_session_idles_runs_in_the_turn`)

## Related

- [Conversation sandbox policy refresh amendment](../../raw/product/conversation-policy-refresh-amendment.md)
- [Project sandbox policies](project-sandbox-policies.md)

- [Unified harness adapters](../capabilities/unified-harness-adapters.md)
- [Turn and command](../domain/turn-and-command.md)
- [Create and manage conversations](create-and-manage-conversations.md)
