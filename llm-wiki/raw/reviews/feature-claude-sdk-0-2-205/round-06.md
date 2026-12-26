# Strict Review — Round 06

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `8926a72`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. `completed` as a subset of `commands` leaves turns and sessions stuck
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L36-L58,L298-L304,L348-L357`
- **Summary:** Round 05 kept a message reported `completed` among the turn's open ones until a result named it. A turn that ended first (stream failure, or an interrupted or error result naming none, which the SDK documents) left it to a drain nothing could end, so the next prompt waited 60 s and closed the session; an injected error result naming none left an answered turn active.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `_ActiveTurn` keeps `answered` apart from `commands`; the next result settles the answered messages whether it names them or not, and only `commands` go to the drain. Four new test cases cover these sequences and fail on the old code. Corrected the wiki and the compatibility notes. The live gate passed on the final code (`cd30a21`).

### 2. The `steer` docstring still gives the old rule for ending a turn
- **Location:** `tth-claude/src/tth_claude/harness/adapter.py:L373-L380`
- **Summary:** It said the turn ends only once the CLI reports each of its messages ended, which round 05 replaced.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The docstring says the steer stays in the steered turn and leaves the ending rule to `TurnLifecycle` (`cd30a21`).
