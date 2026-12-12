# Strict Review — Round 12

- **Date:** 2026-12-12
- **Branch:** `master`
- **Base:** `d649ddde` (`HEAD`)
- **Reviewed HEAD:** `d649ddde` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Claude session-cumulative `modelUsage` and `total_cost_usd` per-turn deltas across turns and `--resume`)
- **User Decision:** Fix all; do not commit yet

## Findings and Decisions

### 1. Two test files pushed past the 1,000-line threshold
- **Location:** `tth-claude/tests/harness/test_normalizer.py:L737-L1233`, `tth-claude/tests/harness/test_lifecycle.py:L949-L1012`
- **Summary:** Appending the new Claude session-usage/cost delta tests pushes both `test_normalizer.py` (939 -> 1,233 lines) and `test_lifecycle.py` (945 -> 1,012 lines) past 1,000 lines instead of placing them in a focused sibling module under `tth-claude/tests/harness/`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Moved the 5 Claude normalizer session-usage/cost delta tests and the resumed-adapter delta test into a dedicated `tth-claude/tests/harness/test_usage.py` (374 lines), restoring `tth-claude/tests/harness/test_normalizer.py` (937 lines) and `tth-claude/tests/harness/test_lifecycle.py` (945 lines) below 1,000 lines, and updated `Test evidence` in `llm-wiki/wiki/requirements/report-harness-token-usage.md`.

### 2. Pass-through wrappers in `transitions.py` / `event_dispatcher.py` and dead `SessionUsageTotals.token_fields()` API surface
- **Location:** `src/talktoharnesses/domain/transitions.py:L127-L158`, `src/talktoharnesses/application/event_dispatcher.py:L102-L108`, `tth-types/src/tth_types/usage.py:L198-L201`
- **Summary:** `record_turn_usage` and `record_turn_cost` are one-line pass-through wrappers around `_record_turn_usage_event`, forcing duplicate `isinstance` branches in `dispatch_harness_event`, and `SessionUsageTotals.token_fields()` has zero callers anywhere in the repository.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Collapsed `_record_turn_usage_event`, `record_turn_usage`, and `record_turn_cost` in `src/talktoharnesses/domain/transitions.py` into a single `record_turn_usage(state, payload: UsageUpdatedPayload | CostUpdatedPayload, *, now)` (updating `src/talktoharnesses/application/event_dispatcher.py` to one `isinstance(event, (UsageUpdatedPayload, CostUpdatedPayload))` branch and `tests/unit/domain/test_transitions.py`), and deleted the unused `SessionUsageTotals.token_fields()` method from `tth-types/src/tth_types/usage.py`.
