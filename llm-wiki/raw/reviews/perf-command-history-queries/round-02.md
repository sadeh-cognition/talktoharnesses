# Strict Review — Round 02

- **Date:** 2026-12-07
- **Branch:** `perf/command-history-queries`
- **Base:** `master` (`c9ff7ee`)
- **Reviewed HEAD:** `1b9e6df`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Command, projection, and retention query efficiency
- **User Decision:** Fix all 3 findings, record round-02.md, commit on perf/command-history-queries, and merge to master

## Findings and Decisions

### 1. Stop overloading `events=()` as a full snapshot sync — eventless command commits still trigger mid-turn O(history) search rebuilds
- **Location:** `src/talktoharnesses/django/materialize.py:L86-L157`, `src/talktoharnesses/django/persistence.py:L626-L642, L943-L946`
- **Summary:** `materialize_projections` treats `not events` as a full snapshot sync (syncing turns, interactions, activities, binding, derived title, and rebuilding `SearchDocument` over all messages/tools), while `_commit_batch` calls it unconditionally — causing 7 eventless command-only commit paths to run 6+ wasted projection queries including mid-turn O(history) search rebuilds. In addition, `_recompute_derived_title` runs a `MessageRecord JOIN TurnRecord` on every turn-ending and title event even though only user-message mutations can change the derived title.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a5ac10d`. Extracted `sync_snapshot_projections` in `src/talktoharnesses/django/materialize.py` for `_save_snapshot` (and `tests/test_django_persistence.py`), made `materialize_projections` purely incremental (returning early when `not events and not history_removed`, removing the `if not events: return True` traps in `_touches_binding` and `_touches_search_text`, and skipping `materialize_projections` in `_commit_batch` when `not events`), and gated `_recompute_derived_title` to `_DERIVED_TITLE_PAYLOADS` (`TurnQueuedPayload`, `TranscriptImportedPayload`), `history_removed`, and snapshot sync. Added query assertions in `tests/unit/django/test_batched_writes.py` and `tests/unit/django/test_materialize.py` (dropping eventless `commit_turn_batch` from 12 statements to 6).

### 2. Extract retention persistence out of the 4,199-line `persistence.py` monolith into `retention_store.py`
- **Location:** `src/talktoharnesses/django/persistence.py:L360-L379, L2021-L2476`
- **Summary:** This branch grew the 4k-line `persistence.py` monolith by another ~155 net lines, placing `_holds_expired_history` ~1,700 lines from its callers and keeping ~455 lines of retention storage (with 5 repeated inline imports of `application.retention`) inside the stateless `DjangoPersistence` class instead of a sibling storage module like `model_call_store.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a5ac10d`. Extracted `_holds_expired_history`, `get_retention_policy`, `replace_retention_policy`, `preview_retention`, `list_retention_owner_ids`, `list_prune_candidates`, `prune_expired_history`, `delete_turn_history`, and `purge_soft_deleted` into `src/talktoharnesses/django/retention_store.py` with top-level imports, delegated from `DjangoPersistence` (shrinking `persistence.py` from 4,199 to 3,904 lines), and updated `tests/test_model_calls.py` to call `retention_store.delete_turn_history`.

### 3. Collapse `_update_command` and the 1-line `_settle_command` wrapper onto `_settle_commands`
- **Location:** `src/talktoharnesses/django/persistence.py:L777-L790, L932, L1959, L1984-L2020`
- **Summary:** `_settle_command` is a 1-line wrapper with a single caller (`_commit_harness_switch_success`), while `_update_command` duplicates the lock → missing check → `merge_command_progress` → write flow without `.only("command_id", "data")` or skipping unchanged writes.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a5ac10d`. Updated `_settle_commands` in `src/talktoharnesses/django/persistence.py` to return the merged `tuple[Command, ...]`, deleted `_settle_command` (updating `_commit_harness_switch_success` and `_commit_batch`'s docstring), and reduced `_update_command` to the owner check followed by `return self._settle_commands((command,))[0]`.
