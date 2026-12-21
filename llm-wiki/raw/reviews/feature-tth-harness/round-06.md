# Strict Review — Round 06

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `cd4b75da`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. Regression from Round 05: `_run_subprocess(stop_on_limit=True)` cancels its own reader tasks and aborts the turn whenever `grep` exceeds `MAX_CAPTURE_BYTES`
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L341-L394`
- **Summary:** When `rg` output exceeds `MAX_CAPTURE_BYTES`, `asyncio.wait({both, stopper}, return_when=FIRST_COMPLETED)` returns `stopper` while `stderr_task` is still reading, cancels `both` (which cancels `stderr_task`), and causes `await asyncio.gather(stdout_task, stderr_task)` to raise `asyncio.CancelledError`, aborting the entire turn with `TurnInterruptedPayload`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced the `stop_event` / `asyncio.wait` cancellation logic with an `on_limit` callback in `_read_stream_capped` inside `tth-harness/src/tth_harness/agent/subprocess_runner.py` that kills the process group when `stop_on_limit=True` so sibling pipes hit EOF cleanly without cancelling reader tasks, and added regression tests in `tth-harness/tests/test_tools.py` (`544304d`).

### 2. `_compile_glob_pattern` crashes the turn with uncaught `re.error` on malformed character classes (and validates after approval), while `tools.py` has grown to 877 lines mixing four concerns
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L178-L216,L685-L705`
- **Summary:** `_compile_glob_pattern` passes unvalidated `[...]` character classes straight into `re.compile(...)` so patterns like `[]` or `[z-a]` raise uncaught `re.error` after approval and fail the entire turn; meanwhile `tools.py` has grown to 877 lines bundling schemas, glob/grep helpers, subprocess execution, and `ToolExecutor`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Validated `compile_glob_pattern(pattern)` before `_require_approval` in `ToolExecutor._glob` returning `ToolExecutionResult(ToolOutcome.FAILURE, ...)` on `re.error`, decomposed `tools.py` (877 -> 558 lines) by extracting `tool_schemas.py`, `search.py`, and `subprocess_runner.py`, and added regression tests in `tth-harness/tests/test_tools.py` (`544304d`).

### 3. Managed `llama_cpp` configs silently inherit `TTH_LLAMA_CPP_API_KEY` from the host environment, leaking credentials across hosts and breaking keyless managed configs
- **Location:** `src/talktoharnesses/remote/provider_configs.py:L143-L165`
- **Summary:** When `has_managed` is `True`, `_resolve_state` still falls back to `env_url` and `env_key`, forwarding an env-configured `TTH_LLAMA_CPP_API_KEY` to a different managed `llama_cpp` server and making keyless managed configs impossible in Agentbahn's UI whenever the env var is set.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Made managed entries authoritative in `_resolve_state` (`base_url = stored.base_url or spec.default_base_url`, `api_key = managed_api_key` with no fallback to host env vars) in `src/talktoharnesses/remote/provider_configs.py`, and added a regression test in `tests/test_provider_relay.py` (`544304d`).
