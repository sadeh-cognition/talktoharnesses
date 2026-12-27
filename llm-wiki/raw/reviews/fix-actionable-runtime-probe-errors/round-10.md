# Strict Review — Round 10

- **Date:** 2026-12-27
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `2f946d9d869115b3f1a0d5ed65a8868882c565d7`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. A wrapped CLI that hangs defeats the probe's deadline
- **Location:** talktoharnesses `tth-{antigravity,cursor,grok,muse,opencode,prime-agent}/src/*/shared/cli_command.py:L43-L56`
- **Summary:** A cancelled `run_cli` kills only the process it started and then waits for it without a limit. When that is a launcher, its child holds the pipes and the wait lasts as long as the child does: 12 s for a 1 s timeout, where the base took 1 s. Regression of round 03's kill on cancel.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `run_cli` starts the command with `spawn_in_process_tree`, and a cancelled call kills the whole tree. `ProcessTree.reap`, taken from `ProcessHandle._finalize`, which now uses it too, closes the pipes and waits at most 1 s, so a child in a session of its own cannot hold the call up either. The tests cover the CLI itself, a launcher's child, a child that outlives its launcher and one in its own session; the last three fail on the old code. talktoharnesses `54db0bf47714f94050f1f86636f033e779ac70dc`.

### 2. A session that hangs while it starts or resumes still reads "protocol error"
- **Location:** talktoharnesses `tth-*/src/*/service.py` (`create_session`, `_start_or_resume`)
- **Summary:** Round 09 named only the probe's timeout. In all nine splits a start or resume that hangs still lets a bare `TimeoutError` escape as an internal error of the split.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `in_time` in the vendored `shared/deadline.py` replaces `probe_in_time` and is used for the probe, the start and the resume, with the new reasons `start` and `resume` and their wording. `tests/test_deadline.py` replaces `tests/test_probe_deadline.py` as a test every split must carry. OpenCode's own startup checks, which can fail earlier, keep the generic "runtime timeout". talktoharnesses `54db0bf47714f94050f1f86636f033e779ac70dc`.

### 3. An unexpected probe failure reads "provider incompatible", and its cause is lost
- **Location:** talktoharnesses `src/talktoharnesses/application/service.py:L479-L484`
- **Summary:** `probe_harness` turns any unexpected exception, such as a split's reply that fails validation, into `provider_incompatible` without a reason, and logs nothing.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The proxy logs the exception and raises `runtime_start_failed`, whose message points to the server's log. talktoharnesses `54db0bf47714f94050f1f86636f033e779ac70dc`.
