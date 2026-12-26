# Strict Review — Round 08

- **Date:** 2026-12-26
- **Branch:** `fix/actionable-runtime-probe-errors`
- **Base:** `master`
- **Reviewed HEAD:** `414b34cce41a79ead2216e885dbeee9b41fd2443`
- **Harness / Model:** Claude Code, claude-opus-5-6
- **Feature / Requirement:** Actionable runtime probe errors
- **User Decision:** fix all and commit

The round covers this branch in agentbahn and talktoharnesses together; agentbahn
holds the same record. All findings are in talktoharnesses.

## Findings and Decisions

### 1. The effort rule lives in nine hand-kept copies, and the proxy's is not checked
- **Location:** talktoharnesses `src/talktoharnesses/providers/effort.py:L18-L86`, `tth-*/src/*/shared/effort.py`, `llm-wiki/wiki/operations/development-guidelines.md:L49-L53`, `llm-wiki/wiki/decisions/split-services.md:L49-L54`
- **Summary:** The proxy and eight splits hold the same logic, and the drift check compares only the splits; round 07's finding 2 was such a drift. The "only exception" sentence round 07 added is also wrong, as the splits already run other logic from `tth-types`.
- **Decision:** `fix`
- **Rationale:** Selected for fix. This reverses the part of round 07's finding 3 that kept this rule out of `tth-types`.
- **Outcome:** `tth_types/offered_settings.py` holds the rule for efforts, service tiers and model ids; the proxy's module and the eight split copies are gone. Both wiki pages now name all the logic `tth-types` holds. talktoharnesses `e9555aa7d8cca5c9cfbeb4c38671c4a33e26ef68`.

### 2. A harness is identified by a loose string, and one kind has two names
- **Location:** talktoharnesses `tth-types/src/tth_types/errors.py:L71-L88`, `tth-types/src/tth_types/public_messages.py:L86-L87,L285-L288`, `tth-*/src/*/shared/compatibility.py:L156-L200`, `shared/sdk.py` of codex and claude
- **Summary:** `incompatible` took any string, `tth-harness` sent two different ones, executable errors used another details key, and users saw raw values such as "prime_agent".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `incompatible` and the splits' compatibility and SDK helpers take a `HarnessKind`, sent as `details.kind` like the other errors. One name table serves every message that names a harness, missing-credential messages included. talktoharnesses `e9555aa7d8cca5c9cfbeb4c38671c4a33e26ef68`.

### 3. OpenCode was missed when "model needs a provider" got its own message
- **Location:** talktoharnesses `tth-opencode/src/tth_opencode/harness/adapter.py:L90-L106`, `tth-opencode/src/tth_opencode/harness/probe.py:L218-L222`
- **Summary:** A turn on a model without a provider, and an empty agent list, still read "provider incompatible".
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both are explained, with `model_without_provider` and `agent_discovery_failed`. talktoharnesses `e9555aa7d8cca5c9cfbeb4c38671c4a33e26ef68`.

### 4. Codex's per-turn tier check rebuilds `require_offered` by hand
- **Location:** talktoharnesses `tth-codex/src/tth_codex/harness/adapter.py:L456-L466,L512-L527`
- **Summary:** A true/false/none helper decided the refusal, and the tiers were then looked up again with a fallback for a case that cannot occur.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** `_listed_tiers` serves the turn check, which calls `require_offered`, and the resume; `_offers_tier` is gone. talktoharnesses `e9555aa7d8cca5c9cfbeb4c38671c4a33e26ef68`.
