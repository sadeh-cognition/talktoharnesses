# Strict Review — Round 01

- **Date:** 2026-12-08
- **Branch:** `fix/antigravity-session-resume`
- **Base:** `master` (`7a015bc`)
- **Reviewed HEAD:** `186f237`
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Antigravity `session/resume` and ACP fault detail logging
- **User Decision:** "Fix all 4 findings, record Round 01, commit, and merge to master"

## Findings and Decisions

### 1. `_describe_fault_details` matches `"kind"` (and `"variant"`) at any depth, leaking user/tool payload values
- **Location:** `tth-antigravity/src/tth_antigravity/acp/connection.py:L36-L62`, `tth-cursor/src/tth_cursor/acp/connection.py:L36-L62`, `tth-grok/src/tth_grok/acp/connection.py:L36-L62`, `tth-antigravity/tests/acp/test_connection.py:L446-L455`, `tth-cursor/tests/acp/test_connection.py:L345-L354`
- **Summary:** Matching `key in {"variant", "kind"}` at arbitrary nesting depth logs raw values for user/MCP tool arguments named `"kind"` or `"variant"` inside `rawInput`, `tool_input`, or `args`, violating the no-payload-value-logging invariant.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `706d487`. Replaced the depth-blind key check in `_describe_fault_details` across `tth-antigravity`, `tth-cursor`, and `tth-grok` with an explicit `_LOGGED_VALUE_PATHS` allowlist (`kind`, `params.toolCall.kind`, `params.update.kind`, `params.update.sessionUpdate`, `params.toolCall.rawInput.variant`), and updated `tests/acp/test_connection.py` in all three splits to verify real ACP tag paths and assert that nested `rawInput.kind`, `tool_input.kind`, `tool_input.variant`, and `args.kind` values are never logged.

### 2. Delete dead `resync` mode from `tth-antigravity` and drop redundant `set_session` calls
- **Location:** `tth-antigravity/src/tth_antigravity/acp/normalizer.py:L86-L112,L184-L187,L236-L239`, `tth-antigravity/src/tth_antigravity/harness/adapter.py:L184-L224`, `tth-antigravity/tests/harness/test_adapter.py:L894-L908`
- **Summary:** With `session/load` replaced by `session/resume`, Antigravity's split-owned `AcpSessionNormalizer` never uses `resync=True`, leaving dead `_resync_mode`/`_record_resync` code, redundant `set_session(..., resync=False)` calls in `adapter.py`, and a misleading `replay` parameter in `test_adapter.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `706d487`. Deleted `_resync_mode`, the `resync` parameter on `set_session`, and `_record_resync()` from `tth-antigravity/src/tth_antigravity/acp/normalizer.py`, updated its `_offset_epoch` comment, dropped the duplicate `set_session` call in `adapter.start()` and all `resync=False` kwargs in `adapter.py`, and renamed the `replay` parameter to `before_bind` in `tth-antigravity/tests/harness/test_adapter.py`.

### 3. Keep `session/load` out of `ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS` so the protocol boundary enforces the fix
- **Location:** `tth-antigravity/src/tth_antigravity/acp/protocol.py:L19-L22`, `tth-antigravity/tests/acp/test_connection.py:L366-L386`
- **Summary:** `ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS` still inherits `"session/load"` from the vendored `base.py` allowlist even though `session/load` must not be sent to `agy`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `706d487`. Subtracted `"session/load"` from `ANTIGRAVITY_ALLOWED_OUTBOUND_METHODS` in `tth-antigravity/src/tth_antigravity/acp/protocol.py` and verified in `test_antigravity_protocol_allows_resume_config_and_close` (`tth-antigravity/tests/acp/test_connection.py`) that outbound `session/load` fails with `ErrorCode.UNSUPPORTED_NATIVE_EVENT`.

### 4. Update the remaining managed `llm-wiki/` pages that still claim Antigravity uses `session/load` / `loadSession`
- **Location:** `llm-wiki/wiki/capabilities/unified-harness-adapters.md:L54`, `llm-wiki/wiki/requirements/probe-and-configure-harnesses.md:L35`, `llm-wiki/wiki/capabilities/floor-and-probe-compatibility.md:L26`
- **Summary:** Three managed wiki pages still claim Antigravity resumes with `session/load` or only checks session loading, contradicting the updated provider-adapters and compatibility-and-adapters pages.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in `706d487`. Updated `llm-wiki/wiki/capabilities/unified-harness-adapters.md`, `llm-wiki/wiki/requirements/probe-and-configure-harnesses.md`, and `llm-wiki/wiki/capabilities/floor-and-probe-compatibility.md` (along with their verification frontmatter, `provider-adapters.md`'s `_describe_fault_details` description, and `llm-wiki/wiki/log.md`'s `Pages:` list) and verified with `wiki_lint`.
