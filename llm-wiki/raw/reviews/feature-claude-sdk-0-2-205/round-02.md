# Strict Review — Round 02

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `cd27820`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. The new floor describes an SDK and CLI pair that cannot occur
- **Location:** `tth-claude/src/tth_claude/data/compatibility/claude.json:L3-L5`, `tth-claude/src/tth_claude/harness/probe.py:L107-L113`, `tth-claude/src/tth_claude/harness/compatibility.py:L42-L76`, `tth-claude/tests/harness/test_compatibility.py:L27-L62`
- **Summary:** The probe accepts only the pinned SDK and always reads its bundled CLI (2.1.358), so a floor of SDK 0.2.205 with CLI 2.1.316 names a pair that never runs. The notes and tests also described explicit CLI paths, which no code path accepts.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Raised the CLI floor to 2.1.358 and removed `cli_source` and every `cli_path` argument; the notes now say the split runs the CLI its SDK bundles, and `test_the_floor_names_the_pinned_sdk_and_its_cli` checks the pair (`68ea56f`).

### 2. The same version-specific explanation is copied into four places
- **Location:** `src/talktoharnesses/gateway/routes.py:L86-L89`, `tth-claude/src/tth_claude/harness/probe.py:L29-L30`, `tth-claude/src/tth_claude/harness/probe.py:L255-L256`, `llm-wiki/wiki/requirements/probe-and-configure-harnesses.md:L97-L100`
- **Summary:** Round 01's fix of finding 4 replaced one dated example model with another in every copy, so the next alias change makes them stale again.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The dated example stays only in the wiki page; `probe.py` states the lasting rule, and `routes.py` says only why its two routes are open (`68ea56f`).

### 3. SDK version numbers in docstrings are updated by hand, and two were missed
- **Location:** `tth-claude/src/tth_claude/harness/native_frames.py:L43`, `tth-claude/tests/native_stream.py:L6`, `tth-claude/tests/harness/test_native_frames.py:L386`
- **Summary:** The bump updated one docstring's SDK version and left two at 0.2.176, although a test already guards the real pin.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** All three docstrings name the pinned SDK instead of a version (`68ea56f`).
