# Strict Review — Round 04

- **Date:** 2026-12-29
- **Branch:** `fix/fork-first-turn-session-lost`
- **Base:** `da948c739869d5d6bf107ffe5923a71127e38a05`
- **Reviewed HEAD:** `c22fc4d16b320617ec9ac49d610bff555415c8f6`
- **Harness / Model:** Unrecorded in the supplied review context
- **Feature / Requirement:** [Review requirement](../../../wiki/requirements/submit-turns-and-stream-events.md)
- **User Decision:** Auto-approval accepted findings 1–3 and 5–9. Finding 4 was rejected during validation.

## Findings and Decisions

### 1. The `reading_snapshot` flag gives the same database fault opposite outcomes, depending on which line reads the snapshot
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:846-870 (_start_replacement_runtime); src/talktoharnesses/runtime/manager.py (_start_or_resume, before the main try); llm-wiki/wiki/requirements/submit-turns-and-stream-events.md:38`
- **Summary:** Pre-launch database faults followed different policies depending on which read or write failed.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Replacement startup retries raw pre-launch faults within its own budget. Added resume regressions and updated the requirement.

### 2. Recovery sets a fence the coordinator already owns, and the new test needs an eager task factory to protect the duplicate
- **Location:** `talktoharnesses:src/talktoharnesses/application/recovery_executor.py:283-284 and 375-377; src/talktoharnesses/application/worker_coordinator.py:569-575; tests/unit/application/test_worker_coordinator.py:544-594; tests/runtime/fakes.py:207`
- **Summary:** The executor installed a fence already registered by the coordinator, and its test forced eager scheduling.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Removed executor fence writes and exercised the coordinator ownership and recovery path with the default task factory.

### 3. The shared retry predicate encodes its two policies in an optional argument and a private exception class
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:113-138 and 816-821`
- **Summary:** An optional argument selected the startup retry policy, and a private exception overrode its public error code.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Separated transient classification from claim policy and used PROTOCOL_ERROR for a runtime that disappears during startup.

### 4. Startup and replacement still carry shutdown and ownership guards that later checks already cover
- **Location:** `talktoharnesses:src/talktoharnesses/application/command_processor.py:646-666, 842-870 and 888-907`
- **Summary:** Several shutdown checks were proposed for removal because later checks appeared to cover them.
- **Decision:** `skip`
- **Rationale:** The guards prevent error logging, retry work, or pump shutdown during a drain or ownership handoff.
- **Outcome:** Unchanged

### 5. The default fork, import and switch doubles replay the seeding turn into the adopted conversation, and `FollowingAdapter` is a third near-copy beside them
- **Location:** `talktoharnesses:tests/runtime/fakes.py:155-166 and 199-217; tests/unit/application/test_transcript_import.py:59-83; tests/unit/application/test_switch_harness.py:50-78`
- **Summary:** Default test adapters replayed seed output to the live pump, and the helpers exposed redundant adapter choices.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Used FollowingAdapter by default and checked that a followed import records only transcript_imported.

### 6. Submit-delivery tests are now a self-contained suite of about 600 lines inside a 2,394-line test file
- **Location:** `talktoharnesses:tests/unit/application/test_command_processor.py:1465-2076, in particular 1787-1815 and 1819-1852`
- **Summary:** Submit-delivery cases had a separate set of builders and doubles inside the general processor suite.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Moved submit tests and shared support into separate modules, split branching assertions, and updated citations.

### 7. The fork page records a commit that does not contain the behavior and test evidence it now cites
- **Location:** `talktoharnesses:llm-wiki/wiki/requirements/fork-conversations.md:12-13, 28 and 65`
- **Summary:** The fork page named a commit that preceded the live-subscription test and the linked import rule.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Recorded 11940b237c1dcacdd3005f73fa9fa2261d1514c3 as the inspected baseline. Refresh against the coming TalkToHarnesses commit after checking the revised fork test there.

### 8. The Traces page states the shared outcome wording but does not cite the test that protects it
- **Location:** `agentbahn:llm-wiki/wiki/requirements/trace-runs-and-chats.md:91 and its Test evidence section; llm-wiki/wiki/requirements/chat-turns-and-code-review.md Test evidence (Unit list)`
- **Summary:** The Traces evidence omitted the Chat test that exercises replay wording and actions.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Added the replay evidence to Traces and Chat.

### 9. The round 3 entries were put at the top of the append-only wiki logs in both repositories, apart from the branch's other entries
- **Location:** `agentbahn:llm-wiki/wiki/log.md:18-20 (compare 13804-13824); talktoharnesses:llm-wiki/wiki/log.md:18-23 (compare 3588-3612)`
- **Summary:** The two round 3 wiki entries were above older entries and separated from the branch history.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. Moved both round 3 entries intact and appended round 4 entries.
