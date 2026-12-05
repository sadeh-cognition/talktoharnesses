# Strict Review — Round 02

- **Date:** 2026-12-05
- **Branch:** `feature/chat-forking`
- **Base:** `master` (`97ec6fb`)
- **Reviewed HEAD:** `1be6c02`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Fork conversations](../../wiki/requirements/fork-conversations.md)
- **User Decision:** "fix all, record and commit"

## Findings and Decisions

### 1. Paginate `page_messages` by `order_index` and index `(conversation, -order_index, -message_id)` on `MessageRecord`
- **Location:** `src/talktoharnesses/django/persistence.py:L3775-L3795`, `src/talktoharnesses/django/models.py:L165-L173`, `tests/runtime/memory_persistence.py:L2507-L2547`, `tests/test_fork_persistence.py:L69-L70`
- **Summary:** `_page_messages` still orders by `("-created_at", "-message_id")` with `apply_desc_datetime_cursor`, scrambling multi-page forks whose copied messages share one `created_at` and random UUIDs, while `MessageRecord` lacks an index on `(conversation, -order_index, -message_id)` needed by both message pagination and `_next_item_order_index`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a0e5b25`. Switched `_page_messages` in `DjangoPersistence` (and `MemoryPersistence.page_messages`) to order by `("-order_index", "-message_id")` using `apply_desc_int_cursor`, added `tth_message_order_idx` on `MessageRecord` in `src/talktoharnesses/django/models.py` and migration `0011_message_order_index.py` (appended to `COMMITTED_MIGRATIONS`), and asserted exact descending multi-page order in `tests/test_fork_persistence.py`.

### 2. Include `PlanRecord` in `_next_item_order_index` and collapse duplicated item-order lookup paths
- **Location:** `src/talktoharnesses/django/materialize.py:L188-L218, L373-L410`
- **Summary:** `PlanCreatedPayload`/`PlanUpdatedPayload` calls `_next_item_order_index`, but `_next_item_order_index` omits `PlanRecord`, allowing duplicate `order_index` values after a plan on forked/imported conversations while `event.sequence <= highest_copied`; meanwhile `_message_order_index` and the inline `PlanRecord`/`ToolRecord` lookups duplicate the same preserve-or-allocate pattern.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a0e5b25`. Included `PlanRecord` in `_next_item_order_index` via `_ORDERED_ITEM_MODELS = (MessageRecord, ToolRecord, PlanRecord)`, collapsed `_message_order_index` and the inline `PlanRecord`/`ToolRecord` lookups into `_item_order_index`, and added coverage in `tests/test_fork_persistence.py` verifying distinct strictly increasing `order_index` values across a post-fork live turn's user prompt, created/updated plan, tool, and assistant reply.

### 3. Pass an explicit `batch_size` to `bulk_create` in `_materialize_imported_handoff`
- **Location:** `src/talktoharnesses/django/persistence.py:L1785-L1790`
- **Summary:** Calling `bulk_create` without `batch_size` sends all rows in one parameterized `INSERT` on PostgreSQL (`BaseDatabaseOperations.bulk_batch_size` returns `len(objs)`), which exceeds PostgreSQL/psycopg's 65,535 bind-parameter ceiling on unbounded forks above ~6,550 messages or tools.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `a0e5b25`. Added `_IMPORT_BULK_BATCH_SIZE = 500` in `src/talktoharnesses/django/persistence.py` and passed `batch_size=_IMPORT_BULK_BATCH_SIZE` to all three `bulk_create` calls in `_materialize_imported_handoff`.
