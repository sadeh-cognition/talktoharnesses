# Strict Review — Round 03

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `bb7cc76`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. The Claude pair is exact, but the code still treats it as a minimum version
- **Location:** `tth-claude/src/tth_claude/harness/compatibility.py:L80-L99`, `scripts/render_supported.py` (`_floor_label`), `tth-claude/tests/harness/test_compatibility.py:L41-L61`, `SUPPORTED_HARNESSES.md:L72`
- **Summary:** The split runs only the CLI its pinned SDK bundles (round 02, finding 1), yet `match_release` still compared the CLI to a minimum, two tests covered pairs that cannot occur, and `SUPPORTED_HARNESSES.md` said `>=`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `match_release` checks both versions for equality, as Codex's does; the label says `(exact)`, and one parametrized test covers mismatched pairs (`9a193e5`).

### 2. `ended` documents a guarantee the CLI does not make, and a refused prompt leaves the turn open
- **Location:** `tth-claude/src/tth_claude/harness/schemas.py:L125-L145`, `tth-claude/src/tth_claude/harness/lifecycle.py` (`_on_lifecycle`), `llm-wiki/wiki/requirements/steer-interrupt-and-switch-harness.md:L28`
- **Summary:** The docstring promised `queued`, `started`, then exactly one final state, which CLI 2.1.358's schema contradicts. A turn whose only message is `discarded` or `refused` gets no result and stayed active.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added `ClaudeCommandLifecycle.never_ran`; a turn whose last message is discarded or refused with no held result fails with `provider_error`, with tests. Corrected the docstring and the wiki. The live gate passed on the final code (`9a193e5`).

### 3. The check of the SDK's private `_query` is still manual
- **Location:** `tth-claude/src/tth_claude/harness/native_frames.py:L41-L45`, `tth-claude/tests/harness/test_native_frames.py:L46-L57`
- **Summary:** The docstring told an SDK bump to re-check `_query`, and every test set the attribute itself, so none would notice the SDK renaming it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `test_the_pinned_sdk_has_the_private_stream` checks a normally constructed client and the SDK's `Query`; the docstring no longer asks for a manual check (`9a193e5`).

### 4. Version claims still disagree after the bump
- **Location:** `llm-wiki/wiki/requirements/submit-turns-and-stream-events.md:L40`, `tth-claude/tests/native_stream.py:L6`, `tth-claude/src/tth_claude/harness/schemas.py:L144`
- **Summary:** The wiki said the streaming tests are written from SDK 0.2.176 and CLI 2.1.316 while the test helper names the pinned SDK, and the `ended` docstring named two CLI versions.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The wiki names the pinned SDK and its bundled CLI, and the `ended` docstring names no version (`9a193e5`).
