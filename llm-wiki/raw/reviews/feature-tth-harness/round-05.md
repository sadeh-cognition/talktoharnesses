# Strict Review — Round 05

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `8929f25f`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `tth-harness` drops streamed text/reasoning and leaves tool records stuck at `unknown` on mid-stream interruption or failure
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L122-L176,L250-L275,L290-L360`
- **Summary:** `streamed_message` and `streamed_reasoning` are scoped inside the iteration loop and never completed before `TurnInterruptedPayload` or `TurnFailedPayload`, losing streamed text/reasoning and held-back redactor tails in the materializer; cancelling or failing inside `_execute_tool_call` also leaves `ToolRecord` stuck at `outcome="unknown"`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Hoisted `streamed_message` and `streamed_reasoning` with a `close_open_streams()` helper invoked at iteration end and before every terminal `TurnInterruptedPayload` / `TurnFailedPayload`, wrapped `_execute_tool_call` so cancelled/errored tool calls emit `ToolCompletedPayload(outcome=ToolOutcome.CANCELLED)` or `ToolFailedPayload`, and added regression tests in `tth-harness/tests/test_harness_adapter.py` (`f873cb2`).

### 2. `HarnessKind.HARNESS` breaks whenever `TTH_SANDBOX_CREDENTIAL_OPTIONAL` is explicitly configured
- **Location:** `src/talktoharnesses/remote/sandbox_specs.py:L193-L203`, `src/talktoharnesses/remote/sandbox.py:L217-L224,L260-L273`, `src/talktoharnesses/remote/sandbox_auth.py:L101-L120`
- **Summary:** Piggybacking `HarnessKind.HARNESS` on `credential_optional=True` causes explicit `TTH_SANDBOX_CREDENTIAL_OPTIONAL=""` or `opencode` overrides to drop `HARNESS`, making `HostCredentials.problem()` reject every `tth-harness` sandbox launch with `SANDBOX_CREDENTIAL_MISSING` despite host-relayed providers.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `HarnessSandboxSpec.uses_native_credentials` (`False` when `auth_file is None` and `not default_env_passthrough`), removed `credential_optional=True` from `HarnessKind.HARNESS`, updated `SandboxConfig.host_credentials` and `HostCredentials.problem()` to skip native credential checks when `not uses_native_credentials`, and updated/added regression tests in `tests/unit/remote/test_isolated_sandbox.py` and `tests/test_provider_relay.py` (`f873cb2`).

### 3. `tools.py` breaks standard `**/*.py` globs, runs `os.walk` synchronously on the event loop, and buffers unbounded subprocess output in RAM
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L196-L227,L342-L382,L492-L505,L550-L595,L645-L660`
- **Summary:** `_glob` uses `fnmatch` (missing top-level files for `**/*.py` and letting `*` cross `/`), `_glob` and `_grep`'s Python fallback run `os.walk` synchronously on the asyncio event loop, `_run_subprocess` buffers unbounded `stdout`/`stderr` via `proc.communicate()`, and `_read_file` validates line bounds after requesting approval.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added POSIX `**` glob matching (`_compile_glob_pattern` / `_glob_matches`), offloaded `_walk_glob` and `_python_grep` to `asyncio.to_thread`, replaced `proc.communicate()` in `_run_subprocess` with capped incremental stream readers (`MAX_CAPTURE_BYTES`, stopping early for `rg`), moved `_read_file` line-bound validation before `_require_approval`, and added regression tests in `tth-harness/tests/test_tools.py` (`f873cb2`).

### 4. `McpBridge._parse_sse_jsonrpc` ignores JSON-RPC `id` and `call_tool` returns unbounded output
- **Location:** `tth-harness/src/tth_harness/agent/mcp_bridge.py:L113-L139,L182-L232`
- **Summary:** `_parse_sse_jsonrpc` returns the last SSE JSON object without matching `id == req_id`, allowing trailing server notifications to overwrite real responses/errors with `{}`, and `call_tool` returns unbounded output into the transcript.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Matched `parsed.get("id") == expected_id` (falling back only to `result`/`error` frames) in `_parse_sse_jsonrpc`, capped MCP tool output at `MAX_MCP_OUTPUT_CHARS`, and added regression tests in `tth-harness/tests/test_mcp_bridge.py` (`f873cb2`).

### 5. Dead `dspy_lm`-era `runtime_not_needed` branch in `project_setup` and unnecessary `bool | None` optionality on `SelectsAgent.requires_codebase_tools` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/project_workflows/setup.py:L115-L165`, `agentbahn/agentbahn/workflows/policies.py:L124-L148`, `agentbahn/agentbahn/workflows/steps.py:L279-L280,L373-L374`
- **Summary:** `project_setup` still computes a dead `coding` aggregate and `runtime_not_needed` branch with stale comments claiming model-only projects need no runtime, while `SelectsAgent.requires_codebase_tools` is typed `bool | None` despite always being normalized to `bool`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `c77a1ec9`.
