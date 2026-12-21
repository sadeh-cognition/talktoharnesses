# Strict Review — Round 08

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `176f33cb`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `tth-harness` bypasses `tth_types.turn_failures.provider_failure_code` and duplicates provider error handling
- **Location:** `tth-harness/src/tth_harness/providers/openai_compat.py:L253-L286`, `tth-harness/src/tth_harness/providers/anthropic.py:L183-L216`, `tth-harness/src/tth_harness/providers/base.py:L1-L128`, `tth-harness/src/tth_harness/agent/loop.py:L288-L308`
- **Summary:** Unlike all other splits, `tth-harness` never calls `tth_types.turn_failures.provider_failure_code(...)`: both providers duplicate HTTP `>= 400` and SSE `error` handling and raise `DomainError(ErrorCode.PROTOCOL_ERROR, ...)`, misclassifying 429 rate limits, 401 auth errors, 529 overloads, and SSE `overloaded_error` / `rate_limit_error` events as `protocol_error` and silently disabling Agentbahn's automatic capacity retries.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `ProviderError`, `raise_for_provider_http_error`, and `raise_for_provider_stream_error` backed by `tth_types.turn_failures.provider_failure_code` in `tth-harness/src/tth_harness/providers/base.py`, replaced duplicated HTTP `>= 400` and SSE `error` blocks in `providers/openai_compat.py` and `providers/anthropic.py`, caught `ProviderError` in `agent/loop.py` to emit canonical `TurnFailedPayload.error_code` values, and updated/added regression tests in `tth-harness/tests/test_providers.py` (`130552c`).

### 2. Clean completion in `run_turn` bypasses transcript repair, leaving trailing `role="tool"` or `role="user"` messages
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L124-L143,L213-L240,L266-L280`
- **Summary:** Round 07 added `repair_transcript` for abnormal exits, but clean completion (`completed_cleanly = True`) bypasses it, so an empty or reasoning-only iteration after a tool call leaves `messages[-1].role == "tool"` and an empty iteration after a mid-turn steer leaves an unanswered trailing `role="user"`, corrupting subsequent turns on strict-alternation providers.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Unified clean and abnormal turn exits through `finalize_transcript(closing_note)` in `tth-harness/src/tth_harness/agent/loop.py` (removing the separate rollback check in the clean-exit branch) and added regression tests for empty post-tool and post-steer iterations in `tth-harness/tests/test_loop.py` (`130552c`).

### 3. `ToolExecutor._run_shell` scopes `ALLOW_SESSION` without `cwd` and checks `cwd.is_dir()` before approval
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L482-L522`
- **Summary:** `session_key=f"shell:{command}"` omits `cwd`, letting a session approval for a relative command like `./check.sh` in the workspace bypass approval in another directory; meanwhile `if not cwd.is_dir():` runs before `_require_approval` and `command_allowed`, creating a pre-approval directory-existence oracle.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Scoped `ToolExecutor._run_shell` session approvals to `f"shell:{cwd}:{command}"`, moved `if not cwd.is_dir():` after the command guard and `_require_approval` in `tth-harness/src/tth_harness/agent/tools.py`, and added regression tests in `tth-harness/tests/test_tools.py` (`130552c`).

### 4. `_narrator_spec` in `run_narrator` still uses a dead `isinstance(spec, HarnessLmSpec)` check instead of `supports_codebase_tools` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/run_narrator/services.py:L147-L155`
- **Summary:** `_narrator_spec` still checks tautological `isinstance(spec, HarnessLmSpec)` rather than `spec.supports_codebase_tools`, allowing tool-less `mode="model"` agents through `harness_kind_activated`, `narration_unavailable_reason`, `resolve_run_narrator`, and `claim_due_probes` inconsistently with `ProjectRunNarratorSettings.clean`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `e50fb2f3`.
