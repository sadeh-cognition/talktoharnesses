# Strict Review — Round 06

- **Date:** 2026-12-10
- **Branch:** `master`
- **Base:** `53bc6bf7` (`HEAD`)
- **Reviewed HEAD:** `53bc6bf7` (uncommitted working-tree changes)
- **Harness / Model:** Antigravity / Gemini 4 Neon (High)
- **Feature / Requirement:** [Report harness token usage](../../../wiki/requirements/report-harness-token-usage.md) (Antigravity `input_tokens` includes `cachedReadTokens`)
- **User Decision:** Fix all 2 findings, record Round 06, do not commit yet

## Findings and Decisions

### 1. Incoherent usage fixture in `test_plan_create_update_and_usage_optional_int`
- **Location:** `tth-antigravity/tests/acp/test_normalizer.py:L241-L256`
- **Summary:** The terminal usage fixture kept `totalTokens: 14` with `inputTokens: 10`, `outputTokens: 4`, and `cachedReadTokens: 3` after updating the assertion to `input_tokens == 13`, asserting an impossible payload (`13 + 4 = 17 > 14`) directly under the comment explaining that agy's input leaves out cache reads.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Updated the fixture and assertion in `tth-antigravity/tests/acp/test_normalizer.py` to `totalTokens: 17` / `assert terminal[0].total_tokens == 17` so `inputTokens + cachedReadTokens + outputTokens == totalTokens`.

### 2. Contradictory wiki claims and missing Antigravity evidence in `report-harness-token-usage.md`
- **Location:** `llm-wiki/wiki/requirements/report-harness-token-usage.md:L84-L95, L173-L219`, `tth-antigravity/tests/acp/test_normalizer.py:L728-L730`
- **Summary:** `Current behavior` added the agy 1.5.14 non-zero cache-read rule right beside a stale claim that agy's `cachedReadTokens` is 0 on every recorded response (also in `test_a_zero_token_count_is_reported_not_dropped`'s docstring), still called Antigravity's split-owned normalizer "the shared ACP normalizer", and omitted Antigravity's normalizer and usage tests from `Implementation evidence` and `Test evidence`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Scoped the `cachedReadTokens: 0` claim to agy 1.4.12 in both `llm-wiki/wiki/requirements/report-harness-token-usage.md` and `tth-antigravity/tests/acp/test_normalizer.py`, changed "shared ACP normalizer" to "Antigravity ACP normalizer", and added `tth-antigravity/src/tth_antigravity/acp/normalizer.py` and its usage tests to the requirement's evidence sections.
