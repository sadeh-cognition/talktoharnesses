# Strict Review — Round 07

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `d8933f0`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. The adapter ignores the field some error results use to name their message
- **Location:** `tth-claude/src/tth_claude/harness/schemas.py:L118-L120`, `tth-claude/src/tth_claude/harness/lifecycle.py:L56,L267`
- **Summary:** The SDK documents that some error results carry only `user_message_uuid`, but the adapter read only the list. An injected one left the turn active for good; another left its answered prompt to the drain, which waits 60 s and closes the session if no end is reported.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `ClaudeResultMessage.took_in` reads the list, else the singular field, and is all the lifecycle uses; tests cover both kinds of error result (`4eb8187`).

### 2. A result that names only another turn's message is taken as this turn's
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L50-L59,L267-L280,L354-L362`
- **Summary:** `settle` returned a boolean that did not tell "names nothing" from "names someone else's message". After a stream failure between a message's `completed` report and its result, that late result could fail the next turn or be held as its own.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `_ActiveTurn` keeps every message it was given, and `owns` decides whether a result is the turn's, apart from `settle`, which now only updates state; a result that names only an earlier turn's messages is ignored, with tests. Corrected the wiki (`4eb8187`).

### 3. The rule for ending a turn is written twice, and the copies disagree
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L175-L183,L298-L310`
- **Summary:** `unsent` and `_on_lifecycle` each handled a message that gets no result, and only the latter failed a turn left with none, so a steer whose send failed after the prompt was refused left the turn active for good.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both call `_drop`, the one rule; an unsent prompt stays silent, since `reject_prompt` gives the caller the error. Added tests. The live gate passed on the final code (`4eb8187`).
