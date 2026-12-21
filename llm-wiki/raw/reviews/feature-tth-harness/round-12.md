# Strict Review — Round 12

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `180748eb`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. `OpenAICompatProvider` still advertises invalid `reasoning_effort` values (`"max"`, and `gpt-5` efforts on `o1`/`o3`/`o4`) and breaks non-reasoning `gpt-5*-chat*` / `gpt-5-search-*` models
- **Location:** `tth-harness/src/tth_harness/providers/openai_compat.py:L38-L46,L73-L95,L164-L171,L269-L275`
- **Summary:** `OPENAI_EFFORTS` includes `"max"` (rejected by OpenAI Chat Completions with HTTP 400) and advertises `none`/`minimal`/`xhigh` on `o1`/`o3`/`o4` models that only accept `low`/`medium`/`high`, while `_supports_reasoning_effort` still matches non-reasoning `gpt-5*-chat*` and `gpt-5-search-*` models so Agentbahn auto-selects `effort="medium"` and triggers HTTP 400 out of the box.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced monolithic `OPENAI_EFFORTS` and `_supports_reasoning_effort` with `_openai_efforts` in `tth-harness/src/tth_harness/providers/openai_compat.py` returning per-family effort tuples (`low`/`medium`/`high` for `o1`/`o3`/`o4`; `minimal`..`high` for `gpt-5`/`gpt-5-mini`/`gpt-5-nano`; `none`..`xhigh` for `gpt-5.1+`; empty for `o1-mini`/`o1-preview`/`*-chat*`/`*-search*`), gated `stream_completion` `reasoning_effort` forwarding on that same helper, and expanded regression tests in `tth-harness/tests/test_providers.py` (`3e17d99`).

### 2. `unix_http_relay.forward_http_request` does not strip sandbox-supplied headers colliding with `injected_headers`, enabling header spoofing/duplication across host relays
- **Location:** `src/talktoharnesses/remote/unix_http_relay.py:L122-L135`
- **Summary:** `forward_http_request` only filters `scope["headers"]` against the fixed `DROPPED_REQUEST_HEADERS` set before appending `injected_headers`, letting a sandboxed process prepend spoofed values for custom host-injected headers (e.g., `McpRelayApp` custom auth/tenant headers).
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Materialized `injected_headers` and excluded their lowercased names from both forwarded `scope["headers"]` and `default_headers` in `src/talktoharnesses/remote/unix_http_relay.py`, and added a regression test in `tests/test_provider_relay.py` (`3e17d99`).

### 3. `save_provider_config` preserves invalid/credential-bearing legacy `base_url` entries from disk on partial updates
- **Location:** `src/talktoharnesses/remote/provider_configs.py:L222-L246`
- **Summary:** When `"base_url"` is omitted from `update.model_fields_set`, `save_provider_config` carries forward raw `existing.base_url` without running `_safe_base_url`, allowing malformed or credential-bearing legacy `providers.json` entries to be re-persisted and return HTTP 200 with `configured=False`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Normalized carried-forward `existing.base_url` through `_safe_base_url` in `save_provider_config` (`src/talktoharnesses/remote/provider_configs.py`) so invalid legacy URLs fail with `INVALID_STATE`, and added a regression test in `tests/test_provider_relay.py` (`3e17d99`).
