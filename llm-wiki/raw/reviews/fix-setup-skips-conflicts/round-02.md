# Strict Review — Round 02

- **Date:** 2026-12-28
- **Branch:** `fix/setup-skips-conflicts`
- **Base:** `4069bfd66101a244b19de1e6e5dd6b6129f83751`
- **Reviewed HEAD:** `00cd9d21fd0239ffc7e63c71b768a3b943b3e9ec`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** [Provision sandbox workspaces](../../../wiki/requirements/provision-sandbox-workspaces.md)
- **User Decision:** "Fix all then commit."

## Findings and Decisions

### 1. The conflict regex misses half-resolved files and can hang
- **Location:** `src/talktoharnesses/remote/workspace_runner.py:L103-L104,L172-L178`
- **Summary:** `_CONFLICT` needed a whole `<<<<<<<`/`=======`/`>>>>>>>` sequence, so a file left with only some of the markers still failed the session. Without a closing marker its search time grew with the cube of the marker count, while both locks were held and outside the setup timeout.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One outer marker at the start of a line now counts (`_CONFLICT_MARKER`), a linear search that also catches half-resolved files; added `test_a_half_resolved_conflict_holds_the_script_back` and updated the docs (`37e8202`).

### 2. A conflict without the directory lock logs two contradictory warnings
- **Location:** `src/talktoharnesses/remote/sandbox_workspace.py:L354-L359,L410-L416`, `tests/unit/remote/test_sandbox_workspace.py:L165`
- **Summary:** The proxy logged that setup "ran without the shared directory lock" and then that it was "not run". The documented `directory_lock: false` on `conflicted` had no test.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The warning now says setup "could not take the shared directory lock", in the docs too, and `test_degraded_directory_lock_is_logged` covers `conflicted` (`37e8202`).
