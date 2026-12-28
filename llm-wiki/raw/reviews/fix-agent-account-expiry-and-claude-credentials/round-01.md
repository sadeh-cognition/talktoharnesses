# Strict Review — Round 01

- **Date:** 2026-12-28
- **Branch:** `fix/agent-account-expiry-and-claude-credentials`
- **Base:** `1b200c4d2e7d30395f1aa82bf660f112c0c297cd`
- **Reviewed HEAD:** `cacdccf56f18743337956a88e6d252af9248ab0b`
- **Agentbahn base:** `1d1293382ed9b4462baaad8368728af24b27a29d`
- **Agentbahn reviewed HEAD:** `2cb62bbd4299191d10b77e5ceb19df84d8d17dd0`
- **Companion record:** Agentbahn holds the same round.
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Sign in to providers](../../../wiki/requirements/sign-in-to-providers.md)
- **User Decision:** Strict Code Review run 530 used auto-approval. It selected all 11 accepted findings and rejected finding 11.

## Findings and Decisions

### 1. Status reporting and sandbox start apply different expiry policies to the same login file
- **Location:** `talktoharnesses:src/talktoharnesses/remote/credential_status.py:86-99,144-159` and `talktoharnesses:src/talktoharnesses/remote/isolated_sandbox.py:491-507` and `talktoharnesses:src/talktoharnesses/gateway/credentials.py:542-608`
- **Summary:** The status endpoint no longer predicts what a sandbox preparation will do. Users can be told a login has expired while a start is accepted and may later fail with an opaque provider authentication error. Callers must know that a successful snapshot does not mean an unexpired login, and must reproduce the API-key rule themselves. The two file reads can also see different contents if the host CLI rewrites the file between them.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Status and sandbox preparation call the same host admission operation. The gateway keeps its per-request read. Fixed in working tree.

### 2. Modelling an expired login as `signed_out` drops its source, so the UI can name the wrong login file
- **Location:** `agentbahn/harness_accounts/schemas.py:11-15,35-40` and `frontend/src/components/settings/AgentAccountsSettings.tsx:86-97` and `talktoharnesses:src/talktoharnesses/remote/credential_status.py`
- **Summary:** An operator whose configured login file has expired is told to create a different file, which the runtime will not read while the configured one is set. Even for a default login the wording is wrong, because the expired file already exists. The state also mixes "no login" with "a login that no longer works", so clients must inspect `reason` to tell them apart.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Expired credentials retain their source in runtime and Agentbahn responses. Settings names the file that the server uses. Fixed in working tree.

### 3. Expiry evaluation repeatedly rescans untyped dicts instead of normalizing one login record
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:134-151,311-397`
- **Summary:** The rule is short: a login is dead when it has ended with no tokens, or when its access is unusable and it cannot be refreshed. Readers must reconstruct that from about 60 lines of scans and partly repeated conditions. Each new field spelling or rule adds another key set, scan and branch, and the copies of the ended-login rule can drift apart.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Local login fields are normalized into typed records and classified using one expiry rule. Fixed in working tree.

### 4. `refreshed()` gains a nested expiry-update matrix with repeated unit conversion and its own field definitions
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:146-147,279-297,728-769`
- **Summary:** A method that already handles token mapping, rejection and persistence now also contains a unit-conversion state machine. Because reader and writer define expiry fields separately, a numeric `expiry` or `expiration` is trusted when checking expiry but left stale after a refresh. The one-directional conversion can also store a deadline in the wrong unit.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Refresh response deadlines are normalized once. Writes use the reader's field definitions and preserve native units. Fixed in working tree.

### 5. `_snapshot()` infers a missing login from a handle-count change and repeats the fallback policy of `_own_entries`
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:481-511,545-563`
- **Summary:** Whether a file holds the kind's login is decided in two places: once by entry presence and once by the mutation count of a map that also holds API-key handles. Changes to fallback policy or wording must be made twice, and a method that used to compose selection and virtualization now carries nested shared-file special cases.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Selected entries determine login presence before virtualization, with one fallback and validation of cleared entries. Fixed in working tree.

### 6. Credential reasons are passed as bare `str` and rebuilt by a string ladder that defaults to `credential_missing`
- **Location:** `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:182-209` and `talktoharnesses:src/talktoharnesses/remote/credential_status.py:205-211`
- **Summary:** The type checker cannot catch a misspelled reason or one missing from the ladder. Either would reach clients as a missing credential, with a message built from the real reason that contradicts the `reason` field. Every new reason needs an edit in a function that performs no real mapping.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Credential problem construction uses the shared reason type. Status passes the reason through schema validation. Fixed in working tree.

### 7. The settings UI scatters `credential_expired` checks and duplicates the sign-in guidance policy
- **Location:** `frontend/src/components/settings/AgentAccountsSettings.tsx:24-29,51-56,86-97,168,179-180`
- **Summary:** Nothing makes the badge, the sentence and the button agree, and the `unusable` row already shows them disagreeing. Changes to `can_sign_in` handling, administrator wording or server instructions must be made twice, and each new reason means updating several unrelated conditionals.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One row presentation determines the badge and action wording, and one helper chooses sign-in guidance. Fixed in working tree.

### 8. Expiry becomes a separate subsystem inside an 861-line credentials.py
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:134-151,279-397,596-608,728-769`
- **Summary:** A security-sensitive module whose core job is keeping real tokens out of sandboxes now also owns timestamp parsing and login-lifetime policy. The expiry rules are hard to review or test apart from the vault, and the file is approaching the 1,000-line limit.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** A focused expiry module owns deadline handling and shares the JWT payload parser with the vault. Fixed in working tree.

### 9. Expiry tests push test_sandbox_policy.py from 940 to 1,108 lines
- **Location:** `talktoharnesses:tests/unit/gateway/test_sandbox_policy.py:441-681`
- **Summary:** The file crosses the 1,000-line limit with no structural reason, and credential-lifetime behaviour is hidden in a sandbox-policy suite. The first failing scenario hides the rest, and a failure in the MCP-isolation test may have nothing to do with MCP isolation.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Moved expiry scenarios into the credential suite and parametrized the cases independently. Fixed in working tree.

### 10. Remote-layer tests repeat the vault's timestamp matrix but never check that status and start agree
- **Location:** `talktoharnesses:tests/unit/remote/test_credential_status.py:155-243` and `talktoharnesses:tests/unit/remote/test_isolated_sandbox.py:828-848`
- **Summary:** The timestamp rules are tested at two layers while the cross-layer contract goes unchecked, so the disagreement between status and start passes the suite. The start case is also hard to find under an unrelated test name.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One parametrized test compares status with real sandbox start logic before Docker network operations. Fixed in working tree.

### 11. `_credential_message` re-tests `credential_expired` at each step instead of using per-reason wording
- **Location:** `talktoharnesses:tth-types/src/tth_types/public_messages.py:231-276`
- **Summary:** The wording for one reason is spread over three conditionals in a function that is mostly validation. A further reason would add a branch at each point, and missing one would silently produce the missing-credentials text for a different problem.
- **Decision:** `skip`
- **Rationale:** Validation found that the existing wording handles the two reasons directly and rejected additional indirection.
- **Outcome:** Unchanged

### 12. Requirement and deployment docs in both repositories still describe the contract without expiry
- **Location:** `llm-wiki/wiki/requirements/see-and-sign-in-coding-agent-accounts.md:37-51,78-83` and `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:40-51` and `talktoharnesses:deploy/README.md:163-172` and `talktoharnesses:llm-wiki/wiki/requirements/project-sandbox-policies.md:87-93`
- **Summary:** AGENTS.md directs contributors to these pages before they change an area. They now omit a public reason value that clients must handle and hide the difference between status and start, so later work can be built against a wrong contract or treat the expired state as unintended.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Updated the two requirements vaults and the deployment README with the shared expiry policy and account states. Fixed in working tree.
