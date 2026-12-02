# Strict Review — Round 03

- **Date:** 2026-12-02
- **Branch:** `master`
- **Base:** `54cd873` (`HEAD`)
- **Reviewed HEAD:** `54cd873` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Pin and verify Grok CLI 1.0.98 (Dockerfile pin, `initialize._meta.modelState` probe parsing, synthetic `chat_history.jsonl` user entries)
- **User Decision:** `fix all and record`

## Findings and Decisions

### 1. Delete `_ModelDetail` and `_apply_model_details`, and consolidate `initialize` parsing behind one clean boundary
- **Location:** `tth-grok/src/tth_grok/harness/probe.py:L37-L48, L86-L97, L131-L241`
- **Summary:** `_ModelDetail` shadows `HarnessModelInfo` fields only so `_apply_model_details` can copy them onto bare `HarnessModelInfo` items with a dead `and model.label is None` guard, while `initialize` parsing is split between `_probe_initialize` and `_parse_init_model_state` with 7 manual `cast(...)` dances and 4 copy-pasted strip checks.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Deleted `_ModelDetail` and `_apply_model_details`, changed `_InitializeProbe` to store `models: dict[str, HarnessModelInfo]` directly (merged in `probe_grok` in one expression and passed directly into `capabilities.model_copy`), unified `loadSession` and `_meta.modelState` parsing into `_parse_initialize_result`, and replaced the 7 inline casts and repeated strip checks with `_as_dict` and `_nonempty_str`.

### 2. Fix three edge-case bugs in `_parse_model_efforts` and `_parse_init_model_state`
- **Location:** `tth-grok/src/tth_grok/harness/probe.py:L171-L220`
- **Summary:** `supportsReasoningEffort: False` is checked after `reasoningEfforts` (advertising efforts for non-reasoning models if a list is present), `item.get("id") or item.get("value")` short-circuits on whitespace or non-string `"id"`, and `modelId` / `currentModelId` are validated stripped but stored/looked up unstripped.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Checked `supportsReasoningEffort is False` before parsing `reasoningEfforts`, resolved effort IDs via `_nonempty_str(item.get("id")) or _nonempty_str(item.get("value"))`, and normalized `modelId` and `currentModelId` through `_nonempty_str`.

### 3. Close test-boundary and coverage gaps in `test_probe.py` and `test_model_calls.py`
- **Location:** `tth-grok/tests/harness/test_probe.py:L155-L256`, `tth-grok/tests/harness/test_model_calls.py:L258-L332`
- **Summary:** `test_probe.py` bypasses `_probe_initialize` by calling private `_parse_init_model_state` and monkeypatching `_probe_initialize`, omits coverage of `supportsReasoningEffort: False`, missing `currentModelId` / unmatched models, and `"value"`-only / duplicate / unlabelled efforts; `test_model_calls.py` always sets both `synthetic_reason` and `<system-reminder>` together so neither guard in `_is_turn_user_entry` is independently tested.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Added optional `init_meta` to `_FakeAcpProcess` in `tth-grok/tests/fakes.py`, wired `test_probe_grok_reads_per_model_efforts_and_labels_from_initialize` through `_probe_initialize` via a shared `_fake_supervisor` helper, added coverage for `supportsReasoningEffort: False` (with `reasoningEfforts` present), unmatched models, whitespace-padded IDs, unknown `currentModelId` fallback, and `"value"`-only / duplicate / blank-label effort entries in `tth-grok/tests/harness/test_probe.py`, and separated `synthetic_reason` and `<system-reminder>` cases in `tth-grok/tests/harness/test_model_calls.py`.

### 4. Inline the SHA-256 constants in `GROK_INSTALL` to drop unnecessary f-string brace-escaping
- **Location:** `scripts/render_dockerfiles.py:L95-L117`
- **Summary:** Both 64-char `ARG GROK_SHA256_*=...` lines fit under 100 characters inline, so defining two module constants and turning `GROK_INSTALL` into an f-string with 12 doubled `${{...}}` shell escapes adds incidental noise.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Inlined both SHA-256 values into a plain triple-quoted `GROK_INSTALL` template in `scripts/render_dockerfiles.py`; `scripts/render_dockerfiles.py --check` confirmed the rendered `tth-grok/Dockerfile` is unchanged.
