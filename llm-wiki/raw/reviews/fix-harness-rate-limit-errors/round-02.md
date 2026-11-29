# Strict Review — Round 02

- **Date:** 2026-11-29
- **Branch:** `fix/harness-rate-limit-errors`
- **Base:** `master` (`51ad3f8`)
- **Reviewed HEAD:** `4d63678` (plus uncommitted Round 01 working-tree fixes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Classify HTTP 429 rate limits and error banners as failed turns across harnesses
- **User Decision:** "fix all"

## Findings and Decisions

### 1. `tth-prime-agent` silently turns `message_update(error)` failures into completed turns when `message_end` omits `stopReason`
- **Location:** `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py:L422-L440`
- **Summary:** `_record_message_error` clears a pending `TurnFailedPayload` whenever `message.get("stopReason") != "error"`, which includes an omitted `stopReason` (`None`) or `"aborted"`, causing `message_update(type="error")` followed by `message_end({"role": "assistant"})` and `agent_end` to complete as `TurnCompletedPayload`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Restricted `_record_message_error` clearing `self._pending_terminal` to explicit non-error, non-aborted string `stopReason` values; updated `test_failed_turn_names_its_reason_and_an_overloaded_provider` to send a trailing `message_end` without `stopReason` and added `test_message_end_with_explicit_stop_clears_earlier_failed_terminal` in `tth-prime-agent/tests/harness/test_normalizer.py`.

### 2. `tth-antigravity` `_agy_request_failure` false-positives when a reply opens with a quoted banner followed by prose (and duplicates status/event checks)
- **Location:** `tth-antigravity/src/tth_antigravity/acp/normalizer.py:L652-L664, L800-L839`
- **Summary:** Branching on `stripped.startswith("⚠")` with `re.DOTALL` fails completed replies that quote the banner on line 1 before prose, misses trailing multi-line banners, duplicates `400 <= code < 600` status validation from `tth_types.turn_failures`, and scans `events` twice for `AssistantMessageCompletedPayload`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Removed `re.DOTALL`, the `startswith("⚠")` branch, and the redundant `400 <= code < 600` clamp in `_agy_request_failure` so standalone and trailing banners both match on `stripped.rsplit("\n", 1)[-1].strip()` and forward `http_status=code` directly; deduplicated the `AssistantMessageCompletedPayload` scan in `on_prompt_terminal`; added the leading-banner-plus-prose regression case in `tth-antigravity/tests/acp/test_normalizer.py`.

### 3. Unify `turn_failures.py` detail traversal, fix 5xx status masking, and share `HTTP_STATUS_KEYS` (with `status_code` / `http_status_code`)
- **Location:** `tth-types/src/tth_types/turn_failures.py:L36-L38, L123-L184`, `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py:L43-L54`
- **Summary:** `_HTTP_STATUS_KEYS` omits `status_code` and `http_status_code` and is copy-pasted in `tth-prime-agent`; `_detail_http_status` and `_strings` duplicate the same recursive `Mapping`/`Sequence` walk; and non-decisive 5xx statuses (`500`/`502`/`503`) short-circuit structured status lookup and mask nested `429`/`529` statuses.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Exported `HTTP_STATUS_KEYS` (including `status_code` and `http_status_code`) from `tth_types.turn_failures` and derived `_MESSAGE_ERROR_KEYS` in `tth-prime-agent` from it; collapsed `_detail_http_status` and `_strings` into a single-pass `_walk_detail`; replaced `_http_error_status` with `_decisive_http_status` (`4xx` or `529`) so non-decisive 5xx wrappers never mask nested `429`/`529` statuses. Added unit tests in `tth-types/tests/test_turn_failures.py` and `tth-prime-agent/tests/harness/test_normalizer.py`.

### 4. `tth-opencode` drops `_pending_message_error` when `session.status` reports `"error"` or `"failed"`
- **Location:** `tth-opencode/src/tth_opencode/harness/normalizer.py:L552-L565`
- **Summary:** The `status in {"error", "failed"}` branch in `_session_status` ignores `self._pending_message_error` and emits generic `"opencode session status failed"` / `provider_error`, discarding the assistant message's error details and `provider_rate_limited` classification.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Delegated `status in {"error", "failed"}` in `_session_status` to `self._error_events(self._pending_message_error)` when present and parametrized `test_assistant_message_error_fails_turn_on_terminal_status_without_session_error` in `tth-opencode/tests/harness/test_normalizer.py` over both `"idle"` and `"error"`.
