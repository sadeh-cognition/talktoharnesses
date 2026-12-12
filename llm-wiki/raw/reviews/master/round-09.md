# Strict Review — Round 09

- **Date:** 2026-12-12
- **Branch:** `master`
- **Base:** `d649ddde` (`HEAD`)
- **Reviewed HEAD:** `d649ddde` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Claude session-cumulative `modelUsage` and `total_cost_usd` per-turn deltas across turns and `--resume`)
- **User Decision:** Fix all 4 findings; do not commit yet

## Findings and Decisions

### 1. `SessionUsageBaseline` fails to sanitize cumulative inputs and corrupts its baseline on invalid or sparse frames
- **Location:** `tth-types/src/tth_types/usage.py:L190-L255`, `tth-claude/src/tth_claude/harness/normalizer.py:L731-L784, L818-L819`
- **Summary:** `_delta_usage` does not sanitize `cumulative` through `_reported_usage` while `normalizer.py`'s `_as_int` still allows negative integers, letting a negative token falsely trigger a full counter reset and return raw invalid values; `commit_cumulative` also wipes `self._tokens` on an all-invalid frame and drops previously tracked categories omitted by a non-reset cumulative frame.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Replaced `_delta_usage` with `_delta_and_next` in `tth-types/src/tth_types/usage.py` so `delta`/`commit_cumulative` normalize inputs through `_reported_usage` first, leave the baseline intact on all-invalid frames, and preserve omitted categories on monotonic advances while resetting only on an actual counter reset; tightened `_as_int` in `tth-claude/src/tth_claude/harness/normalizer.py` to reject negative integers and added coverage in `tth-types/tests/test_usage.py`.

### 2. `ClaudeNormalizer.finish_turn` regresses reported usage and under-folds the baseline when a steered turn's final result carries no usage
- **Location:** `tth-claude/src/tth_claude/harness/normalizer.py:L205-L225, L579-L595`
- **Summary:** On a steered turn whose final `ClaudeResultMessage` carries neither `modelUsage` nor top-level `usage`, `finish_turn` sets `usage = _summed(self._carried, None)`, overwriting `self._usage` backwards (dropping Query 2's assistant-message usage) and folding only `self._carried` into `self._session_usage`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `ClaudeNormalizer.finish_turn` now clears `self._carried`, combines it only when `_top_level_usage(msg)` is non-`None`, and otherwise falls through to `_fold_active_turn_usage()` (which preserves `self._carried` plus Query 2's assistant-message totals); `fail_active_turn` also clears `self._carried`. Added `test_steered_turn_final_result_without_usage_preserves_query2_live_usage_and_baseline` in `tth-claude/tests/harness/test_normalizer.py`.

### 3. `SessionUsageTotals.with_cost` bypasses cost/currency validation, and `usage.py` duplicates 4-field token algebra plus a throwaway-payload shim
- **Location:** `tth-types/src/tth_types/usage.py:L59-L293`, `tth-claude/src/tth_claude/harness/normalizer.py:L664-L667`
- **Summary:** `SessionUsageTotals.with_cost` writes raw `payload.cost` and `payload.currency` without `_parse_nonnegative_cost` or `_normalize_currency`; `SessionUsageBaseline.commit_turn` duplicates `add_session_usage`'s 4-field summation; and `commit_payload` exists only so `_fold_active_turn_usage` can bounce a throwaway `UsageUpdatedPayload` through `TurnUsage.report`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `SessionUsageTotals.with_cost` now validates/normalizes cost and currency (ignoring invalid costs); extracted shared `_sum_usage_fields` for both `add_session_usage` and `SessionUsageBaseline.commit_turn`; added `TurnUsage.fields()`, removed `SessionUsageBaseline.commit_payload`, and simplified `ClaudeNormalizer._fold_active_turn_usage` to `self._session_usage.commit_turn(self._usage.fields())`. Added coverage in `tth-types/tests/test_usage.py`.

### 4. `ManagedRuntime.seed_usage` leaks a one-shot handoff result onto every live runtime as a side channel for `recovery_handoff_fallback`
- **Location:** `src/talktoharnesses/runtime/managed_runtime.py:L78-L83`, `src/talktoharnesses/runtime/manager.py:L513-L561, L1143-L1175`, `src/talktoharnesses/application/worker_coordinator.py:L1056-L1087`, `tests/unit/application/test_worker_coordinator.py:L502-L508`
- **Summary:** `seed_candidate` returns `seed_usage` and also mutates `managed.seed_usage` solely for `WorkerCoordinator._handoff_fallback`, leaving a dead attribute on every `ManagedRuntime`, forcing test-stub churn, and leaving non-`None` handoff usage forwarding in `_handoff_fallback` untested.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Removed `seed_usage` from `ManagedRuntime` (reverting `src/talktoharnesses/runtime/managed_runtime.py`), changed `RuntimeManager.recovery_handoff_fallback` to return `tuple[ManagedRuntime, SessionUsageTotals | None] | None`, threaded `seed_usage` explicitly into `commit_session_rotation` in `src/talktoharnesses/application/worker_coordinator.py`, updated `tests/runtime/test_runtime_manager.py`, and updated `tests/unit/application/test_worker_coordinator.py` to assert non-`None` `seed_usage` is persisted on the rotated binding.
