# Strict Review — Round 01

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `435f786` plus the uncommitted working tree
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. The final-state list is incomplete, and its source is wrong
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L30`, `tth-claude/src/tth_claude/harness/schemas.py:L125-L133`
- **Summary:** The CLI's schema names four terminal message states; the change added `discarded` but not `refused`, and credited the state to SDK 0.2.205 although CLI 2.1.316 already had it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `ClaudeCommandLifecycle.ended` covers all four states and replaces `_FINAL_STATES`; the docstring and log entry now credit the CLI (`d1ad60f`).

### 2. The new lifecycle test nearly duplicates an existing one
- **Location:** `tth-claude/tests/harness/test_turn_lifecycle.py:L135-L146`
- **Summary:** `test_a_held_result_ends_the_turn_once_its_last_message_ends` checked the same transition as `test_a_held_result_ends_the_turn_when_its_last_message_ends`, with weaker assertions.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Deleted the new test and parametrized the existing one over the four terminal states (`d1ad60f`).

### 3. The compatibility tests hardcode the SDK version
- **Location:** `tth-claude/tests/harness/test_compatibility.py:L19-L48`
- **Summary:** Every bump edited four literals in tests about CLI floor behaviour, while nothing checked that the `pyproject.toml` pin equals the floor's SDK version.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The tests read the version from the packaged floor, and `test_the_floor_names_the_pinned_sdk` checks the pin (`d1ad60f`).

### 4. Docs and comments still describe the old CLI
- **Location:** `tth-claude/src/tth_claude/data/compatibility/claude.json:L15`, `tth-claude/src/tth_claude/harness/probe.py:L29`, `llm-wiki/wiki/requirements/steer-interrupt-and-switch-harness.md:L28`, `llm-wiki/wiki/requirements/probe-and-configure-harnesses.md:L98`, `llm-wiki/wiki/operations/testing-guidelines.md:L42`
- **Summary:** They listed the old message states and said only the served catalog names Fable 5.2, which CLI 2.1.358's own `fable` alias runs; the gate entry was out of date order.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated the pages, the compatibility notes, `SUPPORTED_HARNESSES.md` and the comments, including the same claim in `src/talktoharnesses/gateway/routes.py`; moved the gate entry after 2026-12-08 (`d1ad60f`).
