# Strict Review — Round 07

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `dcde9128af42cdb5c28db44d7aaf664a80d9d965`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. A directory behind a locked parent is still reported as "not found"
- **Location:** talktoharnesses `tth-*/src/*/shared/directories.py:L15-L22`, `tth-*/src/*/shared/paths.py:L86-L93`
- **Summary:** Round 06's fix for its finding 6 covered only a directory that itself cannot be entered; a parent that cannot be entered makes `resolve(strict=True)` raise `PermissionError`, which was handled as a missing path, for the CLI too.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `PermissionError` is `cannot_enter` for a directory and the new `cannot_reach` for a CLI; both messages point at the directories above. talktoharnesses `b127cac4715de0a765327bd48db73f1e88878823`.

### 2. The probe and the proxy disagree on Cursor's `default` model
- **Location:** talktoharnesses `tth-cursor/src/tth_cursor/harness/probe.py:L62-L70`, `src/talktoharnesses/providers/effort.py:L18-L26`, `tth-*/src/*/shared/effort.py:L43-L44`
- **Summary:** Three copies of the rule that turns a configured model into its listed id, and only the probe's mapped `default` to `auto`, so the proxy refused a harness switch the probe accepts.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `advertised_model_id` maps it in the proxy and in the splits' `shared/effort.py`; Cursor's probe and the effort check use the latter. talktoharnesses `b127cac4715de0a765327bd48db73f1e88878823`.

### 3. `require_offered` breaks a written layering rule
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L115-L130`, `llm-wiki/wiki/operations/development-guidelines.md:L49`, `llm-wiki/wiki/decisions/split-services.md:L34`
- **Summary:** The guidelines keep runtime logic out of `tth-types`, but round 06 added this check there.
- **Decision:** `fix`
- **Rationale:** Selected for fix, as proposed: keep the function and record the exception.
- **Outcome:** Both pages name the `DomainError` constructors and `require_offered` as the only exception. talktoharnesses `b127cac4715de0a765327bd48db73f1e88878823`.

### 4. The branch adds five type errors in split tests
- **Location:** talktoharnesses `tth-opencode/tests/test_cli_command.py:L35,L51,L69`, `tth-opencode/tests/harness/test_probe.py:L274`, `tth-harness/tests/test_harness_adapter.py:L160`
- **Summary:** Tests passed strings where round 04 made `reason` an enum, and one lambda was untyped; only the splits' own Pyrefly runs report these.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** All five are gone. Ten errors that the base already has remain in `tth-harness`, `tth-opencode` and `tth-types` tests. talktoharnesses `b127cac4715de0a765327bd48db73f1e88878823`.

### 5. "Check the platform first" is pasted into six probes and missing from two
- **Location:** talktoharnesses `harness/probe.py` of antigravity, cursor, grok, muse, opencode, prime-agent, codex and claude
- **Summary:** Six probes repeated the same check and lookup, while Codex and Claude imported their SDK first and so could advise installing it on a platform they do not support.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `locate_cli` in `shared/cli_command.py` serves the six; Codex and Claude check the platform before the import, and `match_release` no longer does. talktoharnesses `b127cac4715de0a765327bd48db73f1e88878823`.
