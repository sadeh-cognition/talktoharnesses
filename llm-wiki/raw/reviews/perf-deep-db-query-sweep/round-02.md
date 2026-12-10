# Strict Review — Round 02

- **Date:** 2026-12-10
- **Branch:** `perf/deep-db-query-sweep`
- **Base:** `master` (`85711faf`)
- **Reviewed HEAD:** `aab67ec1`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Deep database query-efficiency sweep
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. Unstarted async-generator resource leak and test-fake branching in `sse.py`
- **Location:** `src/talktoharnesses/django/api/sse.py:L90-L115`, `L212-L256`, `L282-L352`; `tests/unit/django/test_sse.py:L81-L89`, `L275-L288`
- **Summary:** `_open_sse` subscribes and opens `_StreamConnection` then returns an unstarted `_live_sse` async generator whose `finally` cleanup never runs if closed before the first `__anext__()`, and `_bounded_replay` duplicates the `service.replay_stream(...)` call inside `if include_deleted:` purely because two fakes in `test_sse.py` omit `include_deleted`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Wrapped the opened stream in `_SseStream` whose `aclose()` idempotently closes the DB connection and broker subscription even if iteration never started (removing `getattr(stream, "aclose", None)` in `iter_sse`), updated both `test_sse.py` fakes to accept `include_deleted: bool = True`, collapsed `_bounded_replay` to one `service.replay_stream` call, and added `test_open_sse_stream_aclose_before_first_next_releases_resources` (`c0b5a8a`).

### 2. `_commit_recovery_batch` scans all historical `state.answers` instead of `events` (`KeyError` risk + wasted query + stringly-typed `event.type`)
- **Location:** `src/talktoharnesses/django/persistence.py:L3084-L3135`
- **Summary:** `_commit_recovery_batch` scans all historical `CANCELLED` entries in `state.answers` and queries `InteractionAnswerRecord` on every recovery commit, uses stringly-typed `event.type == "interaction_resolved"` + `getattr`, and can raise `KeyError` if a historical cancelled answer is missing from `InteractionAnswerRecord`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Inverted the lookup to collect `InteractionResolvedPayload` event sequences first and intersect with `state.answers`, skipping `InteractionAnswerRecord` queries when the batch resolves no interactions and eliminating the `KeyError` risk and stringly-typed `event.type`/`getattr` check, with regression test `test_recovery_batch_ignores_historical_cancelled_answers_not_in_events` (`c0b5a8a`).

### 3. Incomplete rule re-verification, unreachable dead code, and duplicated context assembly in `_commit_interaction_resolution`
- **Location:** `src/talktoharnesses/django/persistence.py:L1182-L1193`, `L1256-L1259`, `L1270-L1324`
- **Summary:** `_match_and_lock_automatic_rule` only re-checks `rule_matches_request` instead of verifying `(decision, scope, matcher)` stayed unchanged (missing specificity-lowering edits), lines 1256-1259 are unreachable dead code, `InteractionMatchContext` assembly is duplicated, and `interaction` is typed as `Any`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Tightened `_match_and_lock_automatic_rule` to compare `(locked.decision, locked.scope, locked.matcher)` against the unlocked match (falling back to locked full re-evaluation on any change), typed `interaction: PendingInteraction | None`, extracted shared `_match_context`, and deleted the unreachable `if evaluated_at is not None and not events:` block (`c0b5a8a`).

### 4. Mutable `[False, False]` flag list and duplicated `bulk_create` upsert in `materialize.py`
- **Location:** `src/talktoharnesses/django/materialize.py:L204-L281`, `L442-L458`, `L563-L572`, `L787-L840`; `src/talktoharnesses/django/_orm.py:L11-L25`
- **Summary:** `materialize_projections` threads a mutable 2-bool list `folded = [False, False]` alongside `interaction_meta` into `_apply_event` and duplicates `_apply_unfolded_interaction_meta`, while `_upsert_ordered_item(..., prefer_insert=True)` reimplements `_orm.upsert_row` inline with an `Any` cast.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced `folded = [False, False]` and `_apply_unfolded_interaction_meta` with `_PendingInteractionMeta` (`take_request`, `take_policy`, `flush`), and added optional `insert_only` to `_orm.upsert_row` so `_upsert_ordered_item(..., prefer_insert=True)` delegates cleanly without `Any` (`c0b5a8a`).

### 5. Two parallel usage-summation implementations in `usage_totals.py` and cast-heavy positional tuples in `projection_store.py`
- **Location:** `src/talktoharnesses/application/usage_totals.py:L46-L114`; `src/talktoharnesses/django/projection_store.py:L706-L727`
- **Summary:** `usage_totals.py` maintains two separate implementations of usage summation (`summarize_usage_parts` and `summarize_conversation_usage`) and takes an unlabeled positional tuple forcing 4 `cast(...)` calls in `projection_store.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Collapsed `summarize_usage_parts` and `_token_totals` into a single `summarize_conversation_usage(..., uncosted_sums=None)` function and updated `projection_store.conversation_usage` to map costed rows through canonical `usage_from_row` (`TurnUsageProjection`), removing the unlabeled positional tuples and extra `cast(...)` calls (`c0b5a8a`).

### 6. Duplicated policy-bucket logic and O(2K) query loop in `retention_store.py:preview_all_retention`
- **Location:** `src/talktoharnesses/django/retention_store.py:L215-L322`; `src/talktoharnesses/application/persistence.py:L614-L620`; `src/talktoharnesses/application/retention.py:L122-L127`
- **Summary:** `preview_all_retention` duplicates `list_prune_candidates`'s custom-policy bucket machinery and runs 2 queries per custom retention length despite protocol/module docstrings promising constant queries.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `_owner_policy_buckets(now)` shared by `preview_all_retention` and `list_prune_candidates`, combined `preview_all_retention`'s soft-deleted count into one `OR` predicate and history aggregation into one query using `Case`/`OuterRef("owner_cutoff")` (strictly 3 SQL queries regardless of distinct custom policy count), and strengthened `test_preview_all_retention_uses_constant_queries_without_state_blob` to assert `== 3` queries across multiple custom policies (`c0b5a8a`).
