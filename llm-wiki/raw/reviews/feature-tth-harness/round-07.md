# Strict Review — Round 07

- **Date:** 2026-12-21
- **Branch:** `feature/tth-harness`
- **Base:** `f26f6159`
- **Reviewed HEAD:** `0cfb4e66`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** `tth-harness` multi-provider runtime & host provider relay (cross-repo review with `agentbahn`)
- **User Decision:** `fix all and commit`

## Findings and Decisions

### 1. Host provider relay leaks raw upstream `>= 400` error bodies (echoed API keys / host details) into the sandbox
- **Location:** `src/talktoharnesses/remote/provider_relay.py:L113-L127`, `src/talktoharnesses/remote/unix_http_relay.py:L139-L160`, `src/talktoharnesses/gateway/server.py:L356-L365,L536-L546`
- **Summary:** Unlike `PolicyGateway._response` for `_ProviderApiRoute`, `ProviderRelayApp` streams raw upstream `>= 400` error bodies verbatim back into the sandbox where providers copy 500 bytes into `DomainError`, risking echoed API keys (e.g. OpenAI 401) or internal local-server details crossing into the sandbox.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `mask_error_bodies: bool = False` to `forward_http_request` in `src/talktoharnesses/remote/unix_http_relay.py` and enabled it in `ProviderRelayApp` (`src/talktoharnesses/remote/provider_relay.py`) so `status >= 400` returns `{"error": "provider_request_failed", "status": <status>}`, and added regression tests in `tests/test_provider_relay.py` and `tests/unit/gateway/test_gateway_http.py` (`c8cfb93`).

### 2. `repair_transcript` leaves `role="tool"` at the tail after mid-turn interruption/failure, breaking strict-alternation providers on the next turn, and interleaved reasoning overlaps open messages
- **Location:** `tth-harness/src/tth_harness/agent/loop.py:L119-L137,L163-L197`
- **Summary:** After mid-turn interruption, error, or iteration exhaustion with a committed tool step, `repair_transcript` leaves `messages[-1].role == "tool"` so the next turn produces `tool -> user` (rejected by strict-alternation `llama.cpp` Jinja templates and Gemini); meanwhile `ReasoningDelta` does not close an open `streamed_message`, and a steer after an empty iteration appends consecutive `user` messages.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Appended a closing `ChatMessage(role="assistant", content=reason)` in `repair_transcript` when a committed turn ends on `role="tool"`, closed any open `StreamedMessage` on `ReasoningDelta` (preserving all text segments), coalesced steers after empty iterations into the trailing `user` message in `tth-harness/src/tth_harness/agent/loop.py`, and added regression tests in `tth-harness/tests/test_loop.py` (`c8cfb93`).

### 3. `_read_file` bypasses `MAX_OUTPUT_CHARS`, makes lines past 256 KiB unreachable even with `start_line`, silently drops `end_line < start_line`, and `_resolve_path` crashes turns on malformed paths
- **Location:** `tth-harness/src/tth_harness/agent/tools.py:L103-L108,L242-L286`
- **Summary:** `_read_file` reads only the first 256 KiB before slicing and returns it uncapped (ignoring `MAX_OUTPUT_CHARS = 32_000`), making lines past 256 KiB unreachable even with pagination; silently drops `end_line < start_line`; and `_resolve_path` lets `ValueError`/`OSError` (e.g. NUL bytes) escape and fail the turn instead of returning `ToolOutcome.FAILURE`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added bounded streaming `_read_file_slice` (`MAX_OUTPUT_CHARS` cap with `start_line` pagination hint and `MAX_SCAN_BYTES` ceiling), validated `end_line < start_line` before approval, handled invalid/NUL paths cleanly via `_InvalidPathError` in `ToolExecutor.execute()` in `tth-harness/src/tth_harness/agent/tools.py`, and added regression tests in `tth-harness/tests/test_tools.py` (`c8cfb93`).
