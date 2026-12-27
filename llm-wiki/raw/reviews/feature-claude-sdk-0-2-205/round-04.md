# Strict Review — Round 04

- **Date:** 2026-12-26
- **Branch:** `feature/claude-sdk-0-2-205`
- **Base:** `master` (`435f786`)
- **Reviewed HEAD:** `23056eb`
- **Harness / Model:** Claude Code / Claude Opus 5.6
- **Feature / Requirement:** Claude Code SDK bump to 0.2.205 (CLI 2.1.358)
- **User Decision:** "fix all and commit"

## Findings and Decisions

### 1. `never_ran` is a special case a simpler rule replaces, and its comment is wrong
- **Location:** `tth-claude/src/tth_claude/harness/lifecycle.py:L330-L338`, `tth-claude/src/tth_claude/harness/schemas.py:L142-L150`
- **Summary:** A turn left with no message and no held result failed only if the last report was `discarded` or `refused`, since "any other end comes with a result". CLI 2.1.358 also reports `cancelled` with no result (a prompt withdrawn before it starts), so the outcome depended on which report came last. No path the adapter takes today reaches it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Removed `never_ran`; a turn whose messages have all ended with no held result fails with `provider_error` whatever the last state, with tests for each order. Corrected the wiki. The live gate passed on the final code (`a683047`).

### 2. The published compatibility rule contradicts Claude's exact pair
- **Location:** `scripts/render_supported.py:L97-L98`, `SUPPORTED_HARNESSES.md:L10-L11`, `llm-wiki/wiki/capabilities/floor-and-probe-compatibility.md:L18-L22`, `llm-wiki/wiki/decisions/floor-and-probe-compatibility.md:L18`
- **Summary:** They say every harness accepts identities newer than its floor, while Claude Code (since round 03) and Codex accept only the exact pair of SDK and runtime.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The generated introduction and both wiki pages now except Claude Code and Codex, which accept only their exact pair; ADR 0007 is unchanged as a historical record (`a683047`).
