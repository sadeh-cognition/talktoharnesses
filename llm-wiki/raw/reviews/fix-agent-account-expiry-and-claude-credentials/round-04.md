# Strict Review — Round 04

- **Date:** 2026-12-29
- **Branch:** `fix/agent-account-expiry-and-claude-credentials`
- **Base:** `1b200c4d2e7d30395f1aa82bf660f112c0c297cd`
- **Reviewed HEAD:** `8b9167bffbfd3cf063bc5e43e365f13caf462b1f`
- **Agentbahn base:** `1d1293382ed9b4462baaad8368728af24b27a29d`
- **Agentbahn reviewed HEAD:** `38c42f5d5a7f03433b9ca5d91efb1cb31dd346dc`
- **Harness / Model:** Unrecorded in the supplied review context
- **Companion record:** Agentbahn holds the same round.
- **Feature / Requirement:** [Coding agent accounts](../../../wiki/requirements/sign-in-to-providers.md)
- **User Decision:** Strict Code Review run 545 used auto-approval and selected all nine findings.

## Findings and Decisions

### 1. The rule that Prime Agent cannot run on an API key alone exists only inside the vault, so status, source, remedies and docs contradict it
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:204-229,378-379`; `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:179-210,245-262`; `talktoharnesses:src/talktoharnesses/remote/sandbox.py:254-275,319-335`; `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:79-94`
- **Summary:** Host credential resolution treated Prime Agent's environment key as usable on its own and suggested it as a remedy for a rejected login.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Apply the existing standalone-key rule to host credential status, admission and sign-in availability. Seed the live workspace fixture with a Prime Agent login and document the no-file case.

### 2. The login classifier re-derives facts `login_entries` already guarantees, leaving a redundant field, property, pass and root-selection branch
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credential_expiry.py:80-106,118-162`; `talktoharnesses:src/talktoharnesses/gateway/credentials.py:367-370,409`
- **Summary:** The expiry record stored an ended flag even though a tokenless record can only come from an ended marker.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Use token presence to identify ended records. Classify entries in one traversal and retain per-entry roots for shared login files.

### 3. `credential_expired` was added to the turn-failure matcher although nothing emits it there
- **Location:** `talktoharnesses:tth-types/src/tth_types/turn_failures.py:125-137`
- **Summary:** The turn-failure matcher included a host-admission reason that the running gateway never emits.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Remove the unused pattern alternative and retain the gateway denial codes the runtime sends.

### 4. The expired-credential run error tells people to recreate a sandbox, a step Agentbahn does not offer and this failure does not need
- **Location:** `frontend/src/agentErrors.ts:277-285`; `frontend/src/agentErrors.test.ts:150-167`; `talktoharnesses:src/talktoharnesses/remote/isolated_sandbox.py:437-474`
- **Summary:** Run guidance for an expired host credential asked operators to recreate their sandbox before retrying.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Tell operators to renew the host credential and rerun the step.

### 5. The "Who signs in" rule denies a Sign out button that the page shows for a kept Agentbahn account
- **Location:** `llm-wiki/wiki/requirements/see-and-sign-in-coding-agent-accounts.md:46-54`; `frontend/src/components/settings/AgentAccountsSettings.tsx (`offersSignIn`, `offersSignOut`)`; `agentbahn/harness_accounts/services.py:341-342`
- **Summary:** The account requirement said a named login file hid both buttons, even while Agentbahn retained a login it could remove.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Document sign-in eligibility and retained-account sign-out as distinct rules.

### 6. The account page's Gap section still describes the old run-error guidance for all credential errors
- **Location:** `llm-wiki/wiki/requirements/see-and-sign-in-coding-agent-accounts.md:125-126,142-166`; `frontend/src/agentErrors.ts:277-285`; `frontend/src/agentErrors.test.ts:150-167`
- **Summary:** The account requirement grouped every credential error under the host sign-in guidance and omitted the expiry matcher and its test.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Document the expiry guidance and missing account-page link. Cite the matcher and its test.

### 7. The new pre-build expiry test repeats an existing parametrized test in a file of more than 1,600 lines
- **Location:** `talktoharnesses:tests/unit/remote/test_isolated_sandbox.py:730-752,1040-1073`
- **Summary:** Two tests exercised whether prerequisite failures stop preparation before image builds.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Cover missing and expired credentials and a missing gateway network in one table. Assert that both image builds and resource creation are skipped.

### 8. The credential guidance table repeats scenarios from the test above it and lists one row twice
- **Location:** `frontend/src/components/settings/agent_accounts_settings.test.tsx:119-166,185-190`
- **Summary:** The settings guidance table repeated cases from a separate test and omitted some of its badge and role assertions.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Assert the badge, detail and sign-in button in one table with the administrator and non-administrator cases.

### 9. Two parametrized tests in test_credentials.py repeat the same API-key takeover test
- **Location:** `talktoharnesses:tests/unit/gateway/test_credentials.py:47-114`
- **Summary:** Two tests exercised the same API-key takeover and handle retention rule with different harness input.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Combine all seven takeover cases into one table, including the Claude id-token-only case.
