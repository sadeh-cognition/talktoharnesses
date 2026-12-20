# Strict Review — Round 04

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `866319f1`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `tth-harness` emits 9 proxy-owned / unsupported event payloads that immediately crash every real session with `UNSUPPORTED_NATIVE_EVENT`
- **Location:** `tth-harness/src/tth_harness/harness/adapter.py:L265-L283,L398-L400`, `tth-harness/src/tth_harness/agent/loop.py:L81`, `tth-harness/src/tth_harness/agent/tools.py:L437-L458,L517-L542,L711-L754`
- **Summary:** `TthHarnessAdapter`, `run_turn`, and `ToolExecutor` emit `SessionStartedPayload`, `SessionResumedPayload`, `SessionClosedPayload`, `TurnStartedPayload`, `FileChangeProposedPayload`, `FileChangeAppliedPayload`, `CommandRequestedPayload`, `CommandOutputPayload`, and `CommandExitedPayload`, all of which `dispatch_harness_event` rejects with `UNSUPPORTED_NATIVE_EVENT` (`protocol_error`), crashing every real session.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed all 9 unsupported/proxy-owned event emissions from `adapter.py`, `loop.py`, and `tools.py`, deleted the now-unused `_emit` callback from `ToolExecutor` and `command_id` parameter from `run_turn`, and added dispatchability assertions across `tth-harness/tests/test_harness_adapter.py` (`9fe9a0a`).

### 2. `OpenAICompatProvider` corrupts parallel tool calls when `index` is omitted, `AnthropicProvider` emits unnamed tool calls, and `steer_queue` leaks across turns
- **Location:** `tth-harness/src/tth_harness/providers/openai_compat.py:L307-L324`, `tth-harness/src/tth_harness/providers/anthropic.py:L288-L310`, `tth-harness/src/tth_harness/agent/loop.py:L212-L263`, `tth-harness/src/tth_harness/harness/adapter.py:L79`
- **Summary:** `OpenAICompatProvider` collapses parallel tool calls into index `0` when `index` is omitted or repeated; `AnthropicProvider` does not skip tool-use blocks with empty names; and `_ActiveSession.steer_queue` is never drained at turn end, allowing stale steers to bleed into future turns.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Allocated distinct slots (with `index_alias` tracking) in `OpenAICompatProvider` when `index` is omitted or repeated with a new tool-call ID, skipped unnamed tool-use blocks in `AnthropicProvider`, allocated a fresh per-turn `steer_queue` in `adapter.submit()` and drained `steer_queue` in `run_turn`'s `finally:` block, and added regression tests (`9fe9a0a`).

### 3. `tth-harness` hand-rolls turn usage accumulation instead of reusing `tth_types.usage.TurnUsage` and violates `UsageUpdatedPayload`'s non-derivation contract
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L95-L98,L156-L169,L381-L386`, `tth-harness/src/tth_harness/providers/anthropic.py:L274-L287`, `tth-harness/src/tth_harness/providers/base.py:L97`
- **Summary:** `loop.py` duplicates `tth_types.usage.TurnUsage` with 4 mutable variables and `_add_opt`, `AnthropicProvider` derives `total_tokens` in violation of `UsageUpdatedPayload`'s contract, and `UsageDelta.model` is dead.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Switched `agent/loop.py` to `tth_types.usage.TurnUsage` (deleting `_add_opt` and 4 accumulators), left `total_tokens=None` in `providers/anthropic.py`, removed unused `UsageDelta.model` from `providers/base.py`, and added regression tests (`9fe9a0a`).

### 4. `ToolExecutor` skips live redaction on file/search/question tools and carries dead `_redaction_patterns` state
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L170-L185,L286-L315,L762-L790`
- **Summary:** `ToolExecutor.__init__` keeps an unused `self._redaction_patterns` field and `ToolExecutor.execute()` only passes per-turn redaction patterns to `_run_shell`, leaving file/search approval summaries and `ask_user` prompts/options unredacted.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed `self._redaction_patterns` from `ToolExecutor`, threaded per-turn `redaction_patterns` uniformly through all file/search/shell/MCP approval requests (including `FileApprovalAction.path` and `path`) and `_ask_user` prompts/options, and added regression tests (`9fe9a0a`).

### 5. Brand-new `test_harness_adapter.py` crosses the 1,000-line boundary
- **Location:** `tth-harness/tests/test_harness_adapter.py:L1-L1189`
- **Summary:** `test_harness_adapter.py` was introduced at 1,189 lines mixing provider, tool, MCP, session-store, redaction, and adapter turn-loop tests in a single file instead of splitting along package boundaries.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Split `tth-harness/tests/test_harness_adapter.py` into `test_providers.py` (357 lines), `test_tools.py` (252 lines), `test_mcp_bridge.py` (180 lines), and `test_harness_adapter.py` (715 lines) (`9fe9a0a`).

### 6. `update_agent_configuration` skips the canonical `Project` row lock during its tool-downgrade guard and takes a redundant `candidate` parameter (`agentbahn`)
- **Location:** `agentbahn/agentbahn/agent_configurations/services.py:L218-L279`
- **Summary:** `update_agent_configuration` locks only `AgentConfiguration` without locking `Project` first, allowing concurrent tag/step writers to race `_require_tool_downgrade_safe`, and passes a redundant `candidate` parameter equal to `ac`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `5b06534c`.
