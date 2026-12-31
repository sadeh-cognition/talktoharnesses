# Strict Review — Round 17

- **Date:** 2026-12-31
- **Branch:** `master`
- **Base:** `b918e0b275a647d4c4cadaac50cef1a3441471d9`
- **Reviewed HEAD:** `b918e0b275a647d4c4cadaac50cef1a3441471d9` (working tree)
- **Harness / Model:** Antigravity / Gemini
- **Feature / Requirement:** [Export and Import Transcripts](../../../wiki/requirements/export-and-import-transcripts.md), [Fork Conversations](../../../wiki/requirements/fork-conversations.md)
- **User Decision:** fix all (without committing)

## Findings and Decisions

### 1. Deduplicate the request-executor promotion harness, fix the runaway spin loop on regression, and guard `mgr.shutdown()` in `test_candidate_runtime.py`
- **Location:** `tests/runtime/test_candidate_runtime.py:L318-L420`
- **Summary:** Both new runtime-manager tests copy-paste the 13-line request-executor promotion boilerplate with redundant `# type: ignore[union-attr]`, leave `await mgr.shutdown()` outside `try ... finally:`, and `gated_sleep` never clears `release_idle`, causing `_idle()` to spin in a tight infinite exception-logging loop on regression.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — extracted `_promote_candidate_in_request` (narrowing `state.binding` once without `# type: ignore`), cleared `release_idle` inside `gated_sleep`, and wrapped both tests in `try ... finally: await mgr.shutdown()`.

### 2. Remove avoidable `# type: ignore[method-assign]`, unguarded teardown, and dead setup in the remaining new tests
- **Location:** `tests/unit/remote/test_login_flows.py:L812-L832`, `tests/unit/django/test_api_fork.py:L207-L237`
- **Summary:** `test_sign_in_task_runs_in_a_detached_context` directly overwrites `host.terminals.open` with `# type: ignore[method-assign]` and leaves `host.flows.cancel(...)` unguarded on assertion failure; `_LiveForkAdapter.__init__` passes unused `seed_reply="silent"` despite overriding `events()`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree — switched `test_sign_in_task_runs_in_a_detached_context` to `monkeypatch.setattr` with `try ... finally: await host.flows.cancel(...)`, and dropped the unused `seed_reply="silent"` argument in `_LiveForkAdapter.__init__`.
