# Strict Review — Round 08

- **Date:** 2026-12-12
- **Branch:** `master`
- **Base:** `d649ddde` (`HEAD`)
- **Reviewed HEAD:** `d649ddde` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Claude session-cumulative `modelUsage` and `total_cost_usd` per-turn deltas across turns and `--resume`)
- **User Decision:** Fix all 5 findings; do not commit yet

## Findings and Decisions

### 1. Handoff seeding drops its turn's usage and cost, poisoning `binding.session_usage` on every post-seed resume
- **Location:** `src/talktoharnesses/runtime/manager.py:L1139-L1204`, `src/talktoharnesses/django/persistence.py:L2283-L2315`, `tests/runtime/memory_persistence.py:L1407-L1416`, `src/talktoharnesses/application/retention.py:L202-L224`, `src/talktoharnesses/application/worker_coordinator.py:L1077-L1101`, `src/talktoharnesses/application/command_processor.py:L967-L1021`, `src/talktoharnesses/application/seeding.py:L288-L296`
- **Summary:** `seed_candidate` discards the handoff turn's `UsageUpdatedPayload` and `CostUpdatedPayload`, while `commit_session_rotation`, `commit_switch`, and `_seed_conversation` leave `binding.session_usage` as `None`. Any post-seed resume (immediate on retention rotation and idle recovery; after idle reap/restart on switch and fork/import) bills the entire handoff seed turn onto the next user turn.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `RuntimeManager.seed_candidate` / `_drain_seed` now fold reported `UsageUpdatedPayload` and `CostUpdatedPayload` into `SessionUsageTotals | None`, store it on `ManagedRuntime.seed_usage`, and return it; `commit_session_rotation` (protocol, Django, memory), `retention.py`, `worker_coordinator.py`, `command_processor.py`, and `seeding.py` thread it onto `binding.session_usage`. Added `test_seed_candidate_captures_seed_turn_usage_and_cost_for_post_rotation_resume` in `tests/runtime/test_runtime_manager.py`.

### 2. Parallel session-usage implementations across `tth_types.usage` and `tth_claude/harness/normalizer.py` (pushing `normalizer.py` to 949 lines)
- **Location:** `tth-claude/src/tth_claude/harness/normalizer.py:L166-L198, L227-L238, L592-L618, L678-L706, L832-L897`, `tth-types/src/tth_types/usage.py:L32-L115`
- **Summary:** `ClaudeNormalizer` duplicates `tth_types.usage`'s token accumulation and cost parsing in a parallel representation (`UsageFields` + `Decimal`) and tangles cumulative-baseline vs fallback-usage branching into `continue_after` and `finish_turn`, adding ~190 net lines and pushing `normalizer.py` to 949 lines.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Added `SessionUsageBaseline` in `tth-types/src/tth_types/usage.py` beside `TurnUsage` and `SessionUsageTotals`, sharing canonical nonnegative token/cost helpers, and simplified `ClaudeNormalizer` to delegate seeding, deltas, fallback folding, and cost deltas to it (reducing `tth-claude/src/tth_claude/harness/normalizer.py` from 949 to 843 lines).

### 3. Spaghetti branching in `event_dispatcher.py` and repeated plumbing in `domain/transitions.py`
- **Location:** `src/talktoharnesses/application/event_dispatcher.py:L149-L178`, `src/talktoharnesses/domain/transitions.py:L121-L174, L653-L658, L1233-L1238, L1292-L1297, L1344-L1349, L1730-L1773`
- **Summary:** `event_dispatcher.py` bolts nested `isinstance` checks for `UsageUpdatedPayload`/`CostUpdatedPayload` inside the transition-free projection branch; `observe_turn_usage`/`observe_turn_cost` duplicate 6-field reconstruction and are omitted from `__all__`; all four turn-ending transitions repeat `active_turn_usage`/`binding` updates; and `dispatch_harness_event` lacks test coverage for usage/cost accumulation.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Replaced `observe_turn_usage`/`observe_turn_cost` with `TransitionResult`-returning `record_turn_usage`/`record_turn_cost` exported in `__all__` (delegating field updates to `SessionUsageTotals.with_usage`/`with_cost`), gave them explicit top-level branches in `event_dispatcher.py` outside the projection-only block, extracted `_clear_active_turn` across all four turn-ending transitions in `domain/transitions.py`, and added `test_dispatch_folds_active_turn_usage_and_cost_into_binding_on_terminal` in `tests/unit/application/test_event_dispatcher.py`.

### 4. Loose type contract and invalid-cost edge cases in `SessionUsageTotals` and `add_session_usage`
- **Location:** `tth-types/src/tth_types/usage.py:L32-L115`, `tth-claude/tests/harness/test_normalizer.py:L1109-L1124`
- **Summary:** `SessionUsageTotals` and `add_session_usage` do not enforce nonnegative token counts (ignoring `_counted` in the same file), `add_session_usage` can preserve an invalid `prior.cost` string or orphan `currency` when `cost is None`, and `test_normalizer.py` hand-rolls `add_session_usage` instead of calling it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Enforced `Field(default=None, ge=0)` on `SessionUsageTotals` token fields and `_counted` across `with_usage`/`add_session_usage`/`SessionUsageBaseline`, derived `cost`/`currency` exclusively from valid parsed costs (never preserving invalid cost strings or orphaned currencies), added unit tests in `tth-types/tests/test_usage.py`, and replaced the inline summation in `tth-claude/tests/harness/test_normalizer.py` with `add_session_usage`.

### 5. Stale and contradictory wiki documentation in `report-harness-token-usage.md`
- **Location:** `llm-wiki/wiki/requirements/report-harness-token-usage.md:L62-L80, L134-L141, L173-L210`
- **Summary:** `Current behavior` still states that steered Claude carried usage is only summed and omits that `modelUsage` and `total_cost_usd` are session-cumulative across turns and `--resume` via `binding.session_usage`, and the evidence sections omit the new baseline implementation and tests.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Updated `llm-wiki/wiki/requirements/report-harness-token-usage.md` (`Current behavior`, `Implementation evidence`, `Test evidence`, and frontmatter) and appended an entry to `llm-wiki/wiki/log.md`; verified with `wiki_lint`.
