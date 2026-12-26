# Strict Review — Round 03

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `5262118069c5f721a59c6dde8a5f287f862c25f4`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. Six copies of "run the CLI and explain its failure"
- **Location:** talktoharnesses `harness/probe.py` of antigravity, cursor, grok, muse, opencode and prime-agent; `shared/model_discovery.py:L15-L48`
- **Summary:** Each probe ran `--version` and built the same failure details that `run_model_command` already builds; only Muse killed the process when the probe was cancelled.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `shared/cli_command.py` (`run_cli`, `cli_version`) replaces `shared/model_discovery.py` and the six version blocks; it takes the reason and kills the process when cancelled. talktoharnesses `5e5c937e55b5a18b71a2d3d90d6174d115ab7127`.

### 2. A failed `opencode agent list` is reported as a failed model listing
- **Location:** talktoharnesses `tth-opencode/src/tth_opencode/harness/probe.py:L143-L156`, `shared/model_discovery.py:L35-L45`
- **Summary:** `run_model_command` always set `model_discovery_failed`, also for OpenCode's other commands. Introduced by round 02's fix for its finding 2.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The agent list has its own reason, `agent_discovery_failed`, tested through a stand-in CLI. talktoharnesses `5e5c937e55b5a18b71a2d3d90d6174d115ab7127`.

### 3. `naming_executable` blames the CLI for every `OSError`
- **Location:** talktoharnesses `tth-*/shared/paths.py:L52-L66`, `runtime/supervisor.py:L218`
- **Summary:** A sandbox out of processes and a working directory that cannot be entered both read "the CLI was found but could not be started".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `naming_executable` raises `sandbox_unavailable` with `process_limit_reached` for a refused fork, and `resolve_directory` in the splits refuses a directory that cannot be entered. talktoharnesses `5e5c937e55b5a18b71a2d3d90d6174d115ab7127`.

### 4. Codex and Claude version mismatches still say only "provider incompatible"
- **Location:** talktoharnesses `tth-codex/src/tth_codex/harness/compatibility.py:L82-L92`, `tth-claude/src/tth_claude/harness/compatibility.py:L83-L93`, and the missing-SDK errors of both `harness/probe.py`
- **Summary:** These errors set no reason, and Agentbahn no longer adds its own advice.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Reasons `sdk_version_mismatch`, naming the package and both versions, and `sdk_missing`, raised through `require_version` and `sdk_missing` in `shared/compatibility.py`. talktoharnesses `5e5c937e55b5a18b71a2d3d90d6174d115ab7127`.
