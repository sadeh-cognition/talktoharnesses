# Strict Review — Round 02

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `80cb3717`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all then commit`

## Findings and Decisions

### 1. Half-migrated `requires_codebase_tools` capability model breaks bulk step assignment, permits mutating in-use coding agents into `model` mode, and leaves workflow UIs filtering on tautological `allowed_agent_kinds` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/workflows/policies.py:L119-L170`, `agentbahn/agentbahn/workflows/catalog.py:L751-L779`, `agentbahn/agentbahn/agent_configurations/services.py:L219-L228`, `agentbahn/agentbahn/agent_configurations/tags.py:L211-L221`, `agentbahn/agentbahn/workflows/schemas.py:L191`, `agentbahn/frontend/src/workflowStartReadiness.ts:L15-L22`, `agentbahn/frontend/src/components/WorkflowStepAgentsSettings.tsx:L81-L219`, `agentbahn/frontend/src/components/WorkflowStepConfig.tsx:L105-L122`, `agentbahn/frontend/src/components/settings/StepAgentsSettings.tsx:L155-L250`, `agentbahn/frontend/src/components/WorkflowRunOptions.tsx:L108`, `agentbahn/frontend/src/components/CreateAgentTagModal.tsx:L38`
- **Summary:** `apply_workflow_step_agent_to_all` still checks `allowed_agent_kinds` and writes `mode="model"` tags onto coding-agent steps; `update_agent_configuration` allows downgrading in-use coding agents to `mode="model"`; workflow API schemas omit `requires_codebase_tools`, leaving all frontend step pickers filtering on tautological `allowed_agent_kinds`; and `SelectsAgent` encodes a magic `None` vs `(HARNESS_LM_KIND,)` distinction.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `6db4aa9b` and regenerated `agentbahn-py` (`4db67fc`) and `agentbahn-ts` (`e1cd6a7`).

### 2. Turn interruption, provider failure, or empty completion in `tth-harness` corrupts persisted transcripts and permanently bricks the session
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L78,L189-L262`, `tth-harness/src/tth_harness/providers/anthropic.py:L45-L90`
- **Summary:** `run_turn` eagerly persists `user` and `assistant(tool_calls=...)` messages before provider/tool completion and saves on every exception, leaving dangling `user` messages, empty `assistant` text messages, or unfulfilled `tool_calls` that cause OpenAI and Anthropic to reject every subsequent turn with HTTP 400.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `repair_transcript` in `tth-harness/src/tth_harness/agent/loop.py` to roll back unanswered user prompts, synthesize tool results for unexecuted tool calls on interruption/error, and omit empty assistant messages; guarded `_format_anthropic_payload` in `providers/anthropic.py` against empty assistant content; and added regression tests in `tth-harness/tests/test_harness_adapter.py` (`f8bafe0`).

### 3. `tth-harness` hand-rolls text/reasoning streaming and exempts itself from redaction instead of reusing the canonical `shared/streamed_text.py` & `shared/redaction.py` already shipped in the split
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L103-L187`, `tth-harness/src/tth_harness/harness/adapter.py:L88-L105`, `tth-harness/src/tth_harness/agent/tools.py:L570-L590`, `tth-harness/src/tth_harness/shared/streamed_text.py`, `tth-harness/src/tth_harness/shared/redaction.py`, `tth-harness/tests/native_stream.py:L19-L22`
- **Summary:** `tth-harness` is the only split with a `"redaction"` contract exemption while shipping 359 lines of unused `shared/streamed_text.py` and `shared/redaction.py`, ignoring `service.py`'s `set_redaction_patterns` hook and hand-rolling streaming event plumbing in `loop.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Implemented `set_redaction_patterns` on `TthHarnessAdapter`, replaced manual streaming state in `agent/loop.py` with `StreamedMessage` and `StreamedReasoning` from `shared/streamed_text.py`, applied `redact(...)` to tool/command/error outputs in `loop.py` and `tools.py`, removed the `"redaction"` exemption in `tth-harness/tests/native_stream.py`, and added regression tests (`f8bafe0`).

### 4. Remaining approval-bypass oracle, subprocess leaks, input crash, and ignored SSE errors in `tth-harness`
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L279-L284,L340-L364,L443-L462,L508-L567`, `tth-harness/src/tth_harness/providers/openai_compat.py:L263-L295`
- **Summary:** `_edit_file` reads unbounded files and probes `old_text` before `_require_approval`; `_grep` spawns untracked `rg` without timeout or cancellation cleanup and `_run_shell` skips killing/reaping on `CancelledError`; `_read_file` crashes on non-integer `start_line` and `_run_shell` accepts `bool` timeouts; and `openai_compat.py` silently ignores in-stream SSE `error` chunks.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Moved `_require_approval` before file reads and bounded reads to `MAX_READ_BYTES` in `_edit_file`, extracted shared `ToolExecutor._run_subprocess` with timeout and cancellation process-group kill+reap for `_grep` and `_run_shell`, validated positive integer line bounds and rejected `bool` timeouts in `tools.py`, raised `DomainError(PROTOCOL_ERROR)` on SSE `error` chunks in `providers/openai_compat.py`, and added regression tests (`f8bafe0`).

### 5. Leaked `httpx.AsyncClient` pools in host Unix relays (`talktoharnesses`) and short-lived invalidation watermark in `harness_options.py` (`agentbahn`)
- **Location:** `src/talktoharnesses/remote/unix_http_relay.py:L191-L233`, `src/talktoharnesses/remote/provider_relay.py:L55-L76`, `src/talktoharnesses/remote/mcp_relay.py:L122-L144`, `agentbahn/agentbahn/chat/harness_options.py:L355-L403`
- **Summary:** `UnixRelayRegistry` runs uvicorn with `lifespan="off"` and never closes the lazily created `httpx.AsyncClient` on `ProviderRelayApp` or `McpRelayApp` on `stop()`, while duplicating `_http()` boilerplate; and `invalidate_harness_options` sets a 10-minute watermark TTL for 24-hour stored probes without checking the watermark in `_publish_options`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `BaseHttpRelayApp` (`_http` + `aclose`) and shutdown `await app.aclose()` inside `UnixRelayRegistry` in `src/talktoharnesses/remote/unix_http_relay.py`, migrated `ProviderRelayApp` and `McpRelayApp` to inherit it, and added a lifecycle test in `tests/test_provider_relay.py` (`f8bafe0`); updated `agentbahn/chat/harness_options.py` in `agentbahn` commit `6db4aa9b`.
