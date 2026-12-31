# Strict Review — Round 16

- **Date:** 2026-12-31
- **Branch:** `master`
- **Base:** `b918e0b275a647d4c4cadaac50cef1a3441471d9`
- **Reviewed HEAD:** `b918e0b275a647d4c4cadaac50cef1a3441471d9` (working tree)
- **Harness / Model:** Antigravity / Gemini
- **Feature / Requirement:** [Export and Import Transcripts](../../../wiki/requirements/export-and-import-transcripts.md), [Fork Conversations](../../../wiki/requirements/fork-conversations.md)
- **User Decision:** fix all (without committing)

## Findings and Decisions

### 1. Centralize detached background-task creation instead of scattering Django/asgiref `contextvars.Context()` workarounds across layers — and fix the missed `LoginFlows.begin` task
- **Location:** `src/talktoharnesses/application/command_processor.py:L439-L445`, `src/talktoharnesses/runtime/manager.py:L1814-L1861`, `src/talktoharnesses/remote/sandbox.py:L609-L612`, `src/talktoharnesses/remote/local_splits.py:L357-L361`, `src/talktoharnesses/remote/login_flows.py:L473`
- **Summary:** Four Django-agnostic modules duplicate `contextvars` imports and `asgiref` request-executor explanations on `asyncio.create_task`, while `LoginFlows.begin` (started from `POST /api/v1/credentials/{kind}/logins`) was missed and still inherits the ended request's `CurrentThreadExecutor` and OpenTelemetry span context.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — added canonical `create_detached_task` in `src/talktoharnesses/_tasks.py`, migrated `CommandProcessor.ensure_pump`, `RuntimeManager._install_runtime`, `RuntimeManager._arm_idle_timer`, `SandboxManager._preparation`, `LocalSplits._start`, and `LoginFlows.begin` (with task names and removing duplicated `contextvars` imports/comments), and added `test_sign_in_task_runs_in_a_detached_context` in `tests/unit/remote/test_login_flows.py`.

### 2. Both `RuntimeManager` changes (`_lifecycle_pump` and `_idle`) have zero test coverage, despite the wiki claiming idle reaping is verified
- **Location:** `src/talktoharnesses/runtime/manager.py:L1821-L1861`, `tests/e2e/test_phase10_definition_of_done.py:L312-L343`, `llm-wiki/wiki/requirements/export-and-import-transcripts.md:L33-L37`
- **Summary:** The new HTTP fork test uses an SDK-managed fake adapter without a supervised process and the default 5-minute `idle_reap`, so neither `_lifecycle_pump` nor `_idle` executes; reverting `runtime/manager.py` leaves the test suite green.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — added `test_promoted_candidate_idle_reap_outlives_request_executor` and `test_promoted_candidate_lifecycle_pump_outlives_request_executor` in `tests/runtime/test_candidate_runtime.py` using `sync_to_async(async_to_sync(...))` and a `thread_sensitive=True` persistence wrapper to verify both `_idle` reaping and `_lifecycle_pump` exit persistence after the request executor exits.

### 3. Move or focus the fork HTTP regression test out of Phase 10 DoD boilerplate, clean up its loop tasks, and cite test evidence on `export-and-import-transcripts.md`
- **Location:** `tests/e2e/test_phase10_definition_of_done.py:L312-L343`, `tests/unit/django/test_api_fork.py`, `llm-wiki/wiki/requirements/export-and-import-transcripts.md:L64-L72`
- **Summary:** The fork expired-executor test was added to Phase 10's journey suite using unrelated approval/replay helpers and left live tasks on the test loop, while `export-and-import-transcripts.md` lacked a `Test evidence` citation for the new behavior.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — reverted `tests/e2e/test_phase10_definition_of_done.py`, moved `test_first_turn_completes_after_the_fork_request_returns` to `tests/unit/django/test_api_fork.py` with a minimal `_LiveForkAdapter` and explicit processor/runtime teardown on the test loop, and updated `Implementation evidence` and `Test evidence` in `llm-wiki/wiki/requirements/export-and-import-transcripts.md` and `llm-wiki/wiki/requirements/fork-conversations.md`.
