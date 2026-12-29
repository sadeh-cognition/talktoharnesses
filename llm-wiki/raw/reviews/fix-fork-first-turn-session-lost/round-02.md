# Strict Review — Round 02

- **Date:** 2026-12-29
- **Branch:** `fix/fork-first-turn-session-lost`
- **Base:** `da948c739869d5d6bf107ffe5923a71127e38a05`
- **Reviewed HEAD:** `d71724f236b34579b92e418494ff038b43a2b52e`
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Submit turns and stream events](../../../wiki/requirements/submit-turns-and-stream-events.md)
- **User Decision:** Strict Code Review run 585 accepted eight findings through auto-approval and rejected finding 5.

## Findings and Decisions

### 1. A failure to close the lost runtime escapes delivery settlement and leaves the turn running
- **Location:** talktoharnesses:src/talktoharnesses/application/command_processor.py:864-877 (compare `_end_unobservable_turn` in the same file and src/talktoharnesses/runtime/manager.py:1539-1555)
- **Summary:** A lifecycle write error during retirement can strand a delivery-started command and its active turn.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Retirement continues after ordinary lifecycle write errors. Stale ownership and draining hand the turn off. Fixed in working tree.

### 2. `_start_command_runtime` joins two startup policies with a boolean and widens what counts as a startup failure
- **Location:** talktoharnesses:src/talktoharnesses/application/command_processor.py:647-656, 801-849 and 864-877
- **Summary:** The shared startup method applies two policies and treats a cold-start snapshot read error as a permanent startup failure.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Cold and replacement starts share runtime startup and lease renewal. Each caller handles failures at its own boundary. Fixed in working tree.

### 3. Replacement retries are bounded by two unrelated counters and wait only a claim-poll interval
- **Location:** talktoharnesses:src/talktoharnesses/application/command_processor.py:117-139, 811 and 831-837; llm-wiki/wiki/requirements/submit-turns-and-stream-events.md:38; tests/unit/application/test_command_processor.py `_submit_with_outcomes` and `test_lost_session_replacement_failure_is_a_startup_failure`
- **Summary:** The replacement retry count depends on past claims, and the wait depends on claim polling.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Replacement starts use a three-attempt budget with waits of 1 and 2 seconds. Cold starts retain the durable claim limit. Fixed in working tree.

### 4. `unknown_reason` publishes TalkToHarnesses' whole recovery enum instead of the lost-turn reasons Agentbahn recognizes
- **Location:** agentbahn/chat/schemas/transcript.py: `ChatUnknownReason`, `ChatOutcomeItemResponse.unknown_reason`; agentbahn/chat/transcript.py: `_put_outcome`; agentbahn/chat/transcript_items.py: `OutcomeItem.unknown_reason`; agentbahn/harness_turn_retries.py: `_LOST_BY_TALKTOHARNESSES`, `TurnRetries.after`; llm-wiki/wiki/interfaces/chat-http-api.md
- **Summary:** The Chat API exposes recovery codes unrelated to lost turns and duplicates Agentbahn’s recognition rule.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Chat and workflow retries share Agentbahn’s three lost-turn reasons. Both SDKs carry the narrowed type. Fixed in working tree.

### 5. Submit recovery adds another state machine to a command processor already over 1,500 lines
- **Location:** talktoharnesses:src/talktoharnesses/application/command_processor.py:801-1016 and 1050-1104
- **Summary:** A proposal to move delivery and settlement into a separate executor raised a concern about processor size.
- **Decision:** `skip`
- **Rationale:** The proposed executor would need callbacks for shared pump, fence, and settlement operations. The accepted startup changes address the regression within the processor.
- **Outcome:** Unchanged

### 6. `outcomeSentence` builds its result from a shared spread object that branches then override or bypass
- **Location:** frontend/src/chatTranscript.ts:281-332 (`maybeUndelivered`, `outcomeSentence`)
- **Summary:** The outcome model spreads defaults that some branches override or bypass.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The shared outcome view builds each result directly. Fixed in working tree.

### 7. The shared Chat and Traces wording rule is only half tested, inside a Chat click test
- **Location:** frontend/src/components/chatConversation.test.tsx:1, 28 and 506-538
- **Summary:** Traces replay coverage only checks an outcome without visible work inside a Chat button test.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** A dedicated replay test covers both sentences and checks that neither outcome row has an action. Fixed in working tree.

### 8. The live-event cases for `unknown_reason` were added as a loop inside an already long API scenario test
- **Location:** tests/test_chat_api.py:1941-2001 (`test_terminal_failure_and_interaction_required`); tests/test_chat_transcript.py: `test_outcome_unknown_restored_from_snapshot`
- **Summary:** The API scenario loops through reason mapping cases, while the fold test covers only snapshots.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Live events and snapshots share parametrized fold coverage. The API scenario checks one streamed and persisted outcome. Fixed in working tree.

### 9. The Chat requirement page uses "Send again" for two different things and omits the shared replay rule
- **Location:** llm-wiki/wiki/requirements/chat-turns-and-code-review.md:158-160 and 485-488; llm-wiki/wiki/requirements/trace-runs-and-chats.md (session replay)
- **Summary:** The Chat requirement uses the same label for two actions and omits the shared replay wording.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** The Chat requirement names the composer’s Send button after stopping and defines the rule linked from Traces. Fixed in working tree.
