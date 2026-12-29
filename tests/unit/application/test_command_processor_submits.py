"""Submit delivery and lost-session recovery regressions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.command_processor_support import Adapter as _Adapter
from tests.unit.application.command_processor_support import HangingRuntime as _HangingRuntime
from tests.unit.application.command_processor_support import Runtime as _Runtime
from tests.unit.application.command_processor_support import bound_state as _bound_state
from tests.unit.application.command_processor_support import claimed_command as _claimed
from tests.unit.application.service_doubles import RecordingPublisher

from talktoharnesses.application import command_processor
from talktoharnesses.application.command_processor import (
    MAX_TRANSIENT_STARTUP_ATTEMPTS,
    REPLACEMENT_START_RETRY_DELAYS,
    CommandProcessor,
)
from talktoharnesses.domain import (
    CommandStatus,
    ErrorCode,
    edit_queued_prompt,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.events import (
    TurnFailedPayload,
    TurnOutcomeUnknownPayload,
)
from talktoharnesses.domain.models import (
    Command,
)
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers.adapter import HarnessSession, TurnRequest
from talktoharnesses.remote.split_errors import SplitDeliveryUncertain


class _ScriptedSubmitAdapter(_Adapter):
    def __init__(self, outcomes: tuple[DomainError | None, ...]) -> None:
        super().__init__()
        self.outcomes = iter(outcomes)
        self.sessions: list[HarnessSession] = []
        self.while_submitting: Callable[[], None] = lambda: None

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        self.sessions.append(session)
        await super().submit(session, request)
        self.while_submitting()
        error = next(self.outcomes)
        if error is not None:
            raise error


class _ScriptedResumeRuntime(_Runtime):
    def __init__(
        self,
        persistence: MemoryPersistence,
        adapter: _Adapter,
        outcomes: tuple[ErrorCode | None, ...],
    ) -> None:
        super().__init__(persistence, adapter)
        self.outcomes = iter(outcomes)
        self.resume_count = 0
        self.while_resuming: Callable[[], None] = lambda: None
        self.after_close: Callable[[], None] = lambda: None

    async def close_replaced_runtime(self, managed: Any, *, reason: str) -> None:
        await super().close_replaced_runtime(managed, reason=reason)
        self.after_close()

    async def resume(self, **kwargs: Any) -> HarnessSession:
        self.resume_count += 1
        self.while_resuming()
        code = next(self.outcomes)
        if code is not None:
            raise DomainError(code, "resume failed")
        return await super().resume(**kwargs)


@dataclass
class _SubmitResult:
    conversation_id: UUID
    command: Command
    queued: Command
    adapter: _ScriptedSubmitAdapter
    runtime: _ScriptedResumeRuntime
    publisher: RecordingPublisher
    persistence: MemoryPersistence
    processor: CommandProcessor
    raised: DomainError | None = None

    async def payloads(self) -> list[Any]:
        return [event.payload for event in self.persistence.events[self.conversation_id]]


def _submit_case(
    state: ConversationState,
    first: Command,
    now: datetime,
    outcomes: tuple[DomainError | None, ...],
    *,
    resume_outcomes: tuple[ErrorCode | None, ...] = (),
    edited_prompt: str | None = None,
    attempts: int = 1,
) -> _SubmitResult:
    second = submit_turn(state, prompt="two", idempotency_key="two", now=now)
    assert second.command is not None
    state = second.state
    if edited_prompt is not None:
        state = edit_queued_prompt(state, prompt=edited_prompt, now=now).state
    persistence = MemoryPersistence()
    persistence.seed(state)
    claimed = _claimed(first, now, attempts=attempts)
    queued = _claimed(second.command, now)
    persistence.commands[claimed.id] = claimed
    persistence.commands[queued.id] = queued
    adapter = _ScriptedSubmitAdapter(outcomes)
    runtime = _ScriptedResumeRuntime(persistence, adapter, resume_outcomes)
    publisher = RecordingPublisher()
    processor = CommandProcessor(persistence, publisher, runtime)  # type: ignore[arg-type]
    processor._worker_id = "worker-1"
    processor._state = command_processor._ProcessorRunning()
    return _SubmitResult(
        state.conversation.id, claimed, queued, adapter, runtime, publisher, persistence, processor
    )


def _started_submit(*outcomes: DomainError | None) -> _SubmitResult:
    now, state = _bound_state()
    first = submit_turn(state, prompt="one", idempotency_key="one", now=now)
    assert first.command is not None
    return _submit_case(start_turn(first.state, now=now).state, first.command, now, outcomes)


def _lost_submit(
    next_outcome: DomainError | None = None,
    *,
    resume_outcomes: tuple[ErrorCode | None, ...] = (None,),
    edited_prompt: str | None = None,
    attempts: int = 1,
) -> _SubmitResult:
    now, state = _bound_state()
    assert state.binding is not None
    state = state.model_copy(
        update={"binding": state.binding.model_copy(update={"native_session_id": "original"})}
    )
    first = submit_turn(state, prompt="one", idempotency_key="one", now=now)
    assert first.command is not None
    lost = DomainError(ErrorCode.NOT_FOUND, "split session not found")
    case = _submit_case(
        first.state,
        first.command,
        now,
        (lost, next_outcome),
        resume_outcomes=resume_outcomes,
        edited_prompt=edited_prompt,
        attempts=attempts,
    )
    case.runtime.attach(case.persistence.states[case.conversation_id], native_session_id="original")
    return case


async def _run_submit(case: _SubmitResult, *, handle_stale_owner: bool = False) -> _SubmitResult:
    try:
        if handle_stale_owner:
            await case.processor._handle_command(case.command)
        else:
            await case.processor._execute_command(case.command)
    except DomainError as exc:
        case.raised = exc
    finally:
        await case.processor.stop()
    return case


@pytest.fixture
def immediate_replacement_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        command_processor,
        "REPLACEMENT_START_RETRY_DELAYS",
        (0.0,) * len(REPLACEMENT_START_RETRY_DELAYS),
    )


async def _submit_failing_with(error: DomainError, *, draining: bool = False) -> _SubmitResult:
    failed = _started_submit(error)
    failed.runtime.attach(failed.persistence.states[failed.conversation_id])
    if draining:
        failed.adapter.while_submitting = failed.processor.begin_shutdown
    await _run_submit(failed)
    assert failed.raised is error
    assert len(failed.adapter.submissions) == 1
    return failed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        SplitDeliveryUncertain(
            ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502", details={"status": 502}
        ),
        # What raise_split_error makes of a split's 500 internal_error body:
        # the split may have failed after its harness took the turn.
        DomainError(ErrorCode.PROTOCOL_ERROR, "internal server error"),
    ],
    ids=["gateway-502", "split-internal-error"],
)
async def test_a_submit_of_unknown_outcome_ends_the_turn_for_its_client(
    error: DomainError,
) -> None:
    """Regression: a 502 from the split's gateway left the command
    DELIVERY_STARTED and the turn RUNNING until an ownership change, so the
    client following it waited for its own timeout."""
    failed = await _submit_failing_with(error)

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is None
    row = failed.persistence.commands[failed.command.id]
    # Settled as recovery settles an ambiguous delivery: no worker holds it.
    assert row.status is CommandStatus.OUTCOME_UNKNOWN
    assert row.worker_id is None and row.lease_expires_at is None
    # Closed, so a turn that did reach the harness cannot run on unobserved.
    assert failed.runtime.managed is None
    [ended] = [p for p in await failed.payloads() if isinstance(p, TurnOutcomeUnknownPayload)]
    assert ended.turn_id == failed.adapter.submissions[0].turn_id
    # What clients resubmit a lost turn on.
    assert ended.message == "delivery_ambiguous"
    assert ended.delivery_phase == "delivery_started"
    assert any(isinstance(e.payload, TurnOutcomeUnknownPayload) for e in failed.publisher.events)
    # The next turn is claimable at once.
    assert failed.persistence.commands[failed.queued.id].status is CommandStatus.ACCEPTED


@pytest.mark.asyncio
async def test_a_refused_submit_fails_the_turn_with_the_refusal() -> None:
    """The split refused the turn before asking its harness: it fails with
    that code instead of ending as outcome unknown, which a client resubmits."""
    failed = await _submit_failing_with(
        DomainError(ErrorCode.CONVERSATION_BUSY, "a turn is already running")
    )

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is None
    row = failed.persistence.commands[failed.command.id]
    assert row.status is CommandStatus.SETTLED
    assert row.worker_id is None and row.lease_expires_at is None
    assert row.delivered_at is None
    # The runtime is fine: only the turn was refused.
    assert failed.runtime.managed is not None
    payloads = await failed.payloads()
    assert not any(isinstance(p, TurnOutcomeUnknownPayload) for p in payloads)
    [turn_failed] = [p for p in payloads if isinstance(p, TurnFailedPayload)]
    assert turn_failed.turn_id == failed.adapter.submissions[0].turn_id
    assert turn_failed.error_code == ErrorCode.CONVERSATION_BUSY.value
    # The next turn is claimable at once, not after its lease lapses.
    assert failed.persistence.commands[failed.queued.id].status is CommandStatus.ACCEPTED


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
@pytest.mark.parametrize(
    ("retryable", "edited_prompt"),
    [
        (None, None),
        (ErrorCode.SANDBOX_PREPARING, None),
        (ErrorCode.CONVERSATION_BUSY, None),
        (ErrorCode.SANDBOX_PREPARING, "edited prompt"),
    ],
)
async def test_a_submit_to_a_lost_split_session_resumes_it_and_is_sent_once_more(
    retryable: ErrorCode | None,
    edited_prompt: str | None,
) -> None:
    resume_outcomes = (retryable, None) if retryable is not None else (None,)
    result = await _run_submit(
        _lost_submit(resume_outcomes=resume_outcomes, edited_prompt=edited_prompt)
    )

    assert result.raised is None
    assert result.runtime.closed_replaced_reason == "split_session_lost"
    assert result.runtime.resume_count == len(resume_outcomes)
    assert [session.native_session_id for session in result.adapter.sessions] == [
        "original",
        "session-1",
    ]
    first, resent = result.adapter.submissions
    assert first == resent
    assert resent.prompt == (edited_prompt if edited_prompt is not None else "one\ntwo")
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERED
    assert not any(
        isinstance(p, TurnOutcomeUnknownPayload | TurnFailedPayload)
        for p in await result.payloads()
    )


def _fail_runtime_retirement() -> None:
    raise ConnectionError("lifecycle write failed")


@pytest.mark.asyncio
async def test_lost_session_retirement_failure_still_resends() -> None:
    case = _lost_submit()
    case.runtime.after_close = _fail_runtime_retirement
    await _run_submit(case)

    assert case.runtime.closed_replaced_reason == "split_session_lost"
    assert case.runtime.resume_count == 1
    assert [s.native_session_id for s in case.adapter.sessions] == ["original", "session-1"]
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload) for p in await case.payloads()
    )


@pytest.mark.asyncio
async def test_lost_session_retirement_failure_can_end_in_startup_failure() -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.INVALID_STATE,))
    case.runtime.after_close = _fail_runtime_retirement
    await _run_submit(case)

    assert case.runtime.resume_count == 1
    assert len(case.adapter.submissions) == 1
    assert case.persistence.commands[case.command.id].status is CommandStatus.SETTLED
    [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    assert failure.error_code == ErrorCode.INVALID_STATE.value
    assert (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn is None


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_owner", [True, False], ids=["stale-owner", "draining"])
async def test_lost_session_retirement_failure_can_leave_turn_for_recovery(
    stale_owner: bool,
) -> None:
    case = _lost_submit()

    def lose_owner() -> None:
        raise DomainError(ErrorCode.STALE_OWNER, "ownership lost")

    def drain() -> None:
        case.processor.begin_shutdown()
        _fail_runtime_retirement()

    case.runtime.after_close = lose_owner if stale_owner else drain
    await _run_submit(case, handle_stale_owner=stale_owner)

    assert case.raised is None
    assert case.runtime.let_go_reasons == (["stale_owner"] if stale_owner else [])
    assert case.runtime.resume_count == 0
    assert len(case.adapter.submissions) == 1
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload) for p in await case.payloads()
    )


def _fail_replacement_snapshot_reads(
    case: _SubmitResult, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    snapshot = case.persistence.get_worker_snapshot
    remaining = count

    async def read(conversation_id: UUID) -> ConversationState:
        nonlocal remaining
        if remaining:
            remaining -= 1
            raise ConnectionError("snapshot read failed")
        return await snapshot(conversation_id)

    def fail_reads() -> None:
        monkeypatch.setattr(case.persistence, "get_worker_snapshot", read)

    case.runtime.after_close = fail_reads


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_replacement_snapshot_read_failures_recover(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit()
    _fail_replacement_snapshot_reads(case, monkeypatch, count=2)
    await _run_submit(case)

    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED
    assert case.runtime.resume_count == 1
    assert len(case.adapter.submissions) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_replacement_snapshot_read_failures_exhaust_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit()
    _fail_replacement_snapshot_reads(case, monkeypatch, count=3)
    await _run_submit(case)

    assert case.runtime.resume_count == 0
    assert case.persistence.commands[case.command.id].status is CommandStatus.SETTLED
    assert (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn is None
    [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    assert failure.error_code == ErrorCode.INVALID_STATE.value


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_replacement_resume_read_failure_recovers() -> None:
    case = _lost_submit()

    def fail_first_resume() -> None:
        if case.runtime.resume_count == 1:
            raise ConnectionError("resume snapshot read failed")

    case.runtime.while_resuming = fail_first_resume
    await _run_submit(case)

    assert case.runtime.resume_count == 2
    assert len(case.adapter.submissions) == 2
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_replacement_resume_read_failures_exhaust_retries() -> None:
    case = _lost_submit()

    def fail_resume() -> None:
        raise ConnectionError("resume snapshot read failed")

    case.runtime.while_resuming = fail_resume
    await _run_submit(case)

    assert case.runtime.resume_count == 3
    assert len(case.adapter.submissions) == 1
    assert case.persistence.commands[case.command.id].status is CommandStatus.SETTLED
    assert (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn is None
    [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    assert failure.error_code == ErrorCode.INVALID_STATE.value


async def _run_with_settlement_conflict(
    case: _SubmitResult, monkeypatch: pytest.MonkeyPatch, on_conflict: Callable[[], None]
) -> None:
    commit = case.persistence.commit_turn_batch
    conflicts = 0

    async def conflict_once(*args: Any, **kwargs: Any):
        nonlocal conflicts
        if any(isinstance(e.payload, TurnFailedPayload) for e in args[3]) and not conflicts:
            conflicts += 1
            on_conflict()
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "version moved")
        return await commit(*args, **kwargs)

    monkeypatch.setattr(case.persistence, "commit_turn_batch", conflict_once)
    await _run_submit(case)
    assert conflicts == 1


@pytest.mark.asyncio
async def test_replacement_failure_settlement_retries_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.INVALID_STATE,))
    await _run_with_settlement_conflict(case, monkeypatch, lambda: None)

    assert case.persistence.commands[case.command.id].status is CommandStatus.SETTLED
    assert (await case.persistence.get_worker_snapshot(case.conversation_id)).active_turn is None
    [failure] = [p for p in await case.payloads() if isinstance(p, TurnFailedPayload)]
    assert failure.error_code == ErrorCode.INVALID_STATE.value


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_fence", [False, True], ids=["draining", "lost_fence"])
async def test_replacement_failure_settlement_leaves_conflict_for_recovery(
    lose_fence: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.INVALID_STATE,))

    def leave() -> None:
        if lose_fence:
            case.processor._lose_fence(case.conversation_id)
        else:
            case.processor.begin_shutdown()

    await _run_with_settlement_conflict(case, monkeypatch, leave)

    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERY_STARTED
    assert (
        await case.persistence.get_worker_snapshot(case.conversation_id)
    ).active_turn is not None
    assert not any(isinstance(p, TurnFailedPayload) for p in await case.payloads())


@pytest.mark.asyncio
async def test_failed_claim_renewal_cannot_cancel_replacement_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit()
    resume = case.runtime.resume

    async def slow_resume(**kwargs: Any) -> HarnessSession:
        # Give a mistakenly spawned keepalive time to renew and cancel the task.
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return await resume(**kwargs)

    async def fail_renewal(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("claim renewal failed")

    monkeypatch.setattr(case.runtime, "resume", slow_resume)
    monkeypatch.setattr(case.persistence, "renew_command_lease", fail_renewal)
    await _run_submit(case)

    assert case.runtime.resume_count == 1
    assert len(case.adapter.submissions) == 2
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
async def test_failed_claim_renewal_cancels_cold_start_and_command_can_be_reclaimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _started_submit(None)
    runtime = _HangingRuntime()

    async def fail_renewal(*args: Any, **kwargs: Any) -> None:
        await runtime.started.wait()
        raise ConnectionError("claim renewal failed")

    monkeypatch.setattr(case.processor, "_runtime", runtime)
    monkeypatch.setattr(case.persistence, "renew_command_lease", fail_renewal)
    task = asyncio.create_task(_run_submit(case))
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1)

    assert task.cancelled()
    assert runtime.cancelled.is_set()
    stored = case.persistence.commands[case.command.id]
    assert stored.status is CommandStatus.CLAIMED
    assert stored.delivery_started_at is None
    case.persistence.commands[stored.id] = stored.model_copy(
        update={"lease_expires_at": datetime.now(UTC) - timedelta(seconds=1)}
    )
    reclaimed = await case.persistence.claim_commands("worker-1", 10, lease_duration=30)
    assert case.command.id in {entry.command.id for entry in reclaimed}


@pytest.mark.asyncio
async def test_disappearing_cold_runtime_leaves_command_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _started_submit(None)

    def missing(conversation_id: UUID) -> None:
        return None

    monkeypatch.setattr(case.runtime, "get_runtime", missing)

    await _run_submit(case)

    assert case.raised is not None and case.raised.code is ErrorCode.PROTOCOL_ERROR
    assert case.persistence.commands[case.command.id].status is CommandStatus.CLAIMED
    assert not case.adapter.submissions


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
async def test_disappearing_replacement_runtime_is_retried(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(None, None))
    get_runtime = case.runtime.get_runtime

    def lookup(conversation_id: UUID):
        if case.runtime.resume_count == 1:
            return None
        return get_runtime(conversation_id)

    monkeypatch.setattr(case.runtime, "get_runtime", lookup)
    await _run_submit(case)

    assert case.runtime.resume_count == 2
    assert len(case.adapter.submissions) == 2
    assert case.persistence.commands[case.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [ErrorCode.PROTOCOL_ERROR, ErrorCode.RUNTIME_TIMEOUT])
async def test_replacement_retry_budget_is_independent_of_claim_attempts(
    code: ErrorCode,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []
    sleep = asyncio.sleep

    async def record_wait(delay: float) -> None:
        if delay in REPLACEMENT_START_RETRY_DELAYS:
            waits.append(delay)
        else:
            await sleep(delay)

    monkeypatch.setattr(asyncio, "sleep", record_wait)
    result = await _run_submit(
        _lost_submit(resume_outcomes=(code, code, None), attempts=MAX_TRANSIENT_STARTUP_ATTEMPTS)
    )
    assert waits == [1, 2]
    assert result.runtime.resume_count == 3
    assert len(result.adapter.submissions) == 2
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_fence", [False, True])
async def test_replacement_wait_leaves_turn_for_recovery_when_worker_lets_go(
    lose_fence: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    case = _lost_submit(resume_outcomes=(ErrorCode.CONVERSATION_BUSY, None))

    def leave_during_wait() -> None:
        sleep = asyncio.sleep

        async def wait(delay: float) -> None:
            if delay != REPLACEMENT_START_RETRY_DELAYS[0]:
                await sleep(delay)
            elif lose_fence:
                case.processor._lose_fence(case.conversation_id)
            else:
                case.processor.begin_shutdown()

        monkeypatch.setattr(asyncio, "sleep", wait)

    case.runtime.after_close = leave_during_wait
    result = await _run_submit(case)
    assert result.runtime.resume_count == 1
    assert len(result.adapter.submissions) == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnFailedPayload | TurnOutcomeUnknownPayload)
        for p in await result.payloads()
    )


@pytest.mark.asyncio
async def test_a_submit_whose_resumed_session_is_lost_too_ends_the_turn() -> None:
    lost = DomainError(ErrorCode.NOT_FOUND, "split session not found")
    result = await _run_submit(_lost_submit(lost))

    assert result.raised is lost
    assert len(result.adapter.submissions) == 2
    assert result.runtime.resume_count == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.OUTCOME_UNKNOWN
    [ended] = [p for p in await result.payloads() if isinstance(p, TurnOutcomeUnknownPayload)]
    assert ended.message == "delivery_ambiguous"
    final = await result.persistence.get_worker_snapshot(result.conversation_id)
    assert final.active_turn is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("immediate_replacement_retries")
@pytest.mark.parametrize(
    "resume_outcomes",
    [
        (ErrorCode.INVALID_STATE,),
        (ErrorCode.RUNTIME_START_FAILED,),
        (ErrorCode.CONVERSATION_BUSY,) * (len(REPLACEMENT_START_RETRY_DELAYS) + 1),
    ],
)
async def test_lost_session_replacement_failure_is_a_startup_failure(
    resume_outcomes: tuple[ErrorCode, ...],
) -> None:
    result = await _run_submit(_lost_submit(resume_outcomes=resume_outcomes))

    assert result.raised is None
    assert len(result.adapter.submissions) == 1
    assert result.runtime.resume_count == len(resume_outcomes)
    assert result.persistence.commands[result.command.id].status is CommandStatus.SETTLED
    [ended] = [p for p in await result.payloads() if isinstance(p, TurnFailedPayload)]
    assert ended.error_code == resume_outcomes[-1].value
    assert not any(isinstance(p, TurnOutcomeUnknownPayload) for p in await result.payloads())
    assert any(isinstance(event.payload, TurnFailedPayload) for event in result.publisher.events)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [None, ErrorCode.INVALID_STATE, ErrorCode.STALE_OWNER])
async def test_lost_session_replacement_leaves_the_turn_for_recovery(
    code: ErrorCode | None,
) -> None:
    stale = code is ErrorCode.STALE_OWNER
    case = _lost_submit(resume_outcomes=(code,))
    if not stale:
        case.runtime.while_resuming = case.processor.begin_shutdown
    result = await _run_submit(case, handle_stale_owner=stale)

    assert result.raised is None
    assert result.runtime.let_go_reasons == (["stale_owner"] if stale else [])
    assert len(result.adapter.submissions) == 1
    assert result.persistence.commands[result.command.id].status is CommandStatus.DELIVERY_STARTED
    assert not any(
        isinstance(p, TurnOutcomeUnknownPayload | TurnFailedPayload)
        for p in await result.payloads()
    )


@pytest.mark.asyncio
async def test_a_submit_failing_while_the_worker_drains_is_left_for_recovery() -> None:
    """A worker letting the conversation go abandons no turn: the shutdown
    pass or the conversation's next owner settles the delivery."""
    failed = await _submit_failing_with(
        SplitDeliveryUncertain(ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502"),
        draining=True,
    )

    final = await failed.persistence.get_worker_snapshot(failed.conversation_id)
    assert final.active_turn is not None
    assert failed.persistence.commands[failed.command.id].status is CommandStatus.DELIVERY_STARTED
    assert failed.runtime.managed is not None
    assert not failed.publisher.events
