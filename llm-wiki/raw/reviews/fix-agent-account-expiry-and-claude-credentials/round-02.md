# Strict Review — Round 02

- **Date:** 2026-12-28
- **Branch:** `fix/agent-account-expiry-and-claude-credentials`
- **Base:** `1b200c4d2e7d30395f1aa82bf660f112c0c297cd`
- **Reviewed HEAD:** `44646e7696a9181f1248f6b29f1524a263d161b4`
- **Agentbahn base:** `1d1293382ed9b4462baaad8368728af24b27a29d`
- **Agentbahn reviewed HEAD:** `fc44cdc36c41487bf56425182290e406665c9278`
- **Companion record:** Agentbahn holds the same round.
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Sign in to providers](../../../wiki/requirements/sign-in-to-providers.md)
- **User Decision:** Strict Code Review run 537 used auto-approval. It selected all 11 accepted findings and rejected finding 8.

## Findings and Decisions

### 1. `login_entries` treats wrappers as logins when a token-named field is null or holds an object, so expiry is skipped
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credential_expiry.py:105-157`; `talktoharnesses:tests/unit/gateway/test_credentials.py:88-133`
- **Summary:** Admission depends on incidental sibling fields. Antigravity's documented layout never gets timestamp classification, and a null API-key field turns it off for Codex. Status and sandbox start agree, but both can report a dead login as usable. The overlapping `is_entry`, `has_secret` and token flags hide this, because a record with no information counts as a live login and defeats the `all(...)` expiry check.
- **Decision:** `fix`
- **Rationale:** `login_entries` decides that a level is a login from its key names alone, so a null or object-valued token field hides the real login beneath it. The record it yields holds no information but counts as live, which defeats the `all(...)` expiry check. This is significant because it breaks the branch's core rule: whether a dead login is admitted depends on incidental sibling fields, and one of the affected layouts is the Antigravity layout the repository's own tests use. Logins that still hold a refresh token with no recorded refresh deadline are usable either way, so the failure affects access-only and ended logins. The fix also removes state instead of adding it.
- **Outcome:** Fixed in working tree. Normalize only levels holding a token or ended marker. Cover nested Antigravity, null Codex keys, and cleared providers.

### 2. `admission_time` and `validate_only` are hidden modes that overload `_select_login` and `_virtualize`
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credentials.py:311-342,372-396,410-443`
- **Summary:** No signature shows that `None` separates a running gateway, which must not apply timestamp cutoffs, from a preparation, which must. Readers have to trace four methods to learn this. A recursive method on the secret-handling path has two behaviours, and `_select_login` combines selection, validation, expiry policy and fallback, so each new outcome adds another condition to the same block.
- **Decision:** `fix`
- **Rationale:** The most important policy difference in the vault, that a running gateway ignores timestamps while a preparation applies them, is expressed only as `None` versus a float passed through three private methods. `_select_login` also mixes selection, field validation, expiry policy, API-key fallback and error choice. It runs a second recursive traversal only for its exceptions and needs an assert to recover an invariant. This is significant because it is an obvious missed simplification with optional-mode churn in the code that keeps real tokens out of sandboxes, and the r1 fixes introduced it. One part of the suggested remedy needs care: the rollback in `_read_snapshot` covers only raises, not the branch where an API key takes over.
- **Outcome:** Fixed in working tree. Select expiry rules explicitly, validate during virtualization, and discard rejected login handles on fallback.

### 3. `_status` rebuilds a typed admission outcome from untyped `DomainError.details` through nested branches
- **Location:** `talktoharnesses:src/talktoharnesses/remote/credential_status.py:60-81`; `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:128-137,189-246`
- **Summary:** A new or edited admission error without the expected keys would type-check, then raise `KeyError` in `_status` and fail the whole credential list, not one kind. The unreachable guards suggest states that cannot occur, and each new failure reason requires working out which branch supplies its source.
- **Decision:** `fix`
- **Rationale:** `HostCredentials.admit()` knows the reason and source when it fails, but passes them through an untyped dict, and `_status` reassembles them with branches and guards for states that cannot occur. The merge base used typed outcomes here, so some type safety was lost. It is minor because the function is about 25 lines, every current error carries the expected keys, and tests cover each outcome. This does not undo r1-finding-5, which removed the silent default: a typed attribute keeps that gain and makes it checkable.
- **Outcome:** Fixed in working tree. Carry typed reason and source from admission to status.

### 4. The runtime's expired-login message ignores the login source and recommends a fix that cannot work
- **Location:** `talktoharnesses:src/talktoharnesses/remote/sandbox_auth.py:219-246`; `talktoharnesses:tth-types/src/tth_types/public_messages.py:234-276`; `talktoharnesses:tth-types/tests/test_public_messages.py`
- **Summary:** An operator can follow the first suggested fix exactly and get the same failure, because configured and managed logins take precedence over the `$HOME` login. The wrong advice appears in both `GET /credentials` and failed sandbox starts. For configured files, it also disagrees with Agentbahn's settings page.
- **Decision:** `fix`
- **Rationale:** The message for an expired login always names the default login under `$HOME`, although a configured file or a managed login takes precedence over it. The first fix it offers therefore cannot work for those two sources. r1-finding-1 corrected this only on the settings page, so the runtime message is still wrong. It is minor because the defect is in guidance text, the other listed fixes can work, and no structure depends on it. It differs from the rejected r1-finding-10, which asked for a wording table by reason without showing a wrong message.
- **Outcome:** Fixed in working tree. Render expired-login remedies for configured, managed, and default host logins.

### 5. The settings page gives server remedies that do not match the account's credential source
- **Location:** `frontend/src/components/settings/AgentAccountsSettings.tsx:55-75,100-109`; `frontend/src/components/settings/agent_accounts_settings.test.tsx:119-149`
- **Summary:** An operator can follow the page exactly, press Check again, and see the same "Session expired" or "Login not usable" badge. The API keeps `source` for unusable accounts so that the page can name the right credential, but the UI uses it for only one of four sources. The new test locks in the wrong instruction for app logins.
- **Decision:** `fix`
- **Rationale:** The API now keeps the source of an unusable account so the page can name the right credential, but the server guidance uses it only for `configured_file`. For an app login, updating the `$HOME` file has no effect. For an unsupported login, setting an API key has no effect either. It is minor because the wrong text is confined to one helper, and an administrator is offered the working fix first ('Sign in again here') for an app login. The remedy extends the accepted r1-finding-1 fix to the remaining sources.
- **Outcome:** Fixed in working tree. Use the account source and reason to select settings guidance.

### 6. The expiry module and the vault keep separate definitions of a token and of holding a login
- **Location:** `talktoharnesses:src/talktoharnesses/gateway/credential_expiry.py:13-16,105-157`; `talktoharnesses:src/talktoharnesses/gateway/credentials.py:45-62,372-385`
- **Summary:** The pure expiry module depends on vault vocabulary through a parameter that never varies, and callers must combine two overlapping notions of token presence. A token spelling added only to `_SECRET_KEYS` would be virtualized as a credential but invisible to expiry, so a login with a lapsed refresh token and a still-valid access token under that name would be classified as expired.
- **Decision:** `fix`
- **Rationale:** The token names are listed by hand in two modules, although the expiry field names are already shared, and `login_entries` takes a parameter that never varies in order to return a second notion of holding a login. Sharing the names and moving token presence onto the record removes the parameter and the tuple. It is minor because the two lists agree today for every access and refresh name, and the only difference found is an unusual id-token-only entry. The claim that a future spelling would be misclassified is a risk, not a current defect.
- **Outcome:** Fixed in working tree. Share access and refresh token names. An ID token alone cannot establish a Claude login.

### 7. Docs for optional kinds omit that a present but expired login blocks the start
- **Location:** `talktoharnesses:deploy/README.md:175-181`; `talktoharnesses:llm-wiki/wiki/requirements/project-sandbox-policies.md:97-102`; `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:51-52,63-77`
- **Summary:** An operator with an old OpenCode login sees every start fail while the documentation says no login is needed, and the remedy of removing the stale login is not documented. Clients and maintainers who trust `required: false` or `credentialed_kinds` as described will treat a blocked kind as startable.
- **Decision:** `fix`
- **Rationale:** The branch adds a new way for an optional kind to fail to start, an expired login that is present, while the pages it edited still say such kinds start without a credential and name a missing configured file as the only exception. An operator with an old OpenCode login gets no hint that removing it is a fix. It is minor because the behavior is consistent between status and start, and only prose is wrong. r1-finding-11 added the expiry policy to these pages but did not cover its interaction with optional kinds.
- **Outcome:** Fixed in working tree. Document optional credentials and the narrower credential presence check.

### 8. `presentation()` returns flags the account already carries and threads them through three helpers
- **Location:** `frontend/src/components/settings/AgentAccountsSettings.tsx:23-43,55-82,100-101,176-192`
- **Summary:** Badge styling and sentence wording are coupled through an inferred return type. Readers must trace flags through three signatures to learn that they restate `source` and `reason`, and the adjacent boolean arguments can be swapped without a type error.
- **Decision:** `skip`
- **Rationale:** This asks to undo the shape that the accepted r1-finding-6 prescribed: a presentation function that returns `{ label, tone, signInAgain }`, with the 'again' wording passed to `howToSignIn()`. The finding neither names that decision nor shows a new defect. The flags are computed once, and the badge, sentence and button agree, which was the purpose of the earlier fix. That `signInAgain` can also be derived from `source` is a preference for another design, not new evidence. The one part with a user-visible effect, choosing the server guidance by `account.source`, is covered by r2-finding-4, whose switch also removes the redundant condition in `onTheServer()`.
- **Outcome:** Unchanged

### 9. The status/start agreement test hides a simple contract behind scenario strings, global patches and two test bodies
- **Location:** `talktoharnesses:tests/unit/remote/test_credential_status.py:166-255`; `talktoharnesses:tests/unit/remote/test_isolated_sandbox.py:714-727`
- **Summary:** A reader must combine three parameters, a lookup table and two branches to see the expected result of one case. The test depends on the vault using `Path.read_text` and on `networks.get` being the first Docker call after admission, so harmless refactors can break it for reasons unrelated to admission.
- **Decision:** `fix`
- **Rationale:** The agreement test proves a useful contract, but its setup hides it: a scenario name is looked up in a table inside the body, a flag selects one of two assertion blocks, and success is detected through an exception from a mocked Docker call. Status and start now share `HostCredentials.admit()`, so most cases can be checked there directly, with one test showing that a preparation uses it. It is minor because this is test structure only and the current coverage is real. The remedy keeps what r1-finding-9 asked for: a small table that checks status and the shared start-side admission together.
- **Outcome:** Fixed in working tree. Exercise the shared admission policy directly and verify the sandbox wiring separately.

### 10. Both public state docstrings lost the "or" that separates the two no-login cases
- **Location:** `agentbahn/harness_accounts/schemas.py:12-15`; `talktoharnesses:tth-types/src/tth_types/credentials.py:42-43`
- **Summary:** These docstrings define the state contract in both repositories, including for users of the published tth-types package. As written, two causes that clients handle differently read as one condition or an unfinished sentence.
- **Decision:** `fix`
- **Rationale:** The branch removed the conjunction that separated two different causes in the docstrings that define these states. As written, both sentences are broken and read as one condition, although clients receive separate reasons for the two cases. It is minor because it is a one-word correction with no effect on behavior, but it is a regression in a published contract and not a style preference.
- **Outcome:** Fixed in working tree. Restore the conjunction in both public state docstrings.

### 11. Requirement pages marked as verified still misstate the sign-in contract, policy owners and pin
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/sign-in-to-providers.md:54-56,63-77,114,203-226`; `llm-wiki/wiki/requirements/see-and-sign-in-coding-agent-accounts.md:127-129`; `pyproject.toml:20-21`
- **Summary:** Client authors would not expect the `invalid_state` refusal for a kind running on an API key. Maintainers who start from the policy page are sent to the status mapper instead of the shared admission rule, which invites a status-only change. The account page reports an outstanding pin move that is not needed.
- **Decision:** `fix`
- **Rationale:** All three statements are wrong or incomplete on pages this branch edited and marked as verified on 2026-12-28. The missing evidence entries matter most, because they send maintainers to the status mapper instead of the shared admission rule. It is minor because these are small prose corrections. The `can_sign_in` omission and the stale pin statement predate the branch, but the branch re-verified both pages and moved the pin.
- **Outcome:** Fixed in working tree. Correct the sign-in eligibility, admission evidence, and Git pin publication gap.

### 12. The round 1 review record cannot be traced to the TalkToHarnesses code it reviewed
- **Location:** `llm-wiki/raw/reviews/fix-agent-account-expiry-and-claude-credentials/round-01.md:3-10`; `talktoharnesses:llm-wiki/raw/reviews/`
- **Summary:** A maintainer cannot tell which source the cited lines refer to. A later reviewer who follows the TalkToHarnesses AGENTS.md finds no earlier round, and could raise the skipped finding 11 on public_messages.py again without seeing that decision.
- **Decision:** `fix`
- **Rationale:** Most of round 1 concerns TalkToHarnesses code, but the record names no TalkToHarnesses commit, and that repository has no record of the round although its AGENTS.md requires one. Later reviewers there are told to read earlier rounds and not to raise skipped findings again, which they cannot do here. It is minor because it affects review traceability only, not the code, and the fix is a header line and one file.
- **Outcome:** Fixed in working tree. Name the reviewed TalkToHarnesses revision and preserve round one in both repositories.
