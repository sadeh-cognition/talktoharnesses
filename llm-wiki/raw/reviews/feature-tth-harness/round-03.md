# Strict Review — Round 03

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `89d2a6ee`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. Historical `WorkflowRun` snapshots and `LocalReview` captures containing `dspy_lm` break on upgrade (`agentbahn`)
- **Location:** `agentbahn/agentbahn/workflows/snapshots.py:L68`, `agentbahn/frontend/src/api.ts:L360-L364`, `agentbahn/agentbahn/local_review/analysis.py:L196-L210`, `agentbahn/agentbahn/local_review/grouping.py:L244-L257`
- **Summary:** Tightening `AgentKind` to `Literal["harness_lm"]` without normalizing legacy `"dspy_lm"` entries causes `WorkflowDefinitionSnapshot.parse` to raise `ValidationError` and `parseWorkflowSnapshotStep` to drop run definitions on historical `WorkflowRun` rows, while duplicated `build_captured_*` helpers construct invalid `AgentConfiguration(kind="dspy_lm", harness_kind=None)` instances on historical `LocalReview` rows.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `1d14ce5e`.

### 2. `SelectsAgent` still encodes the magic `allowed_kinds=None` vs. `(HARNESS_LM_KIND,)` distinction from Round 02 (`agentbahn`)
- **Location:** `agentbahn/agentbahn/workflows/policies.py:L119-L170`, `agentbahn/agentbahn/workflows/built_in_steps/**`
- **Summary:** `SelectsAgent()` and `SelectsAgent(allowed_kinds=(HARNESS_LM_KIND,))` normalize to identical `allowed_kinds` while flipping `requires_codebase_tools`, lines 140-154 retain dead checks, and 26 built-in steps still pass `allowed_kinds=(HARNESS_LM_KIND,)` instead of `requires_codebase_tools=True`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `1d14ce5e`.

### 3. MCP tool calls in `tth-harness` bypass approvals completely, skip `notifications/initialized`, and initialize servers sequentially
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L294-L307`, `tth-harness/src/tth_harness/agent/mcp_bridge.py:L46-L91`
- **Summary:** `_execute_tool_call` runs MCP tools without requesting approval (bypassing user consent and `McpServerMatcher` / `DENY` rules), `McpBridge.initialize` omits `notifications/initialized` before `tools/list`, and independent MCP servers initialize sequentially.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `ToolExecutor.require_mcp_approval` and gated MCP tool execution in `agent/loop.py` behind approval requests (`action=None`, `tool_name="mcp__<server>__<tool>"`), sent `notifications/initialized` after `initialize` and parallelized server startup with `asyncio.gather` in `agent/mcp_bridge.py`, and added regression tests in `tth-harness/tests/test_harness_adapter.py` (`2a5998e`).

### 4. `OpenAICompatProvider` overcounts cumulative streaming usage and replays malformed JSON tool arguments
- **Location:** `tth-harness/src/tth_harness/providers/openai_compat.py:L83-L96,L278-L280`, `tth-harness/src/tth_harness/agent/loop.py:L149-L162`, `tth-harness/src/tth_harness/providers/base.py:L27-L80`
- **Summary:** Yielding `UsageDelta` on every SSE chunk containing `"usage"` causes `loop.py` to sum cumulative per-chunk usage (e.g. Gemini) repeatedly, and replaying `tc.raw_arguments` on malformed tool calls sends invalid JSON back to strict providers on the recovery turn.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Tracked `latest_usage` in `OpenAICompatProvider.stream_completion` and emitted a single `UsageDelta` at end-of-stream, removed `raw_arguments` from `ToolCall`/`ChatMessage` across `providers/base.py`, `providers/anthropic.py`, and `providers/openai_compat.py` so replayed tool calls always serialize valid JSON via `json.dumps(tc.arguments)`, and added regression tests in `tth-harness/tests/test_harness_adapter.py` (`2a5998e`).

### 5. Unredacted tool/command events, remaining `tools.py` edge cases, and duplicated atomic-write/lock helpers in `provider_configs.py`
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L289-L296`, `tth-harness/src/tth_harness/harness/adapter.py:L255-L265`, `tth-harness/src/tth_harness/agent/tools.py:L405-L448,L551-L653`, `tth-harness/src/tth_harness/agent/session_store.py:L55-L59`, `src/talktoharnesses/remote/provider_configs.py:L112-L125,L213-L281`
- **Summary:** `ToolRequestedPayload.arguments`, `CommandRequestedPayload.argv`, and approval summaries are unredacted and `ToolExecutor` snapshots redaction patterns once at start; `_edit_file` allows empty `old_text`, `_run_shell` accepts `inf`/unbounded timeouts, `_grep`'s fallback walks ignored dirs and reads unbounded files, `session_store.py` writes transcripts without `0o600`, and `provider_configs.py` duplicates `atomic_write_text` and lock scaffolding.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Redacted `ToolRequestedPayload.arguments`, `CommandRequestedPayload.argv`, and approval summaries/args/command actions using live per-turn `redaction_patterns`; rejected empty `old_text`, clamped `_run_shell` timeouts with `math.isfinite` and `MAX_SHELL_TIMEOUT = 600.0`, replaced `_grep`'s fallback with pruned `os.walk` + bounded `MAX_READ_BYTES` reads, wrote session files atomically via `tempfile.mkstemp` (`0o600`), reused `atomic_write_text` and extracted `_locked_store` in `src/talktoharnesses/remote/provider_configs.py`, and added regression tests (`2a5998e`).
