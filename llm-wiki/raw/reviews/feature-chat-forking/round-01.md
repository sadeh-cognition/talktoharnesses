# Strict Review — Round 01

- **Date:** 2026-12-05
- **Branch:** `feature/chat-forking`
- **Base:** `master` (`97ec6fb`)
- **Reviewed HEAD:** `4f2a8d9`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Fork conversations](../../wiki/requirements/fork-conversations.md)
- **User Decision:** "fix all, record and commit"

## Findings and Decisions

### 1. Unify `order_index` as conversation-wide canonical order and order snapshot rows canonically
- **Location:** `src/talktoharnesses/application/transcripts.py:L76-L139`, `src/talktoharnesses/django/materialize.py:L188-L196, L364-L378`, `src/talktoharnesses/django/persistence.py:L3435-L3446, L3800-L3810`, `src/talktoharnesses/domain/models.py:L742-L760`, `tests/runtime/memory_persistence.py:L2126-L2161`
- **Summary:** `copied_handoff` and `transcript_to_handoff` reset `order_index` per turn to `1..k` while `materialize.py`, `_build_conversation_snapshot`, and `_page_tools` treat `order_index` as conversation-wide monotonic order; meanwhile `_build_conversation_snapshot` still orders messages by `(created_at, message_id)`. This scrambles copied messages in snapshots, inverts tools across multi-turn forks, and causes post-fork live tools (`event.sequence`) to sort older than copied tools.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f4f8594`. Numbered `order_index` conversation-wide (`1..N`) in `copied_handoff` (removing the `placed` dict) and `transcript_to_handoff`; added `_next_item_order_index` in `django/materialize.py` so live messages and tools strictly follow copied rows; updated `_build_conversation_snapshot` (and `MemoryPersistence`) to order messages and tools by `(turn_order, order_index, ...)`, aligned `MemoryPersistence.page_tools` with `order_index`, updated `domain/models.py` comments, and added multi-turn + post-fork live turn ordering coverage in `tests/test_fork_persistence.py`.

### 2. Remove unbounded `turn_ids` from `TranscriptImportedPayload`
- **Location:** `tth-types/src/tth_types/events.py:L463-L477`, `src/talktoharnesses/application/service.py:L930-L948`, `src/talktoharnesses/application/persistence.py:L603-L608`
- **Summary:** Adding an unbounded `turn_ids: tuple[UUID, ...]` to `TranscriptImportedPayload` breaks the bounded-event invariant (especially since forks bypass the 5,000-entry transcript cap) and duplicates `TurnProjection.copied` already exposed on snapshots and paged turns.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f4f8594`. Removed `turn_ids` from `TranscriptImportedPayload` in `tth-types/src/tth_types/events.py`, restored the bounded notification docstring, updated `ConversationSeeder._seed_conversation` to emit only counts, and updated tests and `llm-wiki/wiki/requirements/fork-conversations.md` + `llm-wiki/wiki/log.md`.

### 3. Enforce `approval_subject` on keyed fork retries and isolate fork idempotency keys with a dedicated namespace
- **Location:** `src/talktoharnesses/application/service.py:L760-L842`, `tests/unit/django/test_api_fork.py:L96-L133`
- **Summary:** `_imported_conversation` checks `harness_id` on idempotency replay but ignores `approval_subject`, silently returning a fork bound to a different approval subject instead of raising `IDEMPOTENCY_CONFLICT`; meanwhile `fork_conversation` leaks `_seeded_once`'s `\0` delimiter via `scope=f"fork\0{conversation_id}"` on `_IMPORT_KEY_NAMESPACE`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f4f8594`. Added `approval_subject` comparison to `ConversationSeeder._replayed_conversation` (raising `ErrorCode.IDEMPOTENCY_CONFLICT` on mismatch), gave forks a dedicated `_FORK_KEY_NAMESPACE` UUID with structured `scope_parts`, and added unit + HTTP API tests in `tests/unit/application/test_conversation_fork.py` and `tests/unit/django/test_api_fork.py`.

### 4. Extract `ConversationSeeder` out of `service.py`
- **Location:** `src/talktoharnesses/application/service.py:L206-L207, L702-L968`
- **Summary:** Adding fork/seeding orchestration directly onto `TalkToHarnessesService` pushed the already-oversized `service.py` from 1,822 to 1,914 lines, even though export/import/fork seeding and its `_import_locks` state form a self-contained collaborator like `InteractionBroker` and `ReadinessProbeMonitor`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f4f8594`. Extracted `ConversationSeeder` into `src/talktoharnesses/application/seeding.py` owning export, import, fork, seeding, and key locks, reducing `src/talktoharnesses/application/service.py` from 1,914 to 1,671 lines with thin delegation methods.

### 5. Collapse `_recompute_derived_title` to one query and batch `_materialize_imported_handoff` with `bulk_create`
- **Location:** `src/talktoharnesses/django/materialize.py:L542-L546`, `src/talktoharnesses/django/persistence.py:L1711-L1775`
- **Summary:** `_recompute_derived_title` runs two queries on copied-only conversations instead of ordering by `turn__copied` first, and `_materialize_imported_handoff` issues one `.create()` per row inside `@transaction.atomic` for unbounded forks instead of batching via `bulk_create`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `f4f8594`. Collapsed `_recompute_derived_title` in `src/talktoharnesses/django/materialize.py` to a single `.order_by("turn__copied", "turn__order_index", "order_index", "message_id").first()` query, and replaced row-by-row `.create()` calls in `DjangoPersistence._materialize_imported_handoff` with three `bulk_create` calls for turns, messages, and tools.
