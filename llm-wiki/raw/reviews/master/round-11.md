# Strict Review — Round 11

- **Date:** 2026-12-12
- **Branch:** `master`
- **Base:** `d649ddde` (`HEAD`)
- **Reviewed HEAD:** `d649ddde` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Claude session-cumulative `modelUsage` and `total_cost_usd` per-turn deltas across turns and `--resume`)
- **User Decision:** Fix all; do not commit yet

## Findings and Decisions

### 1. `tth-types/src/tth_types/usage.py` fails strict `pyrefly check` (4 errors) because internal token algebra uses the `UsageFields` `TypedDict` instead of a sparse `dict[_TokenField, int]`
- **Location:** `tth-types/src/tth_types/usage.py:L63-L112, L151-L200, L238-L274`
- **Summary:** Indexing `UsageFields` with a `_TokenField` variable in `_delta_and_next` widens to `object` under strict typing (4 `pyrefly check` errors in `tth-types/src/`), and keeping `None`-populated `UsageFields` internally forces duplicate double/triple `_counted` passes and nested `_sub`/`_keep` closures.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Switched the internal token representation in `tth-types/src/tth_types/usage.py` to sparse `_TokenCounts = dict[_TokenField, int]` with single-pass entry validators (`_counted_from_mapping`, `_counted_from_attrs`) and a single boundary converter (`_to_usage_fields`), deleting `_reported_usage`, `_sum_counted`, `_usage_fields`, `_sub`, and `_keep`. Cleared all 4 `pyrefly check` errors in `tth-types/src/tth_types/usage.py` with zero casts; verified `pyrefly`, `ruff`, and all targeted test suites across `tth-types`, `tth-claude`, and root.
