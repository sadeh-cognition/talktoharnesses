# Strict Review — Round 10

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `822f7a1c`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. Unvalidated interaction answers and uncaught `DomainError` in `ask_user` kill live turns instead of rejecting bad answers or returning tool failures
- **Location:** `tth-harness/src/tth_harness/harness/adapter.py:L74-L88,L237-L249,L346-L355`, `tth-harness/src/tth_harness/agent/tools.py:L608-L640`
- **Summary:** `ToolExecutor._ask_user` lets `canonical_questions(...)` `DomainError`s (e.g. duplicate or redacted-duplicate options) escape and abort the turn instead of returning `ToolOutcome.FAILURE`, and `TthHarnessAdapter.answer_interaction` resolves bare futures without validating answers against the pending interaction, turning invalid structured-question/approval answers into mid-turn crashes instead of synchronous `INVALID_STATE` rejections that keep the waiter pending.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Stored `_PendingInteraction(payload, future)` in `TthHarnessAdapter`, validated approval and structured-question answers via `_validate_interaction_answer` before resolving the future so invalid answers raise `DomainError(INVALID_STATE)` while keeping the interaction pending, caught `DomainError` in `ToolExecutor._ask_user` to return `ToolOutcome.FAILURE`, and added regression tests in `tth-harness/tests/test_tools.py` and `tth-harness/tests/test_harness_adapter.py` (`b83df1c`).

### 2. Duplicate steer-appending branches in `run_turn` still emit bare `tool -> user` after an empty post-tool iteration
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L255-L269,L292-L301`
- **Summary:** Round 09 closed `tool` blocks before live steers at lines 292-301, but left a duplicated steer-appending branch at lines 255-269 that appends `role="user"` directly after `role="tool"` when a post-tool iteration finishes with empty/reasoning-only output while a steer arrives.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Unified both steer-appending sites in `tth-harness/src/tth_harness/agent/loop.py` behind a single `_append_steer` helper that coalesces trailing `user` messages and inserts a closing assistant acknowledgement after trailing `tool` messages, and added a regression test in `tth-harness/tests/test_loop.py` (`b83df1c`).

### 3. Unencoded `provider` path interpolation in `AsyncTalkToHarnessesClient` allows path/query injection across the HTTP boundary (`talktoharnesses` + `agentbahn`)
- **Location:** `src/talktoharnesses/client.py:L484-L515`, `agentbahn/agentbahn/harness_accounts/services.py:L217-L243`
- **Summary:** `save_harness_provider` and `delete_harness_provider` interpolate an arbitrary `provider: str` directly into `f"credentials/harness/providers/{provider}"` without validating or percent-encoding the segment, allowing `..`, `/`, `?`, or `#` to escape the route under Agentbahn's service credentials.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `_provider_segment` validation and percent-encoding in `src/talktoharnesses/client.py` with regression tests in `tests/test_provider_relay.py` (`b83df1c`), and added `_require_provider_id` validation in `agentbahn` commit `5eaef9ef`.
