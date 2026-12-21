# Strict Review — Round 09

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `5a7e263c`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `SandboxConfig.managed_logins_for` admits `HarnessKind.HARNESS`, letting sign-in requests launch broken login containers and crash on `AUTH_FILE_DEFAULTS[kind]`
- **Location:** `src/talktoharnesses/remote/sandbox.py:L319-L332`, `src/talktoharnesses/remote/login_containers.py:L61-L63,L244-L252`
- **Summary:** Removing `HarnessKind.HARNESS` from `AUTH_FILE_DEFAULTS` in Round 01 missed `SandboxConfig.managed_logins_for`, which returns `ManagedLogins(...)` whenever `login_dir` is set, allowing `POST /v1/credentials/harness/logins` to bypass `LoginFlows._require_managed`, spawn a broken container running `tth_harness.login`, and crash with `KeyError` in `login_containers._login_path`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Returned `None` from `SandboxConfig.managed_logins_for` when `kind not in sandbox_auth.AUTH_FILE_DEFAULTS`, guarded `DockerLoginContainers.open` and `logout` against missing `AUTH_FILE_DEFAULTS` entries, and added regression tests in `tests/test_provider_relay.py` (`8cff13d`).

### 2. `AnthropicProvider` bypasses canonical `tth_types.usage.input_with_cache_reads`, overcounts `cache_creation_input_tokens`, fabricates `0` on omitted input tokens, and drops `cached_input_tokens` on multi-step turns
- **Location:** `tth-harness/src/tth_harness/providers/anthropic.py:L213-L221`, `tth-harness/src/tth_harness/providers/base.py`, `tth-harness/src/tth_harness/providers/openai_compat.py`
- **Summary:** `AnthropicProvider` hand-rolls usage accounting instead of using `tth_types.usage.input_with_cache_reads`: it adds `cache_creation_input_tokens` into `input_tokens`, fabricates `0` when `input_tokens` is omitted, and converts `cache_read_input_tokens == 0` to `None` (causing `TurnUsage.fields()` to drop `cached_input_tokens` for any multi-step turn where step 1 has 0 cache reads and step 2 has > 0).
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Switched `AnthropicProvider` to `tth_types.usage.input_with_cache_reads` with preserved integer `cache_read_input_tokens`, deduplicated `int_or_none` and `parse_tool_arguments` into `tth_harness/providers/base.py`, and added regression tests in `tth-harness/tests/test_providers.py` (`8cff13d`).

### 3. Mid-turn `on_save()` persists trailing `role="tool"` transcripts that `resume()` never repairs, bricking crashed/resumed sessions on strict-alternation providers
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L129-L143,L264-L267`, `tth-harness/src/tth_harness/harness/adapter.py:L170-L185`
- **Summary:** `run_turn` calls `on_save()` mid-turn when `messages[-1].role == "tool"`, and `TthHarnessAdapter.resume()` reloads `stored.messages` verbatim without repairing dangling `tool_calls` or trailing `tool` messages, permanently bricking resumed turns on strict-alternation providers; live mid-turn steers after tool execution also append bare `tool -> user`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted pure `repair_transcript` in `tth-harness/src/tth_harness/agent/loop.py`, invoked it in `TthHarnessAdapter.resume()` as well as on every turn exit, closed tool blocks with an assistant acknowledgement before appending a mid-turn steer after `role="tool"`, and added regression tests in `tth-harness/tests/test_loop.py` (`8cff13d`).

### 4. Removing `dspy_lm` broke `service_tier` propagation into `WorkflowLlmCallRecorder`, silently mispricing OpenAI `flex` and Codex `priority` workflow calls (`agentbahn`)
- **Location:** `agentbahn/agentbahn/workflows/recording.py:L514-L530`, `agentbahn/agentbahn/agent_configurations/harness_lm.py:L173-L195`, `agentbahn/agentbahn/harness_conversations.py:L43-L75`, `agentbahn/agentbahn/workflows/codebase_agent_runner.py:L82-L86`
- **Summary:** `WorkflowLlmCallRecorder.on_lm_start` still reads `kwargs.get("service_tier")` (which only `dspy_lm` populated), `AcquiredConversation` omits `service_tier`, and `codebase_agent_runner.py` omits `service_tier` on `recorder.start_call`, causing all migrated OpenAI `flex` and Codex `priority` workflow calls to be priced at the standard tier.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `c04bc07c`.
