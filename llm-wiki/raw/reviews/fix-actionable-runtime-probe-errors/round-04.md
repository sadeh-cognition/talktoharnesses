# Strict Review — Round 04

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `970c091d0741e6412392926eb80421afa83a3a60`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all then commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record.

## Findings and Decisions

### 1. SDK splits carry executable code they never run, and CLI splits carry SDK code
- **Location:** talktoharnesses `tth-{codex,claude,harness}/src/*/shared/paths.py:L45-L235`, `tth-*/src/*/shared/compatibility.py:L176-L202`
- **Summary:** Codex, Claude and `tth-harness` import only `resolve_directory` from `paths.py`, yet the branch extended the rest there; `sdk_missing` and `require_version` were copied into every split though only two call them.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Every split shares `shared/directories.py` (`resolve_directory`); `shared/paths.py` is gone from the SDK splits, and `sdk_missing` and `require_version` are in `shared/sdk.py` of Codex and Claude only. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 2. The owner-mismatch message leaves out the variable it tells the user to set
- **Location:** talktoharnesses `tth-*/src/*/shared/paths.py:L45-L55`, `tth-types/src/tth_types/errors.py:L286-L303`
- **Summary:** `variable` was sent only when it named the CLI in use, so a CLI found on PATH read "set its executable variable to a copy".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The variable is always sent, with `variable_set` saying whether it names the CLI in use, so the message can name it either way. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 3. Claude's failed model discovery is unexplained
- **Location:** talktoharnesses `tth-claude/src/tth_claude/harness/probe.py:L173-L177`, `tth-codex/src/tth_codex/harness/probe.py:L128-L133`
- **Summary:** Every failure of the Claude CLI during discovery, a sandbox out of processes included, read "provider incompatible"; Codex and `naming_executable` each built the process-limit error themselves.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One `process_limit_error` serves Codex, Claude and `naming_executable`; Claude's other discovery failures set `model_discovery_failed`, as does an empty model list in every split that reports one. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 4. A refused setting is reported as a broken runtime
- **Location:** talktoharnesses `tth-*/src/*/shared/effort.py:L36`, `src/talktoharnesses/providers/effort.py:L68,L86`, and the model and mode checks of the probes
- **Summary:** An effort, model, mode or service tier the harness does not offer was a `provider_incompatible` without a reason, shown as "The Codex runtime cannot be used: provider incompatible."
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `unsupported_setting` words an effort, model, mode or service tier with the value and what to choose instead. The code stays `provider_incompatible`, which the requirements name for these refusals, so Agentbahn's sentence still begins "The … runtime cannot be used". A model the CLI itself rejects during a session keeps its generic message. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 5. Failure reasons are unchecked strings shared by ten packages
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L145-L198`, `tth-*/src/*/shared/cli_command.py`
- **Summary:** A mistyped reason silently reads as the generic message; OpenCode's `config_unreadable` was already in no table.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Enums `ExecutableReason` and `IncompatibleReason`, used by every raise and by `run_cli`; a test checks that each has its wording, `config_unreadable` included. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 6. `version_unreadable` is built by hand six times
- **Location:** talktoharnesses `harness/compatibility.py` of antigravity, cursor, grok, opencode and prime-agent, `tth-muse/src/tth_muse/harness/probe.py:L64-L73`
- **Summary:** The copies had drifted: two cut the CLI's output to 200 characters, four kept all of it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One `version_unreadable` in `shared/compatibility.py`, which cuts the output to 200 characters. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 7. `public_message` is a growing chain of branches
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L201-L222,L344-L358`
- **Summary:** Each code repeated the same call-and-return-if-not-None block, and the wording took `errors.py` from 295 to 408 lines.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `public_message` looks up one formatter per code, and the wording is in `tth_types/public_messages.py`. talktoharnesses `05b19b493c73e238106a366fa596275bbfc23ec1`.

### 8. Agentbahn's two unusable-runtime errors share no type
- **Location:** agentbahn `agentbahn/talktoharnesses.py:L58-L63,L502-L519`, `agentbahn/chat/routers/common.py:L75`, `agentbahn/project_harnesses/api.py:L34-L37`
- **Summary:** Every caller had to list both classes; one forgotten falls through to a 502 "unavailable".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both derive from `HarnessRuntimeUnusableError`, which the chat routes catch; the activation route keeps its 409 and 422. agentbahn `4bf12939b069c199ea244e9cede23658e3a5563a`.
