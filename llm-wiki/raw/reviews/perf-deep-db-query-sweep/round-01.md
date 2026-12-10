# Strict Review — Round 01

- **Date:** 2026-12-10
- **Branch:** `perf/deep-db-query-sweep`
- **Base:** `master` (`85711faf`)
- **Reviewed HEAD:** `22a36131`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Deep database query-efficiency sweep
- **User Decision:** `fix all, record and commit`

## Findings and Decisions

### 1. Worker clock mixed with DB `Now()` for command leases (plus dead `_renew_lease`)
- **Location:** `src/talktoharnesses/application/command_processor.py:L592-L644`, `L1671-L1680`
- **Summary:** `_deliver_command` computes `lease_expires_at` from the worker's Python `self._clock()` instead of database `Now()`, mixing clock sources with every other lease check and leaving `_renew_lease` as dead code.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added optional `lease_duration` to `update_command` and `commit_turn_batch` so `DjangoPersistence` computes `lease_expires_at` from DB `Now()` on the already-locked aggregate row, updated `CommandProcessor._deliver_command` to pass `lease_duration`, removed dead `_renew_lease`, and added `test_command_lease_extension_uses_db_clock` (`1fd2b58`).

### 2. `TurnStartedPayload` forgotten in `known_turns.discard`, side-channel dicts, and `materialize.py` pushed over 1k lines (812 → 1,002)
- **Location:** `src/talktoharnesses/django/materialize.py:L85-L237`, `L593-L600`; `src/talktoharnesses/django/persistence.py:L969-L1089`
- **Summary:** `known_turns.discard` omits `TurnStartedPayload` (causing `_ensure_turn` to skip creating a missing `TurnRecord`), two raw interaction-meta dicts and fallback `event.type` string checks are threaded through `_commit_batch`, and `materialize.py` crossed 1,000 lines.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Discarded `TurnStartedPayload` from `known_turns` (with regression test `test_turn_started_materializes_missing_turn_even_when_active_turn_is_set`), fixed the `_BODY_SEARCH_TEXT_PAYLOADS` comment, replaced the two raw side-channel dicts and `event.type` string checks with typed `InteractionProjectionMeta` handled inside `materialize_projections`, and extracted `src/talktoharnesses/django/search_materialize.py`, reducing `materialize.py` to 936 lines (`1fd2b58`).

### 3. TOCTOU race, duplicated `select_for_update()`, and boolean flag in `_commit_interaction_resolution`
- **Location:** `src/talktoharnesses/django/persistence.py:L1189-L1294`
- **Summary:** Reloading the matched approval rule under `select_for_update()` without re-verifying it against the interaction creates a TOCTOU mismatch between the audited rule and committed decision, and duplicates the lock query behind a `locked_rule_from_auto` boolean flag.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `_match_and_lock_automatic_rule`, removed `locked_rule_from_auto` and the duplicated lock block, verified that the locked rule still matches with the same decision (falling back to a locked principal re-evaluation if mutated or deleted concurrently), and skipped rule queries when `blocked=True` (`1fd2b58`).

### 4. Copy-pasted SSE streaming loop (`sse.py`) and duplicated `replay_initial_stream` (`service.py`)
- **Location:** `src/talktoharnesses/django/api/sse.py:L90-L115`, `L204-L376`; `src/talktoharnesses/application/service.py:L1600-L1646`
- **Summary:** `open_sse_stream`/`_live_sse` duplicates the entire body of `iter_sse`, and `replay_initial_stream` duplicates `replay_stream` differing in a single method call.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Collapsed `replay_initial_stream` into `TalkToHarnessesService.replay_stream(..., include_deleted: bool = True)` and unified `open_sse_stream` and `iter_sse` over a single `_open_sse` + `_live_sse` implementation (`1fd2b58`).

### 5. Domain DTO `InteractionResolutionResult` polluted with untyped `Any` in-process handoff fields
- **Location:** `src/talktoharnesses/domain/models.py:L816-L820`; `src/talktoharnesses/application/interaction_broker.py:L391-L401`; `src/talktoharnesses/django/persistence.py:L1372-L1379`
- **Summary:** `InteractionResolutionResult` carries `committed_state: Any` and `committed_events: tuple[Any, ...]` with `exclude=True` purely as an internal handoff, leaking persistence plumbing into `domain/models.py` with `Any` types.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed `committed_state` and `committed_events` from `domain/models.py:InteractionResolutionResult` and introduced strictly typed `CommittedInteractionResolution(InteractionResolutionResult)` in `src/talktoharnesses/application/persistence_types.py` returned by `commit_interaction_resolution` (`1fd2b58`).

### 6. Canonical usage-summation logic duplicated into `DjangoPersistence`, plus 80-line copy-paste of `_persist_interaction_answer`
- **Location:** `src/talktoharnesses/django/persistence.py:L3108-L3188`, `L4104-L4158`
- **Summary:** `_commit_recovery_batch` duplicates all 20 fields of `InteractionAnswerRecord`/`InteractionAuditRecord` construction from `_persist_interaction_answer`, and `_summarize_conversation_usage` reimplements `application.usage_totals.summarize_conversation_usage` inline.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `_build_interaction_answer_and_audit` shared by `_persist_interaction_answer` and `_commit_recovery_batch`, and added `summarize_usage_parts` + `_format_costs` to `application/usage_totals.py` used by `projection_store.conversation_usage` (`1fd2b58`).

### 7. File-size explosion and protocol bloat: `application/persistence.py` crossed 1k lines (989 → 1,046) and `django/persistence.py` grew +598 lines to 4,502
- **Location:** `src/talktoharnesses/application/persistence.py:L707-L714`; `src/talktoharnesses/django/persistence.py:L3357-L4430`
- **Summary:** `application/persistence.py` crossed 1k lines and uses an untyped 4-tuple for `preview_all_retention`, while `django/persistence.py` grew +598 lines to 4,502 lines with repeated `_page_*` boilerplate and inline column tuples.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Split value types into `application/persistence_types.py` (bringing `application/persistence.py` to 952 lines), typed `preview_all_retention` to return `DryRunCounts`, and extracted `django/projection_store.py` (856 lines, with shared column constants and `_page_owned_rows`) and `django/harness_store.py` (172 lines), bringing `django/persistence.py` down to 3,765 lines (`1fd2b58`).

### 8. Ad-hoc control-flow plumbing and boolean flags across application/runtime call chains
- **Location:** `src/talktoharnesses/application/command_processor.py:L1297`, `L1356`, `L1506`, `L1581-L1596`; `src/talktoharnesses/application/service.py:L1291-L1294`, `L1382-L1395`; `src/talktoharnesses/runtime/manager.py:L1622-L1664`; `src/talktoharnesses/application/worker_coordinator.py:L300-L314`, `L1127-L1142`
- **Summary:** Reload-avoidance changes added a mutable 1-element list box `last_committed`, a `probe_loaded` boolean flag in `_validate_switch_target`, duplicated release checks in `RuntimeManager.close_idle`, and duplicated active-command prefiltering in `WorkerCoordinator`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `last_committed_state`/`note_committed_state` on `DeltaBatcher` to remove the mutable `last_committed` list box, replaced `probe_loaded: bool` with a typed `_UNSET` sentinel in `_validate_switch_target`, collapsed `RuntimeManager.close_idle` into a single two-pass loop, and extracted `WorkerCoordinator._active_fenced_conversations` (`1fd2b58`).
