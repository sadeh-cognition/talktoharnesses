# Strict Review — Round 01

- **Date:** 2026-12-07
- **Branch:** `perf/command-history-queries`
- **Base:** `master` (`c9ff7ee`)
- **Reviewed HEAD:** `78766c8`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Command, projection, and retention query efficiency
- **User Decision:** "Fix all 4 findings first, record Round 01, commit, and merge to master"

## Findings and Decisions

### 1. Collapse `_list_prune_candidates` into a single-snapshot query and stop duplicating `DEFAULT_RETENTION_MONTHS`
- **Location:** `src/talktoharnesses/django/persistence.py:L2162-L2187`
- **Summary:** `_list_prune_candidates` runs `K + 2` non-atomic queries across `ConversationAggregate` (risking duplicate candidates or misses on concurrent policy edits), scans `ConversationAggregate` twice whenever an owner explicitly saves `DEFAULT_RETENTION_MONTHS`, and still probes `RetentionPolicyRecord` when no custom policies exist.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `3d86a52`. Rewrote `_list_prune_candidates` in `src/talktoharnesses/django/persistence.py` to query distinct non-default retention lengths, skip `RetentionPolicyRecord` subqueries entirely when only the default applies, and otherwise combine all cutoffs into a single-snapshot `ConversationAggregate` query ordered by `conversation_id` (constant 2 queries). Updated `test_prune_candidates_are_the_conversations_holding_expired_turns` and added `test_prune_candidates_skips_policy_subqueries_when_only_default_is_in_use` in `tests/unit/django/test_batched_writes.py`.

### 2. Fold `_preview_retention`'s `expired_turns` count into its candidate query
- **Location:** `src/talktoharnesses/django/persistence.py:L2092-L2147`
- **Summary:** `_preview_retention` scans `TurnRecord` twice — once in an owner-wide `GROUP BY` (including soft-deleted and exempt conversations) and again via `_holds_expired_history(cutoff)` in a separate snapshot.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `3d86a52`. Annotated `expired_turns` via `Coalesce(Subquery(...), Value(0))` directly on `_preview_retention`'s candidate `ConversationAggregate` query in `src/talktoharnesses/django/persistence.py` and iterated `.values_list("state", "expired_turns")`, dropping `_preview_retention` from 4 queries to 3 and removing the redundant `TurnRecord` pass. Updated `test_retention_preview_counts_expired_turns_per_conversation` in `tests/unit/django/test_batched_writes.py`.

### 3. Move `upsert_row` out of `materialize.py` and eliminate remaining commit-path `update_or_create` and field-list duplication
- **Location:** `src/talktoharnesses/django/materialize.py:L68-L82`, `src/talktoharnesses/django/model_call_store.py:L38`, `src/talktoharnesses/django/persistence.py:L193-L201, L392-L417, L908-L935, L1401-L1411, L1791-L1818`
- **Summary:** Placing `upsert_row` in `materialize.py` forces a sideways import from `model_call_store.py`, while `persistence.py` still duplicates `RuntimeProcess.objects.update_or_create` + `LaunchHistory.objects.get_or_create` in `_commit_batch` and `_commit_transcript_import`, uses `CommandRecord.objects.update_or_create` in `_release_interaction_answer`, and duplicates `_SETTLED_COMMAND_FIELDS` in `_upsert_command_rows`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `3d86a52`. Extracted `upsert_row` into `src/talktoharnesses/django/_orm.py` and imported it in `materialize.py`, `model_call_store.py`, and `persistence.py`; extracted `_store_process_and_launch` using `upsert_row` + `LaunchHistory.objects.get_or_create(process_id=process.id, ...)` shared by `_commit_batch` and `_commit_transcript_import`; switched `_replace_retention_policy` to `upsert_row`; reused `_SETTLED_COMMAND_FIELDS` in `_upsert_command_rows`; and replaced `CommandRecord.objects.update_or_create` in `_release_interaction_answer` with `_upsert_command_rows` + targeted `InteractionAnswerRecord` update.

### 4. Remove no-op `.only("pk")` on dependant-free `InteractionRecord` and cover `_delete_turn_history` in narrow-read tests
- **Location:** `src/talktoharnesses/django/persistence.py:L2287-L2301`, `tests/unit/django/test_narrow_reads.py:L165-L189`
- **Summary:** `InteractionRecord` has zero reverse foreign keys and fast-deletes without a `SELECT`, making `.only("pk")` a misleading no-op, while `prune_expired_history`'s `_delete_turn_history` narrow reads (`CommandRecord` and `TurnRecord`) have no test coverage in `test_narrow_reads.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `3d86a52`. Removed `.only("pk")` from `InteractionRecord` in `_delete_turn_history` (keeping it on `CommandRecord` and `TurnRecord`, which have dependants) and added `test_pruning_expired_history_leaves_deleted_row_json_unread` in `tests/unit/django/test_narrow_reads.py`.
