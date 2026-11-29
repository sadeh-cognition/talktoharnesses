# Strict Review — Round 01

- **Date:** 2026-11-29
- **Branch:** `fix/harness-rate-limit-errors`
- **Base:** `master` (`51ad3f8`)
- **Reviewed HEAD:** `4d63678`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Classify HTTP 429 rate limits and error banners as failed turns across harnesses
- **User Decision:** "fix all"

## Findings and Decisions

### 1. Reframe `tth-antigravity` banner detection onto the completed message and delete `_last_message_chunk`
- **Location:** `tth-antigravity/src/tth_antigravity/acp/normalizer.py:L97, L272-L283, L309, L661-L685, L714-L732, L834-L854`
- **Summary:** Tracking `_last_message_chunk` across five methods alongside scanning `AssistantMessageCompletedPayload` introduces chunk-boundary false positives/negatives, double-redaction, an unlabeled 3-tuple branch in `on_prompt_terminal`, and passes non-HTTP `(code N)` integers straight into `provider_failure_code` where `status < 500` suppresses rate-limit/overload classification.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Removed `_last_message_chunk` and `_provider_request_failure`; replaced with pure `_agy_request_failure(turn_id, text)` inspecting the already-redacted completed assistant message (standalone or trailing line), validating `400 <= code < 600` before forwarding `http_status`, and returning `TurnFailedPayload | None`. Consolidated and expanded `tth-antigravity/tests/acp/test_normalizer.py` to cover chunk boundaries before `⚠`, multi-chunk trailing banners, quoted banners followed by prose, and non-HTTP `(code 8): RESOURCE_EXHAUSTED`.

### 2. Stop passing the full assistant `message` dict as `detail` in `tth-prime-agent`, and guard residual `message_end` errors
- **Location:** `tth-prime-agent/src/tth_prime_agent/harness/normalizer.py:L43-L57, L179-L183, L252-L265, L401-L415`
- **Summary:** `_record_message_error` passes the entire assistant `message` envelope (including model `content`, `model`, and `usage`) as `detail` into `provider_failure_code`, allowing LLM prose to misclassify failures; `_extract_error_detail` drops nested dict `error` payloads; and `_record_message_error` does not guard against `_awaiting_prompt_ack` residual frames.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Scoped `_record_message_error` to `_MESSAGE_ERROR_KEYS` only, added recursive dict `"error"` extraction in `_extract_error_detail`, unified `TurnFailedPayload` creation in `_failed_turn`, ignored residual `message_end` errors during `_awaiting_prompt_ack` (and cleared `_pending_terminal` in `prompt_accepted` and on non-error assistant `message_end`). Added tests in `tth-prime-agent/tests/harness/test_normalizer.py`.

### 3. Fix non-error HTTP status suppression, duplicated tree traversal, and dead/incomplete regex in `turn_failures.py`
- **Location:** `tth-types/src/tth_types/turn_failures.py:L71-L95, L121-L174`
- **Summary:** `provider_failure_code` treats any integer `< 500` (including `200`, `0`, or gRPC codes) as a 4xx client fault that suppresses rate-limit/overload classification; `_detail_http_status` duplicates `_strings` with an off-by-one depth mismatch; and `_RATE_LIMITED` contains a dead `429 ... too many requests` branch while missing quoted JSON `"status": 429`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Added `_http_error_status` restricting structured HTTP status handling to `400 <= value < 600` (falling back to `_detail_http_status` and wording on non-error/non-HTTP values), aligned `_detail_http_status` depth checking with `_strings`, removed the redundant `429 ... too many requests` regex branch, and extended the 429 pattern to match quoted JSON status fields (`"status": 429`, `"statusCode": "429"`). Added unit tests in `tth-types/tests/test_turn_failures.py`.

### 4. Fix `tth-opencode` wiping `_pending_message_error` on non-terminal statuses, remove `_session_status` ↔ `_error_events` re-entry, and deduplicate `message.updated` handling
- **Location:** `tth-opencode/src/tth_opencode/harness/normalizer.py:L183-L187, L225-L284, L559-L624`
- **Summary:** `_session_status` clears `_pending_message_error` on non-terminal statuses such as `"busy"` and ping-pongs recursively with `_error_events` via synthetic status dicts; `_record_message_error` and `_record_message_model` duplicate `message.updated` unpacking and guards.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Extracted `_finish_turn_state`, `_complete_turn`, `_interrupt_turn`, and `_fail_turn` so `_error_events` emits terminals directly without re-entering `_session_status` and non-terminal statuses like `"busy"` leave `_pending_message_error` intact; merged `_record_message_model` and `_record_message_error` into `_record_assistant_message`. Added `"busy"`-before-`"idle"` regression assertion in `tth-opencode/tests/harness/test_normalizer.py`.

### 5. Close `tth-claude` `_last_assistant_error` lifecycle gaps across `continue_after` and `TurnLifecycle._on_result` (and test `parse_native_frame`)
- **Location:** `tth-claude/src/tth_claude/harness/normalizer.py:L190-L203, L325-L345, L575-L602`, `tth-claude/src/tth_claude/harness/lifecycle.py:L234-L249`, `tth-claude/src/tth_claude/harness/native_frames.py:L92-L100`
- **Summary:** `_last_assistant_error` is not cleared in `continue_after`, `finish_turn`, or `fail_active_turn`; `TurnLifecycle._on_result` only checks `result.is_error`, holding synthetic assistant-error turns when commands are open; and `parse_native_frame`'s new `error` projection lacks unit test coverage.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Cleared `_last_assistant_error` in `continue_after`, `fail_active_turn`, and `finish_turn`; added `ClaudeNormalizer.is_error_result` and used it in both `finish_turn` and `TurnLifecycle._on_result`; added unit tests in `tth-claude/tests/harness/test_native_frames.py` (`test_assistant_frame_projects_string_error_tag`) and `tth-claude/tests/harness/test_normalizer.py` (`test_continue_after_clears_previous_assistant_error_tag`, `test_lifecycle_ends_turn_immediately_on_synthetic_assistant_error`).
