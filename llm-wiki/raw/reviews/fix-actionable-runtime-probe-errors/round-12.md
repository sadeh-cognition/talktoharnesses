# Strict Review — Round 12

- **Date:** 2026-12-27
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `217f24a97a1ade233e74b180dc71a423a6be7b41`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record.

## Findings and Decisions

### 1. After one hang, Cursor probes keep timing out even when the CLI is fixed
- **Location:** talktoharnesses `tth-cursor/src/tth_cursor/harness/probe.py:L114-L143`
- **Summary:** The shared model discovery is shielded from cancellation and has no deadline, so later probes join a hung one and time out until the split restarts, and its CLI processes stay. The base has the same gap, but the new message tells users to check that the CLI runs, which then cannot help.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The CLI has 45 seconds for each step, opening a session or switching its model (`_STEP_TIMEOUT`), and the split's shutdown ends a running discovery. The limit is on the steps and not on the whole discovery, as first proposed, because Cursor is asked for each model in turn: one that is only slow still finishes for the next probe. The wiki says so. talktoharnesses `00ddcdc80871e8be38f46674f301e4164a78e2ad`.

### 2. Forking a chat skips the new error message
- **Location:** agentbahn `agentbahn/chat/provisioning.py:L197-L202`; also `agentbahn/chat/services.py:L651`, `agentbahn/chat/reading.py:L195`, `agentbahn/chat/deletion.py:L87`
- **Summary:** A fork starts a session and can fail because its runtime cannot be used, but answered 409 with the raw client text, "HTTP 409 [provider_incompatible]: …". Three other places showed that text for other refusals.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Provisioning raises through `raise_for_unusable_runtime`, so a fork and an inline chat answer 422 "The <runtime> runtime cannot be used: …". `raise_for_refusal` replaces the four translations and shows TalkToHarnesses' message alone. agentbahn `3de62a77fdfe34fb9893205c476a6b6a30b3ddd7`.

### 3. A test added in round 10 is flaky
- **Location:** talktoharnesses `tth-opencode/tests/test_cli_command.py:L77-L87`
- **Summary:** `test_a_cancelled_command_leaves_no_process` fails now and then. A process reaped between opening and reading `/proc/<pid>/stat` raises `ProcessLookupError`, which the test does not catch.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The test treats that error as "not running". It still failed under load, which showed a second cause in the product, against the review's statement that the product code was fine: a command cancelled while asyncio was still starting it lost only its launcher, and the call then waited for the child that held its pipes. `spawn_in_process_tree` now finishes the spawn and ends the whole tree, in the seven splits that carry it. A new test cancels at each point of the start; six of its eight cases failed before. talktoharnesses `00ddcdc80871e8be38f46674f301e4164a78e2ad`.
