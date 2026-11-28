# Strict Review — Round 03

- **Date:** 2026-11-28
- **Branch:** `fix/uncertain-delivery-trial-retry`
- **Base:** `master` (`aa9b55a`)
- **Reviewed HEAD:** `bb16e33` plus the round-01 and round-02 fixes in the working tree
- **Harness / Model:** Claude Code / claude-opus-5-5
- **Feature / Requirement:** A submit of unknown outcome ends its turn instead of hanging it
- **User Decision:** "fix all"

## Findings and Decisions

### 1. Submit and answer delivery failures keep two orchestrations with diverging policies
- **Location:** `src/talktoharnesses/application/command_processor.py:L732-L738` (answers), `:L628-L630`, `:L1365-L1402` (`_fail_submit`)
- **Summary:** Round 02 shared the refusal rule and the `TurnEnding`s, but choosing and committing an ending is still done twice and the copies disagree: only submits skip settling while the worker lets the conversation go, submits swallow the exception where answers re-raise it, only submits record a command metric, and a refused submit is `SETTLED` while a refused answer is `OUTCOME_UNKNOWN` without that being decided anywhere.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. One `CommandProcessor._fail_delivery` settles both kinds: `_delivery_settlement` picks the ending (`refused_delivery`, `delivery_outcome_unknown`, `answer_outcome_unknown`, `answer_delivery_failed`) or an `_Abandonment` of the turn, and the one path logs, counts the delivery (`failed` for a refusal, else `outcome_unknown`, now answers too), abandons no turn while the worker lets the conversation go (`_letting_go`, which the pump's exit also uses; answers abandoned one while draining before) and leaves the caller to raise the error again for `_handle_command` (submits swallowed it). `_fail_submit`, `_fail_answer_delivery` and `_abandon_active_turn` are gone; `_finish_answer_cleanup` became `_finish_delivery_cleanup` and now also guards the submit settlement against cancellation. A refused answer stays `OUTCOME_UNKNOWN`, as the approvals requirement states, decided in `_fail_delivery`'s docstring. New `test_a_submit_failing_while_the_worker_drains_is_left_for_recovery`, `test_an_answer_failing_while_the_worker_drains_is_left_for_recovery`; the submit tests assert the error is raised again.

### 2. The event pump's exit uses an exception as a data carrier, inside a 163-line `_event_pump`
- **Location:** `src/talktoharnesses/application/command_processor.py:L1276-L1363`
- **Summary:** For a plain stream end the pump's `finally` builds a `_TurnUnobservable` it never raises, only to read `.ending` and `.close_reason`; `stream_ended = True` in its `except` exists only to route `finally`; the `finally` holds four exit modes inline.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `_Abandonment(ending, close_reason)` is the typed value; `_TurnUnobservable` only carries one out of `_on_harness_event`, the loop's `else` and its failure assign `_stream_ended()`, and `stream_ended` is gone. The `finally` is flush, unregister, then `_replace_stale_runtime` or `_end_turn_of_ended_pump` (which holds the replaced-runtime guard); `_end_unobservable_turn` takes the `_Abandonment`. `command_processor.py` is 1695 lines (1687 after round 02, 1681 on master).

### 3. `remote/adapter.py` crosses 1000 lines (999 → 1005)
- **Location:** `src/talktoharnesses/remote/adapter.py:L72-L74`, `:L633-L637`, `:L744-L776`
- **Summary:** The `_deliver` generalisation pushed the adapter past 1k lines; the retry loop needs only `_post` and `_sleep` and belongs with `SplitDeliveryUncertain` in `remote/split_errors.py`.
- **Decision:** `fix`
- **Rationale:** Selected for fix
- **Outcome:** Fixed in working tree. `deliver_with_retries(post, sleep, what=…)` and `DELIVERY_RETRY_DELAYS` live in `remote/split_errors.py`; `submit` and `answer_interaction` call it with `self._post` and `self._sleep`, and `RemoteAdapter._deliver` is gone. `adapter.py` is 986 lines.
