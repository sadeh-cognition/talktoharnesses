# Strict Review — Round 02

- **Date:** 2026-12-07
- **Branch:** `perf/db-query-efficiency`
- **Base:** `master` (`0e34d40`)
- **Reviewed HEAD:** `cfc6080`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Database query efficiency across persistence and materialization
- **User Decision:** "fix all, record and commit"

## Findings and Decisions

### 1. `_touches_binding` omits `TranscriptImportedPayload`, dropping `ConversationBindingRecord` on every transcript import and fork
- **Location:** `src/talktoharnesses/django/materialize.py:L99-L110`, `src/talktoharnesses/django/persistence.py:L1731-L1786`
- **Summary:** Round 01 Fix #2 replaced `binding_changed` with `_touches_binding(events)`, omitting `TranscriptImportedPayload`. Because `ConversationSeeder` commits imported and forked conversations with `(TranscriptImportedPayload(...),)` via `commit_transcript_import`, `sync_active_binding` is skipped and those conversations get zero `ConversationBindingRecord` rows, breaking `delete_harness`'s active-turn guard and relational binding history.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e5fa405`. Added `TranscriptImportedPayload` to `_BINDING_PAYLOADS` in `src/talktoharnesses/django/materialize.py` and added `test_transcript_import_materializes_active_binding` in `tests/unit/django/test_materialize.py`.

### 2. Collapse the redundant double-query lookup in `_commit_facade_mutation`
- **Location:** `src/talktoharnesses/django/persistence.py:L4053-L4075`
- **Summary:** `_commit_facade_mutation` runs `_locked_for_commit().filter(..., deleted_at__isnull=True).first()` and on a miss runs the same locked query again without `deleted_at__isnull=True` just to check `row.deleted_at is not None and state.conversation.deleted_at is None`. Dropping `deleted_at__isnull=True` collapses both queries into one read and one guard with identical semantics.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e5fa405`. Collapsed `_commit_facade_mutation` in `src/talktoharnesses/django/persistence.py` to a single `_locked_for_commit().filter(conversation_id=..., owner_id=...).first()` query and guard, and added `test_facade_mutation_checks_missing_and_deleted_in_one_select` in `tests/unit/django/test_combined_reads.py`.

### 3. Reuse `_locked_aggregates()` in `_renew_owned_conversation_leases` to eliminate the separate `_db_now()` round-trip
- **Location:** `src/talktoharnesses/django/persistence.py:L2781-L2811`
- **Summary:** `_renew_owned_conversation_leases` still issues a separate `_db_now()` query up front and builds `ConversationAggregate.objects.select_for_update()` directly instead of reusing `_locked_aggregates()` (`select_for_update().annotate(db_now=Now())`), costing an extra round-trip on every worker heartbeat (including idle workers owning zero conversations).
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `e5fa405`. Switched `_renew_owned_conversation_leases` in `src/talktoharnesses/django/persistence.py` to query `_locked_aggregates().filter(runtime_worker_id=worker_id).order_by("conversation_id").values_list(..., "db_now")`, returning early on empty rows and using `_db_datetime(rows[0][3])`; strengthened `test_lease_renewal_reports_lost_and_renews_the_rest_in_fixed_statements` in `tests/unit/django/test_batched_writes.py` to assert no separate clock query and a single query for idle workers.
