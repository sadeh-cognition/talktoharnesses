# Strict Review — Round 05

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `8d4e311`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. The "no result follows" rule is wrong for a prompt taken in mid-turn
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L270-L340`, `tth-claude/src/tth_claude/harness/schemas.py:L115-L123`, `llm-wiki/wiki/requirements/steer-interrupt-and-switch-harness.md:L28`
- **Summary:** Round 04 fails a turn once its messages have all ended with no held result. The SDK documents that a prompt taken in mid-turn is reported `completed` before the result that names it, and that a prompt answered inside a turn the CLI injected gets a result with that turn's origin, so such a turn fails while the model answers it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The adapter reads `user_message_uuids` and ends a turn on the result that leaves it no message, injected or not; a message reported `completed` with no result held waits for its result, and only a turn whose messages were all dropped fails. Confirmed the field and the order on the bundled CLI against a local dummy API, with tests of those sequences. Corrected the wiki and the compatibility notes. The live gate passed on the final code (`20f5ca4`).

### 2. The turn lifecycle still supports a CLI the exact pair rules out
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L26-L29,L46,L100-L124,L145-L146,L257-L268,L290-L303,L314-L317`
- **Summary:** Since round 03 only CLI 2.1.358 runs, which reports message lifecycles, yet a second mode for a CLI that reports none remains: a grace constant, two flags, a two-stage wait and a special case.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed the grace constant, both flags, the two-stage wait, the special case and the two tests of that mode; the fake CLI's results now name their messages, and three tests that sent no lifecycle reports send them (`20f5ca4`).
