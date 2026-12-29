# Strict Review — Round 01

- **Date:** 2026-12-29
- **Branch:** `fix/fork-first-turn-session-lost`
- **Base:** `da948c739869d5d6bf107ffe5923a71127e38a05`
- **Reviewed HEAD:** `a0167020385bc02844346ad0d82fa2eeb30dc39c`
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Fork Conversations](../../../wiki/requirements/fork-conversations.md)
- **User Decision:** Strict Code Review run 583 accepted all ten findings through auto-approval.

## Findings and Decisions

### 1. Replacement-session start failures bypass the startup policy and are settled as the split's answer to the turn
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:637-669, 744-756, 826-848 and 914-949`
- **Summary:** The harness never received the turn, yet a failed resume is reported as `delivery_ambiguous`, or as a permanent refusal when a runtime slot is merely unavailable. Errors that are retryable on a normal start end the turn here, and a shutdown during the replacement can fail a turn that should be left for recovery. The same start operation now has two implementations and two contradictory failure policies.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Cold startup and replacement share lease renewal and startup failure handling. Replacement retries under the same claim, preserving the original request. Fixed in working tree.

### 2. Lost-session recovery is a nested try inside the already very long `_execute_command`
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:723-756`
- **Summary:** The recovery protocol can only be understood by tracing nested exception flow inside a general dispatcher. Any later code in this function that uses `adapter` or `session` after a submit would silently address a closed session. The new logic lands in the busiest function of an oversized file.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The dispatcher delegates submit delivery. Each attempt uses the runtime it sends to. Fixed in working tree.

### 3. "NOT_FOUND means the harness never got the turn" contradicts the shared delivery-error contract
- **Location:** `talktoharnesses:src/talktoharnesses/domain/errors.py:34-55; src/talktoharnesses/application/command_processor.py:747-753; src/talktoharnesses/remote/split_errors.py:51-78`
- **Summary:** The same code means "definitely not delivered" at the recovery check and "may have been delivered" at settlement. Clients are told `delivery_ambiguous` for a turn the code has just argued cannot have reached a harness. Because NOT_FOUND is generic, a future adapter path that raises it from `submit` for another reason would silently trigger a session replacement and a resend.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The shared error contract defines session loss and the second-loss settlement. Fixed in working tree.

### 4. Promote-then-follow is still a convention each caller must remember, now also wired through a needless late-binding lambda
- **Location:** `talktoharnesses:src/talktoharnesses/application/seeding.py:362-366; src/talktoharnesses/application/service.py:224-240; switch_executor.py:261-270; recovery_executor.py:283-284 and 376-378`
- **Summary:** A promoted but unfollowed runtime is still easy to create and looks healthy until the split's detach grace expires and a later prompt finds the session gone. The next promotion path can repeat this bug. The lambda also suggests a circular dependency that does not exist and adds another anonymous positional constructor argument.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One operation promotes and follows committed candidates. Switch still closes the previous runtime, and recovery installs the fence before adoption. Fixed in working tree.

### 5. Chat decides behavior by matching a machine code inside the free-text `detail` field
- **Location:** `frontend/src/chatTranscript.ts: `DELIVERY_AMBIGUOUS`, `maybeUndelivered`, `outcomeSentence`; agentbahn/chat/schemas/transcript.py `ChatOutcomeItemResponse`; agentbahn/chat/transcript.py `_put_outcome`; agentbahn/chat/reading.py `serialize_item``
- **Summary:** The message and button label depend on a string that no API type protects. If the upstream message or the backend's formatting of `detail` changes, Chat silently falls back to the old wording with no type error. The frontend duplicates an upstream enum value, and users can still see an internal code.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The backend and generated SDKs carry a nullable recovery reason. Recognized codes are excluded from display detail. Fixed in working tree.

### 6. The `undelivered` decision is passed through several functions instead of being part of one outcome model
- **Location:** `frontend/src/chatTranscript.ts: `outcomeSentence`, `maybeUndelivered`; frontend/src/components/chatTurnRows.tsx: `turnRows`, `replayTurnRows`; frontend/src/components/ChatTurnParts.tsx: `OutcomeActions``
- **Summary:** One decision about how a turn ended is split across a predicate, a sentence function, two callers and a button component. Callers can pass a flag that does not match the item, and the sentence and button label can drift apart. The next special ending would add another positional boolean and another prop, and the available actions stay tied to colour.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The outcome model supplies the resend label to Chat and supplies the same sentence to Traces. Fixed in working tree.

### 7. The `activity` check in `maybeUndelivered` repeats what the item list already proves
- **Location:** `frontend/src/chatTranscript.ts: `maybeUndelivered`; callers in frontend/src/components/chatTurnRows.tsx: `turnRows`, `replayTurnRows``
- **Summary:** There is a second definition of "the agent did something" that must be updated by hand for each new counter. The optional argument suggests that Chat and the Traces replay apply different rules, when the items decide the result in both. Readers must work out a case the backend does not produce.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The transcript items determine whether there is evidence of agent work, including empty reasoning. Fixed in working tree.

### 8. Lost-session processor tests cannot detect a resend to the closed session and copy the existing fixture
- **Location:** `talktoharnesses:tests/unit/application/test_command_processor.py:1551-1621`
- **Summary:** If the resend used the stale `adapter` and `session` locals, which is the main hazard of this change, the tests would still pass. The inconsistent settlement of replacement failures is also untested. The duplicated setup adds to an already oversized test file.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** A shared fixture records submit sessions and covers replacement retries, permanent failures, shutdown, and stale ownership. Fixed in working tree.

### 9. Fork regression test checks a patched private call, not that the session is followed
- **Location:** `talktoharnesses:tests/unit/application/test_conversation_fork.py:470-490`
- **Summary:** The test locks in the current wiring and blocks the construction cleanup. It would still pass if `ensure_pump` stopped subscribing. The wiki nevertheless cites it as evidence for the session outliving the detach grace, which it does not exercise.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The fork test observes the adapter's second event stream before the first prompt. Fixed in working tree.

### 10. Wiki leaves the shared follow-after-commit rule off the import page and overstates session expiry
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/fork-conversations.md:28; llm-wiki/wiki/requirements/export-and-import-transcripts.md; src/talktoharnesses/application/seeding.py:362-366`
- **Summary:** Someone reading the import requirement will not learn that an import's session is followed after commit. The fork page gives a wrong lifecycle rule for the empty-source case it mentions in the same paragraph, and the current contract is hard to separate from the incident history.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The import page records follow-after-commit, the fork links to it, and the wiki describes when detach grace starts. Fixed in working tree.
