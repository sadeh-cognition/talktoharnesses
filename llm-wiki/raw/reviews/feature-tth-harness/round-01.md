# Strict Review — Round 01

- **Date:** 2026-12-20
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `f26f6159` (working tree)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`, `agentbahn-py`, `agentbahn-ts`)
- **User Decision:** `fix all then commit`

## Findings and Decisions

### 1. `tth-harness` collides with `ManagedLogins`/`AuthFileSpec`, breaking sandboxed launches and exposing a destructive "Sign out" action
- **Location:** `src/talktoharnesses/remote/sandbox_specs.py:L193-L204`, `src/talktoharnesses/remote/provider_configs.py:L178-L181`, `src/talktoharnesses/remote/isolated_sandbox.py:L486-L500`, `src/talktoharnesses/remote/credential_status.py:L138-L179`, `agentbahn/frontend/src/components/settings/AgentAccountsSettings.tsx:L147-L166`
- **Summary:** `HARNESS_SANDBOX_SPECS[HarnessKind.HARNESS]` defines an `AuthFileSpec` whose `ManagedLogins` path collides with `provider_configs.py`'s `<login_dir>/harness/providers.json`. Saving any managed provider makes `IsolatedSandbox` pass `providers.json` into `CredentialVault` (which crashes with `CREDENTIAL_PROXY_UNSUPPORTED`), while `has_managed_login=True` exposes a "Sign out" button that silently wipes `providers.json`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Made `HarnessSandboxSpec.auth_file` optional (`None` for `HarnessKind.HARNESS`), updated `sandbox_auth.py`, `sandbox.py`, and `managed_logins.py` to skip kinds without an auth file, skipped `CredentialVault.snapshot()` in `isolated_sandbox.py` when `auth_file is None and not keys`, set `has_managed_login=False` / `login_file=""` on `HarnessKind.HARNESS`'s `CredentialStatus`, and added regression tests in `tests/test_provider_relay.py` (`1613605`).

### 2. Missing capability model for tool-capable vs. tool-less agents leaves workflow codebase steps unguarded and scatters `mode == "model"` checks (`agentbahn`)
- **Location:** `agentbahn/agentbahn/agent_configurations/kinds.py:L6-L14`, `agentbahn/agentbahn/agent_configurations/models.py:L55-L94`, `agentbahn/agentbahn/workflows/codebase_agent_runner.py:L58-L60`, `agentbahn/agentbahn/local_review/services.py:L227-L231`, `agentbahn/agentbahn/run_narrator/models.py:L83`, `agentbahn/frontend/src/components/ProjectRunNarratorSettings.tsx:L93`, `agentbahn/frontend/src/components/reviewHelpers.ts:L13-L16`, `agentbahn/frontend/src/components/settings/CodeReviewDefaults.tsx:L88`, `agentbahn/frontend/src/api.ts:L364`, `agentbahn/frontend/src/agentWords.ts:L6-L15`, `agentbahn/frontend/src/components/workflow_run_monitor.test.tsx:L798`
- **Summary:** Collapsing `AgentKind` to a single value left workflow codebase steps unguarded against tool-less `mode="model"` agents while five separate sites bolted on ad-hoc `mode == "model"` checks and leftover `dspy_lm` references remained.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `9708bea0`.

### 3. Copy-pasted Unix-socket HTTP relay, duplicated provider catalog across host/split, and repeated config resolution
- **Location:** `src/talktoharnesses/remote/provider_relay.py:L45-L276`, `src/talktoharnesses/remote/mcp_relay.py:L44-L303`, `src/talktoharnesses/gateway/server.py:L336-L368`, `src/talktoharnesses/remote/provider_configs.py:L72-L151,L193-L256,L354-L391`, `tth-harness/src/tth_harness/providers/registry.py:L24-L73`
- **Summary:** `provider_relay.py` duplicates ~180 lines of `mcp_relay.py`'s ASGI proxy and uvicorn thread lifecycle; `gateway/server.py` duplicates the loopback-relay rewrite; provider metadata and paths are duplicated across host and split; and `provider_configs.py` duplicates managed/env resolution and re-reads `providers.json` 6 times per descriptor call.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Extracted shared `src/talktoharnesses/remote/unix_http_relay.py` (`forward_http_request`, `json_response`, `bind_unix_socket`, `UnixRelayRegistry`) used by both `mcp_relay.py` and `provider_relay.py`; deduplicated `_forward_to_relay` in `gateway/server.py`; consolidated `HARNESS_PROVIDER_DEFINITIONS` in `tth_types/providers.py` for both host and split; and unified `provider_configs.py` on a single `_resolve_state` helper with one disk read in `configured_provider_descriptors` (`1613605`).

### 4. Migration `0003` corrupts migrated `openrouter` and `groq` model IDs that contain `/` (`agentbahn`)
- **Location:** `agentbahn/agentbahn/agent_configurations/migrations/0003_remove_dspy_lm_add_harness_mode.py:L10-L20`
- **Summary:** Checking `"/" not in raw_model` skips prefixing OpenRouter and Groq model IDs that legitimately contain `/`, misrouting them to other providers.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `9708bea0`.

### 5. Env-vs-managed confusion, wrong 422 error message, and ineffective cache invalidation in provider settings (`agentbahn` + `talktoharnesses`)
- **Location:** `agentbahn/frontend/src/components/settings/HarnessProvidersSettings.tsx:L82-L86,L172-L199`, `agentbahn/agentbahn/harness_accounts/services.py:L210-L243,L297-L298`, `agentbahn/agentbahn/chat/harness_options.py:L351-L358,L437-L470`, `src/talktoharnesses/remote/provider_configs.py:L224-L230`
- **Summary:** `HarnessProvidersSettings` treats env-configured keys as managed saved keys; `save_harness_provider` maps TTH 422 errors to `_SIGN_IN_UNAVAILABLE`; and `invalidate_harness_options` re-caches stale stored probes on the next non-refresh read.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `managed_api_key_configured` to `HarnessProviderStatus` (`tth-types/src/tth_types/providers.py`) and populated it in `provider_configs.py` (`1613605`); updated `agentbahn` (`9708bea0`) and regenerated `agentbahn-py` (`ef18e9c`) and `agentbahn-ts` (`fc0689b`).

### 6. Tool security bypasses, resource/process leaks, and re-implemented canonical split helpers in `tth-harness`
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L261-L293,L417-L560,L575-L630`, `tth-harness/src/tth_harness/harness/compatibility.py:L1-L104`
- **Summary:** `_grep` passes `pattern` to `rg` without `-e`/`--` (allowing `--pre=...` flag injection that bypasses shell approvals and the command guard); `glob`/`grep` skip read approvals; `_run_shell` fails open when `TTH_COMMAND_CHECK_URL` is unset and leaves orphan child process trees; `_read_file` reads entire files into RAM before slicing; and `compatibility.py` and `_ask_user` re-implement `shared/compatibility.py` and `shared/questions.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Passed `"-e", pattern, "--", str(target)` to `rg`, added `FileOperation.READ` approvals to `_glob` and `_grep`, bounded `_read_file` reads to `MAX_READ_BYTES + 1`, failed closed in `_run_shell` when `workspace_grant` is set and `TTH_COMMAND_CHECK_URL` is unset, enabled `start_new_session=True` + `os.killpg` teardown, switched `_ask_user` to `shared/questions.py` and `harness/compatibility.py` to `shared/compatibility.py`, and fixed split wiring (`shared/private_env.py`, `service.py` `SessionStore.add`/`SessionCreated`/`shutdown`, `tests/conftest.py`, `tests/native_stream.py`) (`1613605`).

### 7. Anthropic wire-protocol failures, broken `model`-mode steering, and client leak in `tth-harness`
- **Location:** `tth-harness/src/tth_harness/providers/anthropic.py:L32-L76,L155-L235`, `tth-harness/src/tth_harness/agent/loop.py:L103-L235`, `tth-harness/src/tth_harness/harness/adapter.py:L213-L218`
- **Summary:** Anthropic payload formatting can emit consecutive `user` messages (HTTP 400) and ignores SSE `error` events; `model`-mode steering appends an unanswered user message; hitting `MAX_TOOL_ITERATIONS` silently emits `TurnCompletedPayload`; and `_open_session` leaks `httpx.AsyncClient` if MCP initialization raises.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Coalesced consecutive `user` messages and raised `DomainError` on Anthropic SSE `error` events in `providers/anthropic.py`, rejected `steer` in `model` mode and closed `client` on `_open_session` errors in `harness/adapter.py`, emitted `TurnFailedPayload` on exhausting `MAX_TOOL_ITERATIONS` in `agent/loop.py`, and added regression tests in `tth-harness/tests/test_harness_adapter.py` (`1613605`).

### 8. Growing an already-oversized 1,805-line test fake with +100 lines of inline URL-segment branching (`agentbahn`)
- **Location:** `agentbahn/tests/support/talktoharnesses_fixture.py:L632-L637,L831-L887,L1529-L1562`
- **Summary:** Appended ~100 lines of duplicated inline URL-segment routing across `do_GET`/`do_PUT`/`do_DELETE` inside the 1,805-line `build_talktoharnesses_fake` instead of extracting a focused provider-routes handler.
- **Decision:** `fix`
- **Rationale:** Selected for fix (in `agentbahn`)
- **Outcome:** Fixed in `agentbahn` commit `9708bea0`.
