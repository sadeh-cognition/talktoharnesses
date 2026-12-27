# Strict Review — Round 02

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `c5c0cf4141b16f107289179b2702e9ea94b1c69f`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record.

## Findings and Decisions

### 1. Capability discovery bypasses the new executable handling
- **Location:** agentbahn `agentbahn/talktoharnesses.py:L502-L531`, `agentbahn/chat/harness_options.py:L204-L217,L323-L326`
- **Summary:** Only `provider_incompatible` was in the shared helper, so discovery answered 200 with Default options for an unusable executable, against the amendment and the Chat HTTP API page.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `raise_for_unusable_runtime` maps all three codes and serves probes and discovery; the discovery test covers each code. agentbahn `df4eb50c2f41080b318128a98ecadc35c3d283a6`.

### 2. Common CLI failures still say only "provider incompatible"
- **Location:** talktoharnesses `tth-*/harness/probe.py`, `tth-*/harness/compatibility.py`, `tth-*/shared/model_discovery.py:L35-L43`
- **Summary:** A failed `--version`, unreadable version output and a failed model listing set no reason, and Agentbahn's former advice was gone.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Reasons `version_command_failed`, `version_unreadable` and `model_discovery_failed`, worded in `_INCOMPATIBLE_REASONS`. A model or agent list that cannot be parsed stays generic. talktoharnesses `e63666f0cbf09aa0a756d8e06d13f06e2eb8cace`.

### 3. The platform rule runs twice per probe
- **Location:** talktoharnesses `harness/probe.py` and `harness/compatibility.py` of antigravity, cursor, grok, opencode and prime-agent; `shared/compatibility.py:L156-L184`
- **Summary:** The new pre-check repeated the one in `match_release`, and `assert_supported_platform` had two branches raising the same details.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `match_release` of these splits no longer checks the platform or takes one; one branch remains in `assert_supported_platform`. talktoharnesses `e63666f0cbf09aa0a756d8e06d13f06e2eb8cace`.

### 4. Errors at session launch cannot name the CLI
- **Location:** talktoharnesses `runtime/supervisor.py:L82-L92`, `shared/process_tree.py:L35-L40`
- **Summary:** Only `resolve_kind_executable` added the CLI's names, so launch errors, and `batch_file_unsafe_args` always, read without them.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The `naming_executable` context manager replaces `spawn_failed` and wraps checking and starting the CLI in probes, model discovery and the supervisor; tested through `spawn` in every supervised split. talktoharnesses `e63666f0cbf09aa0a756d8e06d13f06e2eb8cace`.

### 5. `_version_mismatch_message` is dead code
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py`
- **Summary:** Nothing sets the `supported_versions` detail it needs; `below_floor` does its job.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Deleted, with its tests and the Grok details that fed it. talktoharnesses `e63666f0cbf09aa0a756d8e06d13f06e2eb8cace`.

### 6. `exc.message or str(exc)` guards against a case the type rules out
- **Location:** agentbahn `agentbahn/chat/routers/common.py:L80`, `agentbahn/project_harnesses/api.py:L44`
- **Summary:** `APIError.message` is always a string, and the fallback would show the raw client text.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both use `exc.message`. agentbahn `df4eb50c2f41080b318128a98ecadc35c3d283a6`.
