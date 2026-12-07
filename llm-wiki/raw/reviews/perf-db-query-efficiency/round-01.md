# Strict Review — Round 01

- **Date:** 2026-12-07
- **Branch:** `perf/db-query-efficiency`
- **Base:** `master` (`0e34d40`)
- **Reviewed HEAD:** `f5b2015`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Database query efficiency across persistence and materialization
- **User Decision:** "fix all, record and commit"

## Findings and Decisions

### 1. `resolve_manual` publishes uncommitted, losing events on first-write races
- **Location:** `src/talktoharnesses/application/interaction_broker.py:L227-L244`
- **Summary:** `resolve_manual` ignores the return value of `commit_interaction_resolution(...)` and unconditionally passes `committed_events=result.events` to `_publish_resolution(...)`. When a concurrent writer wins first write (`was_first_write=False`), `_publish_resolution` skips the persistence lookup and publishes the losing, uncommitted event instead of the winning stored event.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Captured `resolution` in `InteractionBroker.resolve_manual`, passed `committed_state`/`committed_events` (and reused `result.state`) only when `resolution.was_first_write` is `True`, fell back to publishing the stored winning event and reloading the snapshot on a lost race, and added `test_resolve_manual_race_loser_publishes_winning_event` in `tests/unit/application/test_interaction_broker.py`.

### 2. Replace `KeyTransform("binding", "state")` + `_binding_changed` + `materialize_projections` flags with `_touches_binding(events)`
- **Location:** `src/talktoharnesses/django/persistence.py:L350-L369, L874-L915`, `src/talktoharnesses/django/materialize.py:L92-L147`
- **Summary:** Using `KeyTransform("binding", "state")`, duck-typed `_binding_changed(row, state)`, and caller-supplied `binding_changed`/`aggregate_locked` flags leaks projection decisions across the persistence boundary while still forcing SQLite to parse `state` twice and PostgreSQL to detoast `state` on every commit. Moving binding gating into `materialize.py` via `_touches_binding(events)` (mirroring `_touches_search_text`) deletes the whole mechanism and lets `_locked_for_commit()` leave `state` untouched.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Added `_BINDING_PAYLOADS` and `_touches_binding(events)` in `src/talktoharnesses/django/materialize.py`, removed `binding_changed` and `aggregate_locked` from `materialize_projections` (and the obsolete missing-aggregate test block in `tests/unit/django/test_materialize.py`), deleted `KeyTransform` and `_binding_changed` from `src/talktoharnesses/django/persistence.py`, narrowed `_locked_for_commit()` to `.only(*_COMMIT_COLUMNS)`, and strengthened `_STATE_COLUMN` in `tests/unit/django/test_narrow_reads.py` to reject any `SELECT` reference to `state`.

### 3. Align `_db_now()` and `Now()` clocks on SQLite
- **Location:** `src/talktoharnesses/django/persistence.py:L307-L334, L2471-L2480`
- **Summary:** `_locked_aggregates()` annotates `db_now=Now()` (SQLite `STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')`, millisecond precision) while `_db_now()` uses `SELECT CURRENT_TIMESTAMP` (whole-second truncated), creating up to 999 ms clock skew between lease acquisition/renewal and fenced ownership checks on SQLite.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Updated `_db_now()` in `src/talktoharnesses/django/persistence.py` to execute `SELECT STRFTIME('%Y-%m-%d %H:%M:%f', 'NOW')` on SQLite (matching Django's `Now()`), and added `test_subsecond_lease_acquired_by_db_now_passes_fenced_commit` in `tests/unit/django/test_narrow_reads.py`.

### 4. Deduplicate `_commit_facade_mutation` onto `_commit_batch` and reuse `mark_processes_orphaned`
- **Location:** `src/talktoharnesses/django/persistence.py:L406-L411, L854-L915, L2731-L2735, L4057-L4125`
- **Summary:** `persistence.py` grew to 4,134 lines while `_commit_facade_mutation` duplicates the OCC checks, aggregate write, event insert, command upsert, and projection call of `_commit_batch`, and `_claim_expired_conversations` duplicates `mark_processes_orphaned` inline.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Delegated `_commit_facade_mutation` to `self._commit_batch(..., locked_row=row)` (keeping ownership/soft-delete validation and optional `InteractionAnswerRecord` bulk insert), and generalized `mark_processes_orphaned` to accept `UUID | Collection[UUID]` and reused it in `_claim_expired_conversations`.

### 5. Clean up replay API drift in `service.py`
- **Location:** `src/talktoharnesses/application/service.py:L1529-L1590`, `src/talktoharnesses/django/api/sse.py:L90-L122`, `tests/unit/django/test_sse.py:L95-L115`
- **Summary:** Adding `replay_stream` leaves `replay_stream_events` unused in production (kept only for a test shim), leaves `replay_events` loading full conversation snapshots for its ownership check, and only short-circuits `after_sequence > high_water` instead of `>=`, issuing empty `SELECT`s when caught up.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Switched `TalkToHarnessesService.replay_events` to check ownership via `get_high_water_sequence`, short-circuited both `replay_events` and `replay_stream` on `after_sequence >= high_water`, removed dead `replay_stream_events`, and updated `tests/unit/application/test_service.py` and `tests/unit/django/test_sse.py` to test and patch `replay_stream` directly.

### 6. Avoid reloading the worker snapshot after `was_first_write` in `cancel_open_for_interrupt`
- **Location:** `src/talktoharnesses/application/interaction_broker.py:L275-L313`
- **Summary:** `cancel_open_for_interrupt` uses an `enumerate`/`if index > 0:` branch to re-read `get_worker_snapshot` before every cancellation after the first, even though on `resolution.was_first_write` the broker already holds the newly committed `result.state` in memory.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f19c32f`. Removed `enumerate`/`index > 0` in `InteractionBroker.cancel_open_for_interrupt`, carried `state = result.state` forward on `resolution.was_first_write` while reloading only on a lost race, and updated `test_interrupt_cancels_only_open_interactions_reading_snapshot_once` in `tests/unit/application/test_interaction_broker.py` to assert `worker_snapshots == 1`.
