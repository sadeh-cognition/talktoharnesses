# Strict Review — Round 03

- **Date:** 2026-12-29
- **Branch:** `fix/fork-first-turn-session-lost`
- **Base:** `da948c739869d5d6bf107ffe5923a71127e38a05`
- **Reviewed HEAD:** `11940b237c1dcacdd3005f73fa9fa2261d1514c3`
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Submit turns and stream events](../../../wiki/requirements/submit-turns-and-stream-events.md)
- **User Decision:** All nine findings were accepted through auto-approval.

## Findings and Decisions

### 1. One version conflict while settling a failed replacement start leaves the turn running
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:817-828, 836-841, 854-859 and 1068-1122 (compare _commit_turn_ending at 1342-1370 and src/talktoharnesses/application/switch_executor.py _fail)`
- **Summary:** A concurrent prompt submission or edit, or a brief database fault, during settlement leaves the turn running with no runtime, pump or worker task until conversation ownership changes. This is the stuck state the earlier fix (r2-finding-0) set out to remove, and it contradicts the requirement page, which says these failures fail the turn.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Startup failures now use the shared fenced turn ending with conflict retries and deferred-submit release. Replacement snapshot failures use the bounded retry schedule. Fixed in working tree.

### 2. The claim-lease keepalive can cancel a replacement start after delivery is marked, with nothing to settle the turn
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:806-815, 844-848 and 1541-1563; src/talktoharnesses/django/persistence.py:543-549 and 2226-2250`
- **Summary:** One transient database error during a replacement start can leave the user's turn running indefinitely, although the worker still owns the conversation and could have finished or settled it. The shared helper applies a claim-phase safety rule in a phase where its reason no longer holds.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Cold startup owns claim renewal and stops it before settlement. Replacement relies on conversation ownership after the delivery marker. Fixed in working tree.

### 3. Replacement startup repeats its guards and classification and hides who settled the turn
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:638-656, 806-861 and 863-902`
- **Summary:** To check that every exit settles the turn or hands it over, a reader must trace about seven shutdown checks, a sentinel, an unreachable return and two meanings of one return value across four methods. The duplicated classification can drift, and the missing-runtime condition already has two outcomes that the signature does not reveal.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Both paths share startup and error classification. Replacement uses one bounded retry loop and one settlement point, and both paths retry a disappeared runtime. Fixed in working tree.

### 4. The switch and recovery adoption paths can stop following the new runtime without any test failing
- **Location:** `talktoharnesses:tests/unit/application/test_switch_harness.py:226-277; tests/unit/application/test_worker_coordinator.py:500-542 and 1349-1395; src/talktoharnesses/application/switch_executor.py:262-271; src/talktoharnesses/application/recovery_executor.py:375-379`
- **Summary:** A later edit could bring back the original unfollowed-session bug on these paths, or undo the ordering of following before closing the previous runtime and fencing before promotion, with a green suite. The failure would appear only after the split's detach grace, when a later prompt finds the session gone.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fork, switch and recovery use one subscription-recording adapter. The switch closes the previous runtime, and recovery observes the installed fence at subscription. Fixed in working tree.

### 5. The new outcome test pushes tests/test_chat_transcript.py over 1,000 lines with a fourth copy of the snapshot setup
- **Location:** `tests/test_chat_transcript.py:957-1001 (test_outcome_unknown_event_and_snapshot), with the same setup at lines 357, 620 and 914`
- **Summary:** The change crosses the 1,000-line boundary without a structural reason. In a test meant to show that events and snapshots agree, about seventeen lines of snapshot construction hide the comparison, and each further snapshot case will copy the block again.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** One snapshot helper serves all four tests, including all five event and snapshot outcome cases. Fixed in working tree.

### 6. The lost-session test helper is driven by mode flags, and its tests wait out the real retry delays
- **Location:** `talktoharnesses:tests/unit/application/test_command_processor.py:1516-1595, 1669-1751 and 1857-1876`
- **Summary:** A reader must work out which flag combination produces which starting state before understanding a case, and a failing parameter set does not name the behavior that broke. Every run pays for about six seconds of real sleeps, and raising the cold-start claim limit would break a replacement test although replacement behavior had not changed.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Started and lost sessions have explicit builders, a common runner and a close hook. Retirement outcomes have dedicated cases and tests intercept replacement waits. Fixed in working tree.

### 7. Replacing `_LOST_BY_TALKTOHARNESSES` with `LostTurnReason` deleted the explanation of when each reason occurs
- **Location:** `agentbahn/harness_turn_retries.py:58-73 (MAX_LOST_TURN_RESUBMISSIONS, LostTurnReason, lost_turn_reason); agentbahn/chat/schemas/transcript.py:156-170 (ChatUnknownReason, ChatOutcomeItemResponse.unknown_reason)`
- **Summary:** This enum decides which turns are resubmitted, which messages leave `detail`, and what the public API lists. Its definition no longer says what qualifies a reason or why `invariant_failure` is left out, so someone adding a member could enable automatic resubmission without realizing it.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Documented the three lost-turn reasons and how they control resubmission and Chat serialization. Fixed in working tree.

### 8. The Chat API page lost its rule that tool rows never carry output
- **Location:** `llm-wiki/wiki/interfaces/chat-http-api.md:155-172 (Event stream, the item kinds paragraph)`
- **Summary:** The interface page no longer states a deliberate data-exposure limit of the current stream, so a later change that adds tool output to these items would not contradict the documented contract. The removal is unrelated to `unknown_reason` and easy to miss in this diff.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Restored the original tool-row data exposure rule in the Chat HTTP API. Fixed in working tree.

### 9. The import page owns the follow-after-commit rule but cites no code or test for it
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/export-and-import-transcripts.md:32-35 and its Implementation evidence and Test evidence sections; llm-wiki/wiki/requirements/fork-conversations.md:12-13`
- **Summary:** A reader who follows the fork page's link to the owning rule cannot get from there to the code or the regression test. `wiki_lint` checks test names only where they are cited, so the owning page gets no warning if that test is renamed or removed. The fork page also claims verification three days before the commit it names existed.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Added implementation and test evidence for the shared seeding path, verified the import baseline and corrected the fork verification date. Fixed in working tree.
