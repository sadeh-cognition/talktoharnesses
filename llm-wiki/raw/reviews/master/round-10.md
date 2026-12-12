# Strict Review — Round 10

- **Date:** 2026-12-12
- **Branch:** `master`
- **Base:** `d649ddde` (`HEAD`)
- **Reviewed HEAD:** `d649ddde` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Claude session-cumulative `modelUsage` and `total_cost_usd` per-turn deltas across turns and `--resume`)
- **User Decision:** Fix all 2 findings; do not commit yet

## Findings and Decisions

### 1. `SessionUsageTotals.with_usage` breaks the no-op-on-empty/invalid invariant, and callers repeat a leaky `(x or SessionUsageTotals()).with_*` idiom
- **Location:** `tth-types/src/tth_types/usage.py:L146-L171`, `src/talktoharnesses/domain/transitions.py:L127-L152`, `src/talktoharnesses/runtime/manager.py:L1199-L1204`
- **Summary:** Unlike `with_cost`, `TurnUsage.replace`, and `_delta_and_next`, `SessionUsageTotals.with_usage` unconditionally overwrites all four token fields, so an empty or all-invalid `UsageUpdatedPayload` erases prior valid counts. Callers in `transitions.py` and `manager.py` also repeat `(current or SessionUsageTotals()).with_usage/with_cost(payload)`, which fabricates empty all-`None` `SessionUsageTotals()` objects from `None` on invalid payloads and forces `_drain_seed` to collapse them via `add_session_usage(None, turn_usage)`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `SessionUsageTotals.with_usage` now normalizes via `_reported_usage` and returns `self` on empty/all-invalid payloads (matching `with_cost`), and added `SessionUsageTotals.record(current, payload)` so invalid/empty payloads never materialize an empty model from `None`. Simplified `record_turn_usage`/`record_turn_cost` in `src/talktoharnesses/domain/transitions.py` via `_record_turn_usage_event` and collapsed `_drain_seed` in `src/talktoharnesses/runtime/manager.py` to one `SessionUsageTotals.record` branch returning `turn_usage` directly (dropping the `add_session_usage` import). Added unit tests in `tth-types/tests/test_usage.py`.

### 2. Eleven-way manual unrolling of the four canonical token fields in `tth-types/src/tth_types/usage.py` (and a `bool` hole in `commit_cost`)
- **Location:** `tth-types/src/tth_types/usage.py:L59-L107, L146-L273, L320-L329, L351-L364, L474-L502`
- **Summary:** `tth-types/src/tth_types/usage.py` repeats the four canonical token keys by hand across 11 separate sites, inflating the module to 502 lines and scattering any future token-field addition. In addition, `SessionUsageBaseline.commit_cost` does not reject `bool` values before `isfinite`/`Decimal(str(...))`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Introduced canonical `_TokenField`, `_TOKEN_FIELDS`, and `_usage_fields` in `tth-types/src/tth_types/usage.py` plus `**` unpacking for `SessionUsageTotals` and `UsageUpdatedPayload`, eliminating the 11-way manual field unrolling across `_reported_usage`, `_sum_usage_fields`, `with_usage`, `token_fields`, `add_session_usage`, `_delta_and_next`, `_counted_fields`, `TurnUsage.fields`, and `TurnUsage._payloads`. Guarded `isinstance(total_cost, bool)` in `SessionUsageBaseline.commit_cost` with test coverage in `tth-types/tests/test_usage.py`.
