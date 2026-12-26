# Strict Review — Round 01

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `7c162a5aaca6584f3f868d3869efc162fa2f1d1c`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record.

## Findings and Decisions

### 1. `resolve_executable` carries error-message context in 10 copies
- **Location:** talktoharnesses `tth-*/shared/paths.py:L39-L130`, `src/talktoharnesses/runtime/paths.py:L34-L92`
- **Summary:** Three optional parameters, a conditional context dict and a catch-and-re-raise were threaded through every copy, unused in the core one.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `resolve_executable` takes only a path again; `resolve_kind_executable` adds the CLI's names once. The core copy is back to master's version. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`.

### 2. Agentbahn classifies TalkToHarnesses errors by their English text
- **Location:** agentbahn `agentbahn/talktoharnesses.py:L502-L529`
- **Summary:** Substring checks picked the wording, and everything else was called a version mismatch.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One sentence for every cause, `The <runtime> runtime cannot be used: <reason>.`, with no check of the text. agentbahn `316ec02f0bf6fe718f2112f3b5630d71822726b2`.

### 3. `_invalid_executable_message` is a branch ladder beside an existing table pattern
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L237-L303`
- **Summary:** The same subject was built four times, with nested fallbacks per reason.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replaced by the `_EXECUTABLE_REASONS` table and one formatter. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`.

### 4. Executable owner mismatch is not actionable
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L141-L161`, agentbahn `agentbahn/talktoharnesses.py:L540`
- **Summary:** `executable_owner_mismatch` kept its generic phrase, and Agentbahn did not map the code.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Worded from the same table, naming the CLI, its variable and the fix; Agentbahn answers 422 as for a missing executable. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`, agentbahn `316ec02f0bf6fe718f2112f3b5630d71822726b2`.

### 5. Unsupported platforms are told to install the CLI first
- **Location:** talktoharnesses `probe.py` of antigravity, cursor, grok, muse and prime-agent
- **Summary:** The executable was resolved before the platform was checked.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** These splits and OpenCode check the platform first. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`.

### 6. "On the TalkToHarnesses host" is wrong for sandboxed harnesses
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L237-L303`, agentbahn `agentbahn/talktoharnesses.py:L507`
- **Summary:** The check runs inside the sandbox image under the default backend.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Messages say "where the harness runs"; Agentbahn's fallback is gone. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`, agentbahn `316ec02f0bf6fe718f2112f3b5630d71822726b2`.

### 7. `details` has no consistent contract
- **Location:** talktoharnesses `shared/paths.py`, `shared/compatibility.py`, `shared/model_discovery.py:L34`, `tth-muse/src/tth_muse/harness/probe.py`
- **Summary:** `executable` was a name or a path, some raises had no reason, Muse let `OSError` escape, and platform errors were recognised by which keys were present.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Failures of a harness CLI, its platform and its floor set `reason`; `executable` is always the command; one `spawn_failed` helper serves the probes, model discovery and Muse. Two raises stay generic on purpose, as neither is a fault of the user's setup: a launch snapshot without an executable, and a kind that uses no external CLI. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`.

### 8. Neither wiki was updated
- **Location:** agentbahn `llm-wiki/wiki/interfaces/chat-http-api.md:L277`, `create-project-harnesses-from-chat.md:L111`; talktoharnesses `probe-and-configure-harnesses.md`
- **Summary:** The pages described every incompatibility as a version mismatch.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both wikis updated. The approved actionable-errors amendment prescribed the old sentence, so the new wording is recorded as `raw/product/unusable-runtime-message-requirements-amendment.md` in agentbahn. talktoharnesses `829f91281f583e38b12a420622f335bc2528e0d4`, agentbahn `316ec02f0bf6fe718f2112f3b5630d71822726b2`.
