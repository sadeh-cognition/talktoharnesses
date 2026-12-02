# Strict Review — Round 01

- **Date:** 2026-12-02
- **Branch:** `master`
- **Base:** `b436338` (`HEAD`)
- **Reviewed HEAD:** `b436338` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Gateway denial preservation, OAuth refresh error forwarding, auth/credential turn-failure classification, and ACP remote error formatting
- **User Decision:** `fix all`

## Findings and Decisions

### 1. Delete dead/duplicated branching and regex duplication in `provider_failure_code` (and close the OAuth code gap with `gateway/server.py`)
- **Location:** `tth-types/src/tth_types/turn_failures.py:L36, L100-L155, L251-L276`, `src/talktoharnesses/gateway/server.py:L66-L76`
- **Summary:** `if status == _HTTP_FORBIDDEN:` duplicates `if status is not None:` making `_HTTP_FORBIDDEN` dead code, `_AUTH_FAILED` is checked three times in a row, `_RATE_LIMITED` and `_AUTH_FAILED` copy-paste the same HTTP-status-in-text regex template, and `_AUTH_FAILED` omits `invalid_client` and `unauthorized_client` which the gateway allowlists on failed OAuth refreshes.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Removed dead `_HTTP_FORBIDDEN` constant and branch, collapsed the three `_AUTH_FAILED` checks into one straight-line check in `provider_failure_code` with a `_matches` helper, extracted `_http_status_pattern` to deduplicate the `429`/`401` status-in-text regex, and added `invalid_client` and `unauthorized_client` to `_AUTH_FAILED` with unit tests in `tth-types/tests/test_turn_failures.py`.

### 2. Fix 5xx status dropping, hash-order nondeterminism, depth mismatch, and metadata leakage in `_extract_detail_text` / `format_remote_error_message`
- **Location:** `tth-types/src/tth_types/turn_failures.py:L157-L224, L279-L315`
- **Summary:** `_extract_detail_text` misuses `_decisive_http_status` (dropping 500/502/503/504), iterates `frozenset` `HTTP_STATUS_KEYS` non-deterministically, checks `depth <= 0` before `isinstance(detail, str)` (off-by-one vs `_walk_detail`), omits `"code"` from `_DETAIL_TEXT_KEYS`, and falls back to arbitrary scalar metadata strings (such as `request_id`) that can impersonate error messages or shadow nested error objects; `format_remote_error_message` also stutters when `base` is a substring of `extracted`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Split `_http_error_status` (`400 <= value < 600`) for display and built `_decisive_http_status` on top of it; aligned `_extract_detail_text` depth checking with `_walk_detail`; switched status lookup to deterministic `mapping.items()` iteration; added `"code"` to `_DETAIL_TEXT_KEYS`, restricted fallback recursion to nested `Mapping`/`Sequence` containers (checking `"type"` only after nested containers), and deduplicated `base` contained in `extracted` in `format_remote_error_message`. Added regression cases in `tth-types/tests/test_turn_failures.py`.

### 3. Tighten `_upstream_oauth_error` boundary in `gateway/server.py` and trim duplication / close coverage gaps in `test_gateway_http.py`
- **Location:** `src/talktoharnesses/gateway/server.py:L63-L90, L458-L466`, `tests/unit/gateway/test_gateway_http.py:L1093-L1177`
- **Summary:** `_upstream_oauth_error` takes `http.HTTPFlow` and re-checks `flow.response is None` after `_response` already narrowed it, and gates on `route.exchange is not None` instead of `TokenExchange.REFRESH`; `test_gateway_http.py` (already >1k lines) duplicates gateway and exchange setup while leaving `_request()`'s `credential_proxy_unsupported` denial and malformed upstream OAuth error responses untested.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Narrowed `_upstream_oauth_error` to take `response: http.Response` and gated OAuth code forwarding on `route.exchange is TokenExchange.REFRESH`; extended `gateway()` in `tests/unit/gateway/test_gateway_http.py` with optional `kind`/`auth_data` params, parametrized the OAuth error test (including malformed HTML upstream bodies and lock-release assertion), split out the non-refresh masking check, and covered `_request()`'s `credential_proxy_unsupported` denial surviving `response()`.
