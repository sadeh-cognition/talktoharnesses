# Strict Review — Round 03

- **Date:** 2026-12-28
- **Branch:** `fix/agent-account-expiry-and-claude-credentials`
- **Base:** `1d1293382ed9b4462baaad8368728af24b27a29d`
- **Reviewed HEAD:** `6d86d79214981361ff2a9f66a62c84a425d870f7`
- **TalkToHarnesses base:** `1b200c4d2e7d30395f1aa82bf660f112c0c297cd`
- **TalkToHarnesses reviewed HEAD:** `24461e5344c2bb3ad2c7c406576702425256a94e`
- **Harness / Model:** Unrecorded in the supplied review context
- **Companion record:** Agentbahn holds the same round.
- **Feature / Requirement:** [Sign in to Providers](../../../wiki/requirements/sign-in-to-providers.md)
- **User Decision:** Strict Code Review run 542 used auto-approval. It selected findings 1 through 11 and rejected finding 12.

## Findings and Decisions

### 1. `_virtual_login` applies a different API-key takeover rule to each outcome, so an expired Prime Agent login is replaced by a key Prime Agent cannot use
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:192-233,331-376,452-453; talktoharnesses:tests/unit/gateway/test_credentials.py:48-69`
- **Summary:** If an installation passes a key through for Prime Agent, status reports it as authenticated and the sandbox starts without the only file the CLI reads its key from. The `credential_expired` guidance is lost. Whether a kind can run on a key alone is a property of the kind, but it is encoded as a missing-entry flag that one of the two rejection branches ignores. A new kind or outcome can easily get the wrong rule.
- **Decision:** `fix`
- **Rationale:** Whether a kind can run on an API key without its login file is a per-kind policy that the vault already records. The branch's new `expired` exit ignores it, while the `missing` exit a few lines below honours it. For Prime Agent this contradicts a rule the repository states in a test, and a dead login is then reported and admitted as a usable API key. It is significant because it is a structural regression in the branch's core rule: one method applies different takeover policies to its rejected outcomes, and the wrong one hides `credential_expired`. The affected setup is not the default, since Prime Agent passes no key variable through unless the operator adds one. The fix still removes branches rather than adding them. It keeps the r1-finding-0 rule that ended and timestamp-expired logins are treated alike. The Codex `unsupported_login` result predates the branch and is not part of the reason for this grade.
- **Outcome:** Fixed in working tree. Apply one per-kind rule when a resolved login file has a missing or expired login. Cover Prime Agent refusals, supported API key takeover, and cleared Codex status.

### 2. The pre-build credential gate checks presence only, so an expired login fails only after the image build
- **Location:** `talktoharnesses:src/talktoharnesses/remote/isolated_sandbox.py:437-483; talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:179-221; talktoharnesses:tests/unit/remote/test_isolated_sandbox.py:730-752`
- **Summary:** A preparation can spend minutes building a base or policy-derived image and then refuse a login that the status endpoint already reported as expired. The fail-first step does not do what its docstring says. Maintainers have to know that `problem()` and `admit()` are different gates and that only the later one decides whether a credential is usable.
- **Decision:** `fix`
- **Rationale:** The step that is documented as failing before any image build for 'a kind without a usable credential' checks presence only, so an expired login is refused after the build. The shared admission operation added by this branch makes the gap easy to close and lets two presence rechecks go. It is minor because status and start still agree, nothing is started with a rejected login, and the delay matters only when an image has to be built. Unreadable files and files without a login already failed at this later point at the merge base.
- **Outcome:** Fixed in working tree. Use admission before building images and recheck credentials before creating sandbox resources. Exercise both checks through sandbox startup.

### 3. Login handles are written into live vault state and then undone by two nested save-and-restore layers
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:288-324,355-376,391-454`
- **Summary:** This code decides which real secrets a sandbox handle can reach. To check that a rejected login leaves no usable handle, a reader must follow three reassignments of one instance field across three methods and distinguish the raise path from the API-key path. Any new early return after `_virtualize` must also remember to restore the map.
- **Decision:** `fix`
- **Rationale:** Reading a login writes its handles into the live map, so one read needs two save-and-restore layers: one for raises and one for the API-key path. Building the map locally and assigning it once removes both. This does not reverse r2-finding-1: the single validation traversal and the named expiry rules stay, and only the way rejected handles are discarded changes. It is minor because the outer rollback predates the branch, the inner one is a copy and an assignment in one method, and tests cover both paths.
- **Outcome:** Fixed in working tree. Build handles in local maps and publish them after a successful read. Refresh still updates the live map.

### 4. The `credential_expired` matcher never sees an expired-login failure, so one cause gets three different explanations
- **Location:** `frontend/src/agentErrors.ts:125-141; frontend/src/agentErrors.test.ts:150-163; agentbahn/harness_turn_phases.py:251-253; agentbahn/talktoharnesses.py:414-417; talktoharnesses:tth-types/src/tth_types/public_messages.py:234-284`
- **Summary:** The new alternative suggests that expired logins are handled, but real failures bypass it. The explanation depends on incidental wording in the runtime's remedy text. For a configured file, a session failure sends the operator to check the runtime instead of renewing the login. Rewording the runtime message can silently change the classification again.
- **Decision:** `fix`
- **Rationale:** The branch adds `credential_expired` to the matcher, but the runtime sends that reason only in error details, never in the text Agentbahn matches. Real expired-login failures are therefore explained by unrelated rules or not at all, and the result depends on the wording of the remedy. It is minor because the raw message still reaches the user, no structure depends on it, and `credential_missing` already had the same gap before the branch. The edit gives the impression that the case is handled, so it should either work or be removed.
- **Outcome:** Fixed in working tree. Recognize runtime expiry messages before provider authentication failures. Test all three login sources and the fixed message with both error prefixes.

### 5. Sign-in guidance is split between the source switch, source checks after it and `detail()`, and some combined sentences are wrong
- **Location:** `frontend/src/components/settings/AgentAccountsSettings.tsx:55-92,117-131`
- **Summary:** The exhaustive switch does not protect the complete sentence. A new source fails type checking in `serverGuidance()` but silently receives the generic wrapper in `howToSignIn()` and the "A login is there" lead in `detail()`. Checking one message means combining four functions, and the unsupported app-login case already gives incomplete advice.
- **Decision:** `fix`
- **Rationale:** The exhaustive switch added for r2-finding-4 returns only a clause. `howToSignIn()` tests the source twice more to fit a sentence around it, and `detail()` adds a lead that ignores the source. Some combined sentences are wrong, and one reachable state gets incomplete advice. This completes r2-finding-4 rather than reversing it. It is minor because the code is confined to one component, the clause for each source is right, and the wrong parts are wording in uncommon states.
- **Outcome:** Fixed in working tree. Return complete sign-in remedies by source. Explain rejected API keys and the administrator action for a managed login that blocks use of the server key.

### 6. `CredentialAdmissionError` accepts contradictory reason and source pairs, and `admit()` still guards states that cannot occur
- **Location:** `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:128-147,207-265; talktoharnesses:src/talktoharnesses/remote/credential_status.py:62-76`
- **Summary:** The rule that an expired or unsupported credential always has a source, and a missing one never does, exists only by convention across several call sites. A caller that omits the defaulted argument type-checks, reports an expired login as signed out, and loses the source-specific remedy. Readers must also work out which `resolved` branches in `admit()` are real.
- **Decision:** `fix`
- **Rationale:** The typed error from r2-finding-2 still accepts an expired credential without a source, which `_status` would report as signed out. The guard for a state that cannot occur has moved into `admit()` instead of disappearing, although removing it was one of that finding's checks. It is minor because every current call passes a correct pair and the code involved is about 20 lines.
- **Outcome:** Fixed in working tree. Type each admission reason together with its allowed source. Give unroutable API keys an explicit exception handler.

### 7. An optional kind is still blocked by a login file that holds no login, and neither the status nor the docs say so
- **Location:** `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:179-240; talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:51-53,77-82; talktoharnesses:llm-wiki/wiki/requirements/project-sandbox-policies.md:97-101; talktoharnesses:deploy/README.md:175-183`
- **Summary:** For Claude and Prime Agent, the documented fields cannot distinguish an optional kind that starts from one that every preparation refuses. Agentbahn's settings page shows both as "No account" and says "Runs without an account". An operator who made the kind optional is not told that the leftover file must be removed. The Claude case needs only a file in which Claude Code keeps MCP server logins.
- **Decision:** `fix`
- **Rationale:** The pages rewritten for r2-finding-6 name an expired login as the present file that blocks an optional kind, but a file that holds no login, or an unsupported one, blocks it too. An operator who follows them gets no hint that the leftover file has to go. It is minor because status and start agree and the refusal itself predates the branch. For the same reason I accept the documentation remedy and not the behavior change: letting an optional kind start past such a file is a product decision outside this branch.
- **Outcome:** Fixed in working tree. Document which resolved files block optional kinds and cover an MCP-only Claude file.

### 8. `_credential_message` now interleaves reason and source across five `expired` tests
- **Location:** `talktoharnesses:tth-types/src/tth_types/public_messages.py:234-285`
- **Summary:** To see what an expired host login says, a reader must follow a negated condition inside an `else` that also serves a different reason. A new source or reason has to be placed correctly among nested tests, and a mistake gives an operator the wrong remedy, which is the defect r2-finding-3 fixed.
- **Decision:** `fix`
- **Rationale:** The function now decides on reason and source together through five tests of `expired`, including a negated guard inside an `else` that also serves missing credentials. Branching on the reason once and on the source once would make each message readable in one place. It is minor because the function is about 50 lines, its output is correct for every source, and tests cover it.
- **Outcome:** Fixed in working tree. Select missing or expired wording once, with a source-specific remedy for expiry. Verify the fixed message for unsafe paths and unknown sources.

### 9. The `source` entry says a valid API key takes precedence over a login, but an unsupported login file overrides the key
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:43-47,75-77; talktoharnesses:src/talktoharnesses/gateway/credentials.py (`CredentialVault._virtual_login`); talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py (`HostCredentials.admit`)`
- **Summary:** An operator with an unsupported or corrupt login file would conclude from the page that setting an API key fixes the kind, yet preparation still fails. A client author would not expect a login source and `unsupported_login` while a valid key is configured.
- **Decision:** `fix`
- **Rationale:** The branch rewrote the `source` entry to say without qualification that a valid API key takes precedence over a login. The code reports and refuses an unsupported login file even when a valid key is set, and the Local expiry section limits takeover to ended or expired logins. An operator could therefore set a key and see no change. It is minor because only one sentence of prose is wrong and the behavior is deliberate and tested.
- **Outcome:** Fixed in working tree. Document how an unreadable or unsupported login file blocks preparation even with a valid key.

### 10. The credential guidance test re-derives the component's branches and misses reachable `can_sign_in` cases
- **Location:** `frontend/src/components/settings/agent_accounts_settings.test.tsx:153-199`
- **Summary:** A reader must run the conditionals mentally to learn what a row expects, and a wrong rule copied into both the component and the test would pass. Fragment matching let the "A login is there" lead for a rejected API key through. The untested app-login combination is the one with incomplete advice.
- **Decision:** `fix`
- **Rationale:** The table added for r2-finding-4 lists only a fragment per row, and the body works out the rest with conditionals that repeat the component's own decisions. The derived `canSignIn` also leaves out two combinations the runtime reports, and one of them is the case with incomplete advice in r3-finding-4. It is minor because this is test structure, and the existing rows do check the main remedy for each source.
- **Outcome:** Fixed in working tree. Use explicit guidance rows that assert the complete detail and sign-in button.

### 11. The Django route test repeats admission coverage and does not exercise the agreement it appears to prove
- **Location:** `talktoharnesses:tests/unit/django/test_provider_login_api.py:63-117; talktoharnesses:tests/unit/remote/test_credential_status.py:241-271`
- **Summary:** A route and authorization test now depends on vault, sandbox configuration and expiry details, so an admission change can break it for reasons unrelated to HTTP. It suggests end-to-end coverage of status and start agreement, but no HTTP request triggers admission. The same sentence has to be updated in four test modules when the wording changes.
- **Decision:** `fix`
- **Rationale:** The route test now builds a real expired login, a sandbox configuration and an admission error, but the HTTP request only returns statuses the test computed itself. The agreement it checks is already asserted at the layer that owns it, so the extra setup ties an authorization and serialization test to vault details. Removing it does not reverse r2-finding-3: the requirement that both places give the same message stays covered in test_credential_status.py. It is minor because this is test duplication only.
- **Outcome:** Fixed in working tree. Keep the route test focused on authorization and serialization. Retain the admission agreement tests at the credential boundary.

### 12. The recorded verification commits predate the shared expiry behavior the pages describe
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:13; talktoharnesses:llm-wiki/wiki/requirements/project-sandbox-policies.md:12; llm-wiki/wiki/requirements/see-and-sign-in-coding-agent-accounts.md:18`
- **Summary:** A maintainer who checks out the recorded commit to verify a page finds code that contradicts it: status and start disagree there, and expired logins lose their source. The metadata points to the state that round 1 rejected.
- **Decision:** `skip`
- **Rationale:** The recorded commits follow the wiki's own contract, under which `verified_against_commit` names the inspected baseline and not the commit that contains the described behavior. The sign-in and account pages also say so in their text. The pages describe the current code and name the files and tests that implement it, so nobody is led to a wrong implementation. The proposed hashes would become baselines from before the next fix as soon as this round's changes are committed. That makes this a metadata refresh, not a maintainability defect. The hashes can be updated in passing when the pages are next edited.
- **Outcome:** Unchanged
