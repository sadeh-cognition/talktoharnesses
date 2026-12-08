# Strict Review — Round 05

- **Date:** 2026-12-09
- **Branch:** `master`
- **Base:** `f57da59` (`HEAD`)
- **Reviewed HEAD:** `f57da59` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** Normalize Antigravity `mcp_<server>_<tool>` tool names to canonical `mcp__<server>__<tool>`
- **User Decision:** Fix all 3 findings, record Round 05, and commit

## Findings and Decisions

### 1. Extract MCP wire-name normalization out of `AcpSessionNormalizer`, unify the three tool-name call sites, and deduplicate adapter wiring
- **Location:** `tth-antigravity/src/tth_antigravity/acp/normalizer.py:L99-L129, L324-L326, L363, L507-L512`, `tth-antigravity/src/tth_antigravity/harness/adapter.py:L177-L179, L213-L215, L544-L562`
- **Summary:** Adding two prefix-tuple fields and two normalization methods directly to the 876-line `AcpSessionNormalizer` plus three repeated raw-name extraction wrappers and duplicate `set_mcp_servers` calls in `AntigravityAdapter.start()` and `resume()` bloats both modules instead of isolating agy's MCP wire-name translation behind a focused collaborator and single choke points.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Extracted `McpToolNameNormalizer` into `tth-antigravity/src/tth_antigravity/acp/tool_calls.py`, replaced the two prefix-tuple fields on `AcpSessionNormalizer` with a single `_mcp_tools` collaborator and a unified `_tool_name()` helper across `_tool_call`, `_tool_call_update`, and `on_permission_request`, and consolidated `set_mcp_servers` wiring (accepting `Iterable[str]`) into `AntigravityAdapter._apply_session_configuration()`.

### 2. Fix hash-order nondeterminism in `set_mcp_servers` and test the canonical-prefix collision guard
- **Location:** `tth-antigravity/src/tth_antigravity/acp/normalizer.py:L109-L129`, `tth-antigravity/tests/acp/test_normalizer.py:L1053-L1068`
- **Summary:** Sorting a `set` by `len` alone leaves equal-length server names in hash-dependent order when two hyphenated servers fold to the same underscore wire prefix, and `_mcp_canonical_prefixes` is never exercised because no test configures a leading-`_`/`-` server alongside an unprefixed counterpart.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Sorted unique server names and wire prefixes deterministically with `(-len(x), x)` and used `name.removeprefix(prefix)` in `McpToolNameNormalizer`, and added regression tests in `tth-antigravity/tests/harness/test_mcp_tool_names.py` for hyphen-folded tie-breaking (`("a-b_c", "a_b-c")` in both orders), leading-`_`/`-` canonical-prefix collision protection (`("foo", "_foo")`, `("foo", "-foo")`), and clearing registered servers.

### 3. Keep `test_normalizer.py` under 1,000 lines, stop growing `test_adapter.py`, and fix the `ruff format` failure
- **Location:** `tth-antigravity/tests/acp/test_normalizer.py:L981-L1084`, `tth-antigravity/tests/harness/test_adapter.py:L1086-L1156`
- **Summary:** Appending the new MCP tests pushes `test_normalizer.py` over 1,000 lines (`978 -> 1,084`), grows `test_adapter.py` further (`1,080 -> 1,156`), and introduces `ruff format` violations in `test_adapter.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Reverted the additions to `tth-antigravity/tests/acp/test_normalizer.py` (back to 978 lines) and `tth-antigravity/tests/harness/test_adapter.py` (back to 1,080 lines), moved the MCP unit, normalizer, and adapter start/resume tests into `tth-antigravity/tests/harness/test_mcp_tool_names.py`, and verified `ruff format --check`, `ruff check`, `pyrefly check`, `scripts/check_split_drift.py`, and all 260 tests pass.
