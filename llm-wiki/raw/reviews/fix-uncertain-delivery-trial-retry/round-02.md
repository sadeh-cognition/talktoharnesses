# Strict Review — Round 02

- **Date:** 2026-11-28
- **Branch:** `fix/uncertain-delivery-trial-retry`
- **Base:** `master` (`aa9b55a`)
- **Reviewed HEAD:** `bb16e33` plus the round-01 fixes in the working tree
- **Harness / Model:** Claude Code / claude-opus-5-5
- **Feature / Requirement:** A submit of unknown outcome ends its turn instead of hanging it
- **User Decision:** "fix all"

## Findings and Decisions

### 1. A refused submit is told apart from an uncertain one by a wrong rule, and answers use another
- **Location:** `src/talktoharnesses/application/command_processor.py:L1443-L1468` (`_fail_submit`), `:L793`, `:L1745` (`_is_invalid_state`), `src/talktoharnesses/domain/errors.py:L15` (`NOT_ATTEMPTED`)
- **Summary:** Every `DomainError` but `SplitDeliveryUncertain` counted as "the split refused the turn, which never started", but a split's unexpected error mid-delivery arrives as a 500 `internal_error` body that becomes a plain `PROTOCOL_ERROR`, so a turn the harness may run was failed with its runtime kept. Answers count only `INVALID_STATE` as a refusal, session start uses `not_attempted`: three rules for one question.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `DELIVERY_REFUSALS` (`invalid_state`, `conversation_busy`, `provider_incompatible`, `idempotency_conflict`, the codes splits raise before asking their harness) and `delivery_refused` in `domain/errors.py` decide for both submits and answers (`_is_invalid_state` removed); any other failure, a split's internal error included, is uncertain. `SplitDeliveryUncertain` moved back to `remote/split_errors.py`, since the application layer no longer names it. `test_a_submit_of_unknown_outcome_ends_the_turn_for_its_client` now also runs for a split's internal error. Docstring and `submit-turns-and-stream-events.md` corrected.

### 2. The refused-submit branch reuses the startup-failure helper and delays a queued next turn
- **Location:** `src/talktoharnesses/application/command_processor.py:L1458` → `_fail_undeliverable_command` (`:L1161`)
- **Summary:** The helper, written for a runtime that can never start, never releases a deferred queued submit (it waits for its lease to lapse) and stamps `delivered_at` on a refused command. `_commit_outcome_unknown` already is "commit a turn ending, release the queued submit" and should carry the refusal as a `fail_turn` transition.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. The refusal is the `refused_delivery` transition, committed through `_commit_outcome_unknown` renamed `_commit_turn_ending`, which releases the deferred queued submit and now wakes the claim loop for it; the command is settled without worker, lease or `delivered_at`. `_fail_undeliverable_command` is back to its startup-only docstring. The submit tests seed a deferred next turn and assert it is ACCEPTED at once.

### 3. `_abandon_active_turn` runs inside the event pump, where stopping the pump first is self-referential
- **Location:** `src/talktoharnesses/application/command_processor.py:L1425-L1435`, `:L1587-L1594`, `:L1470-L1488`
- **Summary:** On a dispatch failure the pump unregisters itself and closes its own batcher, then keeps reading events into it; the pump's `finally` abandons the turn a second time, closing whatever runtime, ending whatever turn and now cancelling whatever pump is current by then.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. A dispatch refusal raises `_TurnUnobservable` out of the pump; the pump's exit runs the one settlement (`_end_unobservable_turn`: close runtime, commit) for it and for an ended stream, after flushing its batcher, and skips it when a newer runtime replaced the pump's own. `_abandon_active_turn` (quiesce, then `_end_unobservable_turn`) serves only the submit and answer paths outside the pump. New `test_an_event_the_dispatcher_refuses_ends_the_pump_and_its_turn_once`, `test_the_pump_of_a_replaced_runtime_leaves_the_new_one_and_its_turn`.

### 4. Closing a split session cancels answer deliveries but not the detached turn delivery
- **Location:** `tth-*/src/*/sessions.py` (`SessionEntry.submit` L95-L110, `close` L278-L281), all eight splits
- **Summary:** The shielded submit task outlives its HTTP request but `close` gathers only `entry.answers`; `submit` and `answer_interaction` also copy the same replay-or-conflict code (16 copies across the vendored splits).
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `_join_delivery` holds the replay-or-conflict logic for both `SessionEntry.submit` and `answer_interaction`; `SessionEntry.deliveries()` lists turn and answer deliveries, and `SessionStore.close` cancels them all. New `test_closing_a_session_cancels_its_turn_delivery` in every split; drift check in sync.

### 5. `_fail_submit` swallows the exception while draining or after losing the fence
- **Location:** `src/talktoharnesses/application/command_processor.py:L1454-L1455`
- **Summary:** Before, the error reached `_handle_command` and was logged; the early `return` now leaves no record of why the submit failed.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. The early return logs the failure with its traceback and says the command is left for recovery.

### 6. `command_processor.py` grows further past 1k lines with another turn-ending family
- **Location:** `src/talktoharnesses/application/command_processor.py` (1681 → 1753 lines)
- **Summary:** The module-level outcome-unknown transitions and their helpers form a self-contained unit that belongs in its own module.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. The turn-ending transitions (`TurnEnding`, `release_queued_submit`, `active_turn_outcome_unknown`, `delivery_outcome_unknown`, `refused_delivery`, the answer transitions and `answer_holds_active_turn`, which also replaces the predicate `_fail_answer_delivery` repeated) live in the new `application/turn_endings.py` (188 lines); `command_processor.py` is 1687 lines (1753 before the fix, 1681 on master).
