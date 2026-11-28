# Strict Review — Round 01

- **Date:** 2026-11-28
- **Branch:** `fix/uncertain-delivery-trial-retry`
- **Base:** `master` (`aa9b55a`)
- **Reviewed HEAD:** `bb16e33`
- **Harness / Model:** Claude Code / claude-opus-5-5
- **Feature / Requirement:** A submit of unknown outcome ends its turn instead of hanging it
- **User Decision:** "fix all"

## Findings and Decisions

### 1. Catch-all `except Exception` labels definite rejections `delivery_ambiguous`
- **Location:** `src/talktoharnesses/application/command_processor.py:L645`
- **Summary:** Every submit error ended the turn as outcome unknown, including a split's own error answer (a `DomainError`, not `SplitDeliveryUncertain`), on which Agentbahn resubmits a turn that cannot succeed and the client never sees the real error code.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e28d40f`. `CommandProcessor._fail_submit` fails the turn with the split's code for a `DomainError` that is not `SplitDeliveryUncertain` (through `_fail_undeliverable_command`, runtime kept) and settles anything else as outcome unknown. `SplitDeliveryUncertain` moved to `domain/errors.py` (re-exported from `remote/split_errors.py`) so the application layer does not import from `remote/`. New `test_a_refused_submit_fails_the_turn_with_the_refusal`.

### 2. Ambiguous-delivery settlement re-derived by hand instead of reusing recovery's
- **Location:** `src/talktoharnesses/application/command_processor.py:L1402-L1422`
- **Summary:** The helper restated recovery's reason as `.value` strings through `message`, leaving the command row's lease and worker, running activities and other started deliveries unsettled, where `settle_outcome_unknown` with a `RecoveryDecision` does it all.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e28d40f`. New `recovery.delivery_ambiguous(command, state)` builds the decision (also used by `WorkerCoordinator._terminalize_inflight_deliveries`, and `_turn_of` by `classify_command`); `_delivery_outcome_unknown` settles through `settle_outcome_unknown`, so the command row loses its worker and lease and other started deliveries are marked too. The test now asserts the cleared row.

### 3. Third copy of "delivery raised → retire runtime → end turn" with a different teardown order
- **Location:** `src/talktoharnesses/application/command_processor.py:L816-L818, L1386-L1395, L1549-L1554`
- **Summary:** The new helper closes the runtime without quiescing the pump before a commit that can release a queued submit, the order `_fail_answer_delivery` rules out; the sequence should live in one helper.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e28d40f`. `CommandProcessor._abandon_active_turn` (stop pump, close runtime with the failure logged, then commit) serves the submit, answer-delivery, event-stream-end and dispatch-failure paths; `_mark_active_turn_outcome_unknown` became the pure `_active_turn_outcome_unknown` transition builder.

### 4. Retry an uncertain submit in the adapter, as answers are retried
- **Location:** `src/talktoharnesses/remote/adapter.py:L633-L635`, split session stores
- **Summary:** Make a split's turn submission idempotent on `turn_id` and retry `SplitDeliveryUncertain` in `RemoteAdapter.submit`, so a gateway 502 never reaches the client.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e28d40f`. Every split's `SessionEntry.submit` keeps the latest turn's delivery task, replays its outcome for a duplicate `turn_id` and refuses a changed one with `idempotency_conflict`; `submit_turn` routes through it. `RemoteAdapter._deliver` holds the uncertain-attempt retry for both `submit` and `answer_interaction` (`_DELIVERY_RETRY_DELAYS`). Tests: `test_duplicate_turn_replays_original_outcome`, `test_changed_duplicate_turn_is_refused` in every split; `test_delivery_retries_only_uncertain_attempts` covers turns and answers. Split images must be rebuilt before a proxy with the retry runs against them.

### 5. `delivery_ambiguous` widened without updating its contract
- **Location:** `llm-wiki/wiki/requirements/runs-survive-a-worker-restart.md:L162`, `agentbahn/harness_turn_retries.py:L62-L82`
- **Summary:** The reason is documented, and prefaced to the resubmitted prompt, as a restart's; a live worker now ends a turn with it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e28d40f` (TalkToHarnesses) and Agentbahn `d8dddf04`. The cited requirement is Agentbahn's, not TalkToHarnesses'. Agentbahn: `INTERRUPTED_TURN_PREFACE` says the system "restarted or lost it", `_LOST_IN_RESTART` renamed `_LOST_BY_TALKTOHARNESSES`, `runs-survive-a-worker-restart.md` and `workflow-runtime.md` updated, log entry added. TalkToHarnesses: `submit-turns-and-stream-events.md` documents the submit retry and settlement; the branch's log entry was rewritten.
