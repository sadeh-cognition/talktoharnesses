# Strict Review — Round 11

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `523b18a8`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `OpenAICompatProvider` attaches `OPENAI_EFFORTS` to every OpenAI model, breaking non-reasoning models (`gpt-4.1-mini`, `gpt-4o`, etc.) out of the box
- **Location:** `tth-harness/src/tth_harness/providers/openai_compat.py:L38-L46,L130-L157,L244-L245`, `agentbahn/frontend/src/harnessCapabilities.ts:L14-L16`, `agentbahn/frontend/src/components/AgentConfigurationFormFields.tsx:L107-L176`, `agentbahn/frontend/src/components/ChatNew.tsx:L91-L96`
- **Summary:** `OpenAICompatProvider` unconditionally advertises `OPENAI_EFFORTS` (including `"medium"`) on every discovered OpenAI model, causing Agentbahn's `initialModelEffort` to auto-select `effort="medium"` on non-reasoning models such as `gpt-4.1-mini` and `gpt-4o`, which OpenAI rejects with HTTP 400.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `_supports_reasoning_effort` in `tth-harness/src/tth_harness/providers/openai_compat.py` to gate both advertised `efforts` and `reasoning_effort` forwarding to OpenAI reasoning-capable model families (`o1` excluding `o1-mini`/`o1-preview`, `o3`, `o4`, `gpt-5`), updated `test_model_mode_sends_no_tools` to use `openai/o4-mini`, and added regression tests in `tth-harness/tests/test_providers.py` (`9669da7`).

### 2. `base_url` validation and `provider_configs.py` accept embedded URL credentials (`user:pass@host`), leaking them in unprivileged status payloads and emitting invalid `Host` headers
- **Location:** `tth-types/src/tth_types/providers.py:L190-L204`, `src/talktoharnesses/remote/provider_configs.py:L140-L185`, `src/talktoharnesses/remote/unix_http_relay.py:L103-L110`
- **Summary:** `HarnessProviderConfigUpdate.validate_base_url` and `provider_configs._resolve_state` accept embedded userinfo in `base_url` (and unvalidated env `TTH_LLAMA_CPP_BASE_URL`), leaking credentials in unprivileged provider-status responses, while `unix_http_relay.forward_http_request` puts raw `urlsplit(base_url).netloc` (including userinfo) into the `Host` header.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted `normalize_provider_base_url` in `tth-types/src/tth_types/providers.py` rejecting embedded username/password credentials, validated stored and env base URLs through `_safe_base_url` in `src/talktoharnesses/remote/provider_configs.py`, derived `Host` via `_host_header` (hostname + optional port without userinfo, bracketing IPv6) in `src/talktoharnesses/remote/unix_http_relay.py`, and added regression tests in `tests/test_provider_relay.py` (`9669da7`).

### 3. `McpBridge` sends unsanitized, unbounded `mcp__<server>__<tool>` names directly to model providers, breaking entire sessions on real MCP tool names
- **Location:** `tth-harness/src/tth_harness/agent/mcp_bridge.py:L90-L112`, `tth-harness/src/tth_harness/agent/loop.py:L368-L374`
- **Summary:** `McpBridge._initialize_server` constructs `mcp__<server>__<tool>` without sanitizing disallowed characters or capping length to 64 characters, causing OpenAI and Anthropic to reject every turn in the session with HTTP 400 whenever an attached MCP server exposes tool names with `.`/`:`/`/` or long combined names.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `_sanitize_tool_name` (bounding to `^[A-Za-z0-9_-]{1,64}$` with deterministic hash disambiguation) and `BoundMcpTool.canonical_name` / `McpBridge.approval_tool_name` in `tth-harness/src/tth_harness/agent/mcp_bridge.py`, passed the canonical `mcp__<server>__<tool>` name to `require_mcp_approval` in `tth-harness/src/tth_harness/agent/loop.py`, and added regression tests in `tth-harness/tests/test_mcp_bridge.py` (`9669da7`).

### 4. `load_session` crashes `resume()` with unhandled `KeyError`/`TypeError`/`ValueError` on malformed transcripts or invalid `native_session_id`
- **Location:** `tth-harness/src/tth_harness/agent/session_store.py:L35-L38,L67-L89`, `tth-harness/src/tth_harness/providers/base.py:L115-L133`
- **Summary:** `load_session` only guards `json.loads` against `(OSError, ValueError)`, allowing corrupted persisted message records in `ChatMessage.from_dict` to raise unhandled `KeyError`/`TypeError`, while `_session_file` raises raw `ValueError` instead of `DomainError(INVALID_STATE)` on punctuation-only session IDs.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Tightened `ChatMessage.from_dict` validation in `tth-harness/src/tth_harness/providers/base.py`, returned `None` on malformed persisted records and raised `DomainError(ErrorCode.INVALID_STATE)` on invalid `native_session_id` in `tth-harness/src/tth_harness/agent/session_store.py`, and added regression tests in `tth-harness/tests/test_session_store.py` (`9669da7`).

### 5. Concurrent Run Narrator / Local Review writes can race `_require_tool_downgrade_safe` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/run_narrator/services.py:L124-L146`, `agentbahn/agentbahn/local_review/services.py:L232-L254,L290-L316`
- **Summary:** `save_narrator_settings`, `save_global_settings`, and `update_repository_overrides` validate `supports_codebase_tools` without locking the target `AgentConfiguration` row (and `save_narrator_settings` is not `@transaction.atomic`), allowing concurrent assignment and tool-downgrade mutations to race under `READ COMMITTED`.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `ff79395d`.
