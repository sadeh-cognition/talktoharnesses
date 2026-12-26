# Strict Review — Round 05

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `a14dd0ab63655f3c3791b1a5521581f952f8a21c`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. A refused effort or service tier blames the harness when the model is the limit
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py` (`unsupported_setting`), `tth-*/src/*/shared/effort.py:L36`, `src/talktoharnesses/providers/effort.py:L70,L86`, `tth-codex/src/tth_codex/harness/adapter.py:L459`
- **Summary:** The checks use what the selected model offers, but the message said the harness does not offer the value; Codex's refusal of a turn on a model without the tier had no reason at all.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `unsupported_setting` takes the selected model, and the message names it and suggests another; the Codex turn refusal uses it. talktoharnesses `558f564d6fbfe24391457371c3b13930f942ec08`.

### 2. Every "incompatible" error is built by hand
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py`, `shared/{compatibility,sdk,cli_command}.py`, `harness/probe.py` of codex, claude, cursor, grok, opencode and prime-agent, `harness/control.py` of grok and antigravity
- **Summary:** The same code, `reason` and `harness` were assembled in every place, and the sign-in errors left the harness out.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One constructor, `incompatible`, makes every explained `provider_incompatible`; Claude's `_discovery_failed` is gone, and a failed sign-in names its harness. talktoharnesses `558f564d6fbfe24391457371c3b13930f942ec08`.

### 3. `config_unreadable` has wording that no client can be shown
- **Location:** talktoharnesses `tth-types/src/tth_types/enums.py:L277`, `public_messages.py:L343`, `tth-opencode/src/tth_opencode/harness/probe.py:L151-L164`
- **Summary:** The only caller catches the error and falls back to the catalog's names. The wording came with round 04's fix for its finding 5.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The reason and its wording are deleted; `run_cli` takes `None` from a caller that does without the output. talktoharnesses `558f564d6fbfe24391457371c3b13930f942ec08`.

### 4. The SDK probes do not explain an unreadable version
- **Location:** talktoharnesses `tth-claude/src/tth_claude/harness/probe.py:L81-L103`, `tth-codex/src/tth_codex/harness/probe.py:L93-L98`
- **Summary:** A missing `__version__` or bundled CLI version still read "provider incompatible".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** All three raise `version_unreadable`, whose wording now fits a CLI and an SDK. talktoharnesses `558f564d6fbfe24391457371c3b13930f942ec08`.

### 5. `HarnessSetting` uses display text as a wire value
- **Location:** talktoharnesses `tth-types/src/tth_types/enums.py:L283-L289`
- **Summary:** `"service tier"` is sent from split to proxy, so rewording the message would change the wire value.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The value is `service_tier`, the configuration's field name, and the message turns it into words. talktoharnesses `558f564d6fbfe24391457371c3b13930f942ec08`.
