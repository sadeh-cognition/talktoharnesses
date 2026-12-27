# Strict Review — Round 13

- **Date:** 2026-12-27
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `0eddf67ec81eb607f66ab4f964396cbbd279fba4`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record.

## Findings and Decisions

### 1. One stored harness with a retired model blocks the whole model picker
- **Location:** agentbahn `agentbahn/chat/harness_options.py:L213-L217` and `L296-L301`; talktoharnesses `tth-cursor/src/tth_cursor/harness/probe.py:L115`
- **Summary:** Since round 06 Cursor's probe refuses a harness whose model Cursor no longer lists, with the error code of a runtime that cannot be used. Option discovery probes stored harnesses and raised on it, so the options request answered 422 and the user could not pick another model. Antigravity and Muse models, and refused efforts and modes, already had the gap.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Only a temporary harness, which has no settings, tells that the runtime cannot be used. A stored harness's refusal ends the search among stored harnesses and goes on to a temporary one, so a broken runtime is not probed with each of them. The new tests fail without the change. agentbahn `e260af6aa7a04cd6c161a136b99d10eb90f19750`.

### 2. Cursor and Antigravity each have their own shared-discovery code
- **Location:** talktoharnesses `tth-cursor/src/tth_cursor/harness/probe.py:L121-L176`; `tth-antigravity/src/tth_antigravity/harness/probe.py:L100-L185`
- **Summary:** Both kept a cache, a table of running discoveries, a shielded wait, a finish callback and a shutdown. Cursor's shutdown, added in round 12, neither refused new discoveries nor survived cancellation, and the drift check did not compare the two.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One vendored `SharedDiscovery` (`runtime/discovery.py`), with a vendored test, holds the results, the running discoveries and the supervisor of their CLIs. Each split keeps its discovery function and time limit. The drift check compares both files. talktoharnesses `e17daf3b1ae4d06ddf35a83e2dc816af4301fa00`.

### 3. A CLI that dies at the sandbox's process limit gets the wrong advice
- **Location:** talktoharnesses `tth-*/src/*/shared/cli_command.py:L55-L63` (the six splits that carry it)
- **Summary:** A CLI that starts but is refused a thread read as one that failed, with the advice to check its sign-in. Codex and Claude already report the process limit.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `run_cli` raises `process_limit_error` when the CLI's error output tells of a refused fork or thread. `names_process_limit` in tth-types is the text rule, which `process_limit_reached` uses too. talktoharnesses `e17daf3b1ae4d06ddf35a83e2dc816af4301fa00`.

### 4. A test file grows past 1,000 lines
- **Location:** agentbahn `tests/test_chat_forks.py`
- **Summary:** Round 12's refused-fork test took it from 963 to 1,005 lines.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The copied transcript's test, which needs none of the file's helpers, moved to `tests/test_chat_copied_transcript.py`; `test_chat_forks.py` has under 840 lines. agentbahn `e260af6aa7a04cd6c161a136b99d10eb90f19750`.
