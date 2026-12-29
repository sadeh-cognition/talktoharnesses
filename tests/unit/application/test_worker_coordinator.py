"""Minimal WorkerCoordinator tests (SQLite singleton refuse + recovery apply paths)."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from tests.runtime.fakes import FollowingAdapter, ResumingSdkAdapter
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import RecordingPublisher

from talktoharnesses.application.command_processor import CommandProcessor
from talktoharnesses.application.persistence import ConversationLease, RecoveryAttempt, WorkerFence
from talktoharnesses.application.recovery import RecoveryDecision, RecoveryDecisionKind
from talktoharnesses.application.worker_coordinator import WorkerCoordinator, _Recovered
from talktoharnesses.domain.enums import (
    CommandKind,
    CommandStatus,
    ConversationStatus,
    ErrorCode,
    HarnessKind,
    ObservedDeliveryPhase,
    RecoveryAction,
    RecoveryReasonCode,
    RecoveryResultCode,
    RecoveryTrigger,
    TurnStatus,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    HarnessCapabilities,
    HarnessConfiguration,
    LaunchSnapshot,
    SplitStreamCursor,
    SubmitTurnPayload,
    Turn,
)
from talktoharnesses.domain.transitions import new_conversation_state, submit_turn
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import ManagedRuntime, RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy
from talktoharnesses.runtime.split_sessions import Reattach


def _now() -> datetime:
    return datetime(2026, 8, 9, 12, 0, tzinfo=UTC)


def _coordinator(
    persistence: MemoryPersistence | None = None,
    *,
    policy: RuntimePolicy | None = None,
) -> tuple[WorkerCoordinator, MemoryPersistence, RuntimeManager]:
    p = persistence or MemoryPersistence()
    policy = policy or RuntimePolicy()
    registry = AdapterRegistry()
    publisher = RecordingPublisher()
    runtime = RuntimeManager(p, registry, clock=_now, policy=policy)
    processor = CommandProcessor(p, publisher, runtime, clock=_now)  # type: ignore[arg-type]
    coordinator = WorkerCoordinator(
        p,
        runtime,
        publisher,  # type: ignore[arg-type]
        processor,
        _now,
        policy,
        database_system="sqlite",
    )
    return coordinator, p, runtime


def _launch(*, supports_resume: bool = True) -> LaunchSnapshot:
    return LaunchSnapshot(
        resolved_executable="/bin/true",
        harness_version="1.0.0",
        working_directory="/tmp/ws",
        adapter_version="0",
        capabilities=HarnessCapabilities(
            kind=HarnessKind.GROK,
            version="1.0.0",
            supports_resume=supports_resume,
        ),
    )


def _seed_live_state(
    persistence: MemoryPersistence,
    *,
    command_status: CommandStatus = CommandStatus.DELIVERED,
    native_session_id: str | None = "native-1",
    requires_recreation: bool = False,
    with_binding: bool = True,
    turn_in_flight: bool = True,
) -> tuple[UUID, UUID, UUID]:
    """A live conversation; without a turn in flight only the command stays live."""
    turn_id = uuid4()
    command_id = uuid4()
    conversation_id = uuid4()
    binding = None
    if with_binding:
        binding = ConversationHarnessBinding(
            conversation_id=conversation_id,
            kind=HarnessKind.GROK,
            configuration=HarnessConfiguration(
                kind=HarnessKind.GROK,
                working_directory="/tmp/ws",
            ),
            native_session_id=native_session_id,
            requires_session_recreation=requires_recreation,
            launch_snapshot=_launch(),
            created_at=_now(),
        )
    state = new_conversation_state(
        owner_id="owner",
        now=_now(),
        binding=binding,
        conversation_id=conversation_id,
    )
    turn = Turn(
        id=turn_id,
        conversation_id=conversation_id,
        command_id=command_id,
        status=TurnStatus.RUNNING,
        created_at=_now(),
        started_at=_now(),
    )
    command = Command(
        id=command_id,
        conversation_id=conversation_id,
        kind=CommandKind.SUBMIT_TURN,
        status=command_status,
        idempotency_key=str(uuid4()),
        target_turn_id=turn_id,
        payload=SubmitTurnPayload(prompt="hi"),
        created_at=_now(),
        delivered_at=_now() if command_status is CommandStatus.DELIVERED else None,
        delivery_started_at=(_now() if command_status is CommandStatus.DELIVERY_STARTED else None),
    )
    conversation = state.conversation.model_copy(
        update={
            "status": ConversationStatus.RUNNING,
            "active_turn_id": turn_id if turn_in_flight else None,
        }
    )
    persistence.seed(
        state.model_copy(
            update={
                "conversation": conversation,
                "active_turn": turn if turn_in_flight else None,
                "commands": {command_id: command},
            }
        )
    )
    return conversation_id, command_id, turn_id


def _own(
    coordinator: WorkerCoordinator,
    persistence: MemoryPersistence,
    conversation_id: UUID,
    *,
    worker_id: str = "worker-a",
) -> int:
    """Mark ownership without starting the heartbeat loop (avoids async teardown hangs)."""
    from talktoharnesses.application.worker_coordinator import _OwnedConversation

    coordinator._worker_id = worker_id
    coordinator._lease_healthy = True
    coordinator._heartbeat_healthy = True
    coordinator._processor.initialize_worker(worker_id)
    fence = 1
    # MemoryPersistence ownership checks use wall-clock now(), not the coordinator clock.
    persistence.ownership[conversation_id] = ConversationLease(
        worker_id,
        fence,
        datetime.now(UTC) + timedelta(hours=1),
    )
    coordinator._owned[conversation_id] = _OwnedConversation(fence=fence)
    coordinator._processor.set_fence(conversation_id, fence)
    return fence


@pytest.mark.asyncio
async def test_sqlite_singleton_refuses_second_worker() -> None:
    persistence = MemoryPersistence()
    first, _, _ = _coordinator(persistence)
    await first.acquire_and_heartbeat("worker-a")

    second, _, _ = _coordinator(persistence)
    with pytest.raises(DomainError) as exc:
        await second.acquire_and_heartbeat("worker-b")
    assert exc.value.code is ErrorCode.WORKER_LEASE_UNAVAILABLE


@pytest.mark.asyncio
async def test_same_worker_reacquire_is_idempotent() -> None:
    coordinator, _, _ = _coordinator()
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.acquire_and_heartbeat("worker-a")
    assert coordinator.worker_id == "worker-a"
    assert coordinator.heartbeat_healthy is True


@pytest.mark.asyncio
async def test_a_restart_under_the_dead_workers_id_recovers_its_conversations() -> None:
    """A restarted container's PID 1 reuses the worker id of the process that died.

    The leases that process held are still live, but no runtime of the new
    process backs them, so startup recovery must claim them instead of the
    heartbeat renewing them forever.
    """
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence)
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[cid] = ConversationLease(
        "worker-a", 1, datetime.now(UTC) + timedelta(seconds=30)
    )
    persistence.worker_leases["sqlite-supervisor"] = {
        "worker_id": "worker-a",
        "expires_at": datetime.now(UTC) + timedelta(seconds=30),
    }
    coordinator, _, runtime = _coordinator(persistence)
    runtime.split_sessions.reattach = AsyncMock(  # type: ignore[method-assign]
        return_value=Reattach.ADOPTED
    )

    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        assert cid in coordinator.owned_fences
        assert coordinator.owned_fences[cid] > 1
        assert [a.trigger for a in persistence.recovery_attempts.values()] == ["startup"]
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_initial_recovery_marks_ready_bits() -> None:
    coordinator, _, _ = _coordinator()
    await coordinator.acquire_and_heartbeat("worker-a")
    assert coordinator.ready_for_work is False
    await coordinator.run_initial_recovery()
    assert coordinator.initial_recovery_complete is True
    assert coordinator.ready_for_work is False
    await coordinator._processor.start("worker-a")
    assert coordinator.ready_for_work is True
    snap = coordinator.readiness_snapshot()
    assert snap["recovery_complete"] is True
    assert snap["worker_lease"] is True
    await coordinator._processor.stop()


async def _wait_until(condition: Callable[[], bool]) -> None:
    for _ in range(300):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _claims_enabled(coordinator: WorkerCoordinator) -> bool:
    return coordinator._processor._claims_enabled


async def _ready_worker(
    policy: RuntimePolicy,
) -> tuple[WorkerCoordinator, MemoryPersistence, RuntimeManager]:
    coordinator, persistence, runtime = _coordinator(policy=policy)
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()
    coordinator._processor.set_claims_enabled(True)
    await coordinator._processor.start("worker-a")
    assert coordinator.ready_for_work is True
    return coordinator, persistence, runtime


async def _stop_worker(coordinator: WorkerCoordinator) -> None:
    await coordinator._processor.stop()
    await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_heartbeat_reacquires_worker_lease_that_expired_while_host_slept() -> None:
    coordinator, persistence, runtime = await _ready_worker(
        RuntimePolicy(lease_renewal_interval=0.01)
    )
    close_all = AsyncMock(wraps=runtime.close_all)
    runtime.close_all = close_all  # type: ignore[method-assign]
    lease = persistence.worker_leases["sqlite-supervisor"]
    lease["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)

    await _wait_until(lambda: close_all.await_count == 1 and coordinator.ready_for_work)

    lease = persistence.worker_leases["sqlite-supervisor"]
    assert lease["worker_id"] == "worker-a"
    assert cast(datetime, lease["expires_at"]) > datetime.now(UTC)
    assert _claims_enabled(coordinator) is True
    assert runtime._shutting_down is False
    await _stop_worker(coordinator)


@pytest.mark.asyncio
async def test_shutdown_during_lease_reacquisition_keeps_claims_off() -> None:
    coordinator, persistence, _ = await _ready_worker(RuntimePolicy(lease_renewal_interval=0.01))
    acquire = persistence.acquire_worker_lease
    acquiring = asyncio.Event()
    release = asyncio.Event()

    async def slow_acquire(worker_id: str, *, lease_duration: float) -> None:
        acquiring.set()
        await release.wait()
        await acquire(worker_id, lease_duration=lease_duration)

    persistence.acquire_worker_lease = slow_acquire  # type: ignore[method-assign]
    lease = persistence.worker_leases["sqlite-supervisor"]
    lease["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    await asyncio.wait_for(acquiring.wait(), timeout=3)

    await coordinator.begin_shutdown(deadline=0)
    release.set()
    await asyncio.sleep(0.05)

    assert _claims_enabled(coordinator) is False
    assert coordinator.ready_for_work is False
    await _stop_worker(coordinator)


@pytest.mark.asyncio
async def test_heartbeat_waits_for_other_worker_lease_before_reacquiring() -> None:
    coordinator, persistence, _ = await _ready_worker(RuntimePolicy(lease_renewal_interval=0.01))
    lease = persistence.worker_leases["sqlite-supervisor"]
    lease["worker_id"] = "worker-b"
    lease["expires_at"] = datetime.now(UTC) + timedelta(minutes=1)

    await _wait_until(lambda: not coordinator.readiness_snapshot()["worker_lease"])
    await asyncio.sleep(0.05)
    assert lease["worker_id"] == "worker-b"
    assert _claims_enabled(coordinator) is False
    assert coordinator.ready_for_work is False

    lease["expires_at"] = datetime.now(UTC) - timedelta(seconds=1)
    await _wait_until(lambda: coordinator.ready_for_work)
    assert persistence.worker_leases["sqlite-supervisor"]["worker_id"] == "worker-a"
    assert _claims_enabled(coordinator) is True
    await _stop_worker(coordinator)


@pytest.mark.asyncio
async def test_apply_native_resume_success() -> None:
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock(  # type: ignore[method-assign]
        return_value=(SimpleNamespace(conversation_id=cid), RecoveryReasonCode.UNCHANGED_LAUNCH)
    )

    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=None,
        trigger=RecoveryTrigger.STARTUP,
    )
    # Resuming depends on the harness's capabilities, so the sandbox is probed.
    runtime.prepare_launch_snapshot.assert_awaited_once()
    runtime.resume_for_recovery.assert_awaited_once()
    resume_await = runtime.resume_for_recovery.await_args
    assert resume_await is not None
    assert resume_await.kwargs["lease"].fence == fence
    assert cid in coordinator.owned_fences
    # Live work without a turn in flight stays delivered after the resume.
    assert persistence.states[cid].commands[command_id].status is CommandStatus.DELIVERED


def _given_up(
    persistence: MemoryPersistence,
) -> Callable[..., Coroutine[object, object, Reattach]]:
    """A reattach as the runtime manager gives it up: the split session is
    closed and its cursor cleared from the store."""

    async def reattach(conversation_id: UUID, *args: object, **kwargs: object) -> Reattach:
        state = persistence.states[conversation_id]
        persistence.states[conversation_id] = state.model_copy(update={"split_stream": None})
        return Reattach.GIVEN_UP

    return reattach


async def _recover_with_cursor(
    *,
    cursor_binding: str,
    given_up: bool = False,
) -> tuple[MemoryPersistence, AsyncMock, AsyncMock, UUID, UUID]:
    """Recover a turn in flight; returns the reattach and probe mocks."""
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    if cursor_binding != "none":
        binding_id = state.binding.id if cursor_binding == "current" else uuid4()
        cursor = SplitStreamCursor(binding_id=binding_id, session_id=uuid4(), frame_id=4)
        persistence.states[cid] = state.model_copy(update={"split_stream": cursor})
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    probe = AsyncMock(return_value=_launch())
    runtime.prepare_launch_snapshot = probe  # type: ignore[method-assign]
    reattach = AsyncMock(
        side_effect=_given_up(persistence) if given_up else None,
        return_value=Reattach.ADOPTED,
    )
    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock()  # type: ignore[method-assign]
    await coordinator._recover_owned(cid, fence, attempt_id=None, trigger=RecoveryTrigger.STARTUP)
    # A turn in flight is never resumed natively: a fresh split session never runs it.
    runtime.resume_for_recovery.assert_not_awaited()
    return persistence, reattach, probe, cid, command_id


@pytest.mark.asyncio
async def test_recovery_reattaches_the_split_session_that_outlived_the_proxy() -> None:
    persistence, reattach, probe, cid, command_id = await _recover_with_cursor(
        cursor_binding="current"
    )

    reattach.assert_awaited_once()
    # Reattaching needs no resume support, so the sandbox is not probed.
    probe.assert_not_awaited()
    assert reattach.await_args is not None
    cursor = cast(SplitStreamCursor, reattach.await_args.args[3])
    assert cursor.frame_id == 4
    # The turn keeps running: its remaining frames replay from the split.
    state = persistence.states[cid]
    assert state.active_turn is not None
    assert state.commands[command_id].status is CommandStatus.DELIVERED


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cursor_binding", "given_up"),
    [("current", True), ("none", False), ("other", False)],
    ids=["reattach-given-up", "no-cursor", "cursor-of-another-binding"],
)
async def test_a_turn_that_cannot_be_reattached_is_settled_as_lost(
    cursor_binding: str, given_up: bool
) -> None:
    persistence, reattach, _, cid, command_id = await _recover_with_cursor(
        cursor_binding=cursor_binding, given_up=given_up
    )

    assert reattach.await_count == (1 if given_up else 0)
    state = persistence.states[cid]
    assert state.active_turn is None
    assert state.commands[command_id].status is CommandStatus.OUTCOME_UNKNOWN
    lost = [e for e in persistence.events[cid] if e.type == "turn_outcome_unknown"]
    assert [e.payload.message for e in lost] == ["turn_lost_on_restart"]  # type: ignore[union-attr]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed", "probe", "resume_error", "session_model"),
    [
        (
            {"turn_in_flight": False},
            _launch(),
            DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "resume rejected"),
            "model-2",
        ),
        ({"turn_in_flight": False}, _launch(), RuntimeError("resume boom"), None),
        ({"requires_recreation": True}, _launch(supports_resume=False), None, None),
        # supports_resume=False after a probe failure.
        ({}, RuntimeError("probe boom"), None, None),
        ({"native_session_id": None}, _launch(), None, None),
    ],
    ids=[
        "native-resume-rejected",
        "native-resume-raised",
        "binding-requires-recreation",
        "probe-failed",
        "no-native-session",
    ],
)
async def test_recovery_falls_through_to_handoff(
    seed: dict[str, Any],
    probe: LaunchSnapshot | BaseException,
    resume_error: BaseException | None,
    session_model: str | None,
) -> None:
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, **seed)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    if isinstance(probe, BaseException):
        runtime.prepare_launch_snapshot = AsyncMock(side_effect=probe)  # type: ignore[method-assign]
    else:
        runtime.prepare_launch_snapshot = AsyncMock(return_value=probe)  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock(side_effect=resume_error)  # type: ignore[method-assign]
    from tth_types.usage import SessionUsageTotals

    seed_usage = SessionUsageTotals(
        input_tokens=400,
        output_tokens=25,
        cached_input_tokens=300,
        cost="0.0042",
        currency="USD",
    )
    candidate = SimpleNamespace(
        session=SimpleNamespace(native_session_id="rotated-native", session_model=session_model),
        launch=_launch(),
    )
    runtime.recovery_handoff_fallback = AsyncMock(return_value=(candidate, seed_usage))  # type: ignore[method-assign]
    runtime.close_candidate = AsyncMock()  # type: ignore[method-assign]
    runtime.promote_candidate = AsyncMock()  # type: ignore[method-assign]

    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=None,
        trigger=RecoveryTrigger.STARTUP,
    )

    assert runtime.resume_for_recovery.await_count == (1 if resume_error is not None else 0)
    runtime.recovery_handoff_fallback.assert_awaited_once()
    # Live work is terminalized before handoff, then the session rotates.
    binding = persistence.states[cid].binding
    assert binding is not None
    assert binding.native_session_id == "rotated-native"
    # The rotated session's own model and seed usage replace the old session's.
    assert binding.session_model == session_model
    assert binding.session_usage == seed_usage


@pytest.mark.asyncio
async def test_recovery_handoff_follows_the_candidate_under_the_recovery_fence(
    tmp_path: Path,
) -> None:
    coordinator, persistence, runtime = _coordinator()
    cid, _, _ = _seed_live_state(persistence, requires_recreation=True)
    state = await persistence.get_worker_snapshot(cid)
    assert state.binding is not None
    config = state.binding.configuration.model_copy(update={"working_directory": str(tmp_path)})
    state = state.model_copy(
        update={"binding": state.binding.model_copy(update={"configuration": config})}
    )
    queued = submit_turn(state, now=_now(), prompt="next", idempotency_key="next")
    persistence.seed(queued.state)

    lease = WorkerFence(worker_id="worker-a", fence=1)
    persistence.ownership[cid] = ConversationLease(
        lease.worker_id, lease.fence, datetime.now(UTC) + timedelta(hours=1)
    )
    processor = coordinator._processor
    processor.initialize_worker(lease.worker_id)
    assert processor.worker_fence(cid) is None
    adapter = FollowingAdapter(HarnessKind.GROK)
    observed_fences: list[WorkerFence | None] = []
    adapter.on_follow = lambda session: observed_fences.append(
        processor.worker_fence(session.conversation_id)
    )
    runtime._registry.register(HarnessKind.GROK, lambda: adapter)  # type: ignore[arg-type]
    decision = RecoveryDecision(
        kind=RecoveryDecisionKind.HANDOFF_FALLBACK,
        action=RecoveryAction.HANDOFF_FALLBACK,
        reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
        observed_delivery_phase=ObservedDeliveryPhase.DELIVERED,
    )
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    try:
        # A pump that subscribes immediately must already have the recovery fence.
        loop.set_task_factory(asyncio.eager_task_factory)  # type: ignore[attr-defined]
        await coordinator._executor.apply_handoff_fallback(
            queued.state, decision, lease=lease, attempt_id=None, trigger=RecoveryTrigger.STARTUP
        )
        await asyncio.wait_for(adapter.subscribed.wait(), timeout=1)
        assert observed_fences == [lease]
        promoted = runtime.get_runtime(cid)
        assert promoted is not None
        assert adapter.sessions[-1] == promoted.session
    finally:
        loop.set_task_factory(previous_factory)
        await processor.stop()
        await runtime.shutdown()


@pytest.mark.asyncio
async def test_apply_outcome_unknown_marks_command() -> None:
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(
        persistence,
        command_status=CommandStatus.DELIVERY_STARTED,
    )
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]

    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=None,
        trigger=RecoveryTrigger.TAKEOVER,
    )
    assert persistence.states[cid].commands[command_id].status is CommandStatus.OUTCOME_UNKNOWN
    assert persistence.states[cid].active_turn is None


@pytest.mark.asyncio
async def test_handoff_fallback_without_binding_fails_attempt() -> None:
    persistence = MemoryPersistence()
    cid, command_id, turn_id = _seed_live_state(persistence, with_binding=False)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    attempt_id = uuid4()
    persistence.recovery_attempts[attempt_id] = RecoveryAttempt(
        id=attempt_id,
        conversation_id=cid,
        binding_id=uuid4(),
        command_id=command_id,
        turn_id=turn_id,
        worker_id="worker-a",
        fence=fence,
        trigger=RecoveryTrigger.STARTUP,
        observed_delivery_phase=ObservedDeliveryPhase.NONE,
        action=RecoveryAction.HANDOFF_FALLBACK,
        result=None,
        reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
        started_at=_now(),
        completed_at=None,
    )
    runtime.recovery_handoff_fallback = AsyncMock()  # type: ignore[method-assign]
    # Force handoff path directly: no binding => failed attempt.
    state = await persistence.get_worker_snapshot(cid)
    from talktoharnesses.application.persistence_types import WorkerFence
    from talktoharnesses.application.recovery import RecoveryDecision, RecoveryDecisionKind

    await coordinator._executor.apply_decision(
        state,
        RecoveryDecision(
            kind=RecoveryDecisionKind.HANDOFF_FALLBACK,
            action=RecoveryAction.HANDOFF_FALLBACK,
            reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
            observed_delivery_phase=ObservedDeliveryPhase.NONE,
            command_id=command_id,
            turn_id=turn_id,
        ),
        lease=WorkerFence(worker_id="worker-a", fence=fence),
        attempt_id=attempt_id,
        trigger=RecoveryTrigger.STARTUP,
    )
    assert persistence.recovery_attempts[attempt_id].result == RecoveryResultCode.FAILED.value
    runtime.recovery_handoff_fallback.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_resume_stale_owner_drops_lease() -> None:
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock(  # type: ignore[method-assign]
        side_effect=DomainError(ErrorCode.STALE_OWNER, "stale")
    )
    let_go = AsyncMock()
    runtime.split_sessions.let_go = let_go  # type: ignore[method-assign]

    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=None,
        trigger=RecoveryTrigger.STARTUP,
    )
    assert cid not in coordinator.owned_fences
    let_go.assert_awaited_once_with(cid, reason="lease_lost")


@pytest.mark.asyncio
async def test_apply_no_action_and_reclaim_complete_attempts() -> None:
    persistence = MemoryPersistence()
    cid, command_id, turn_id = _seed_live_state(persistence)
    # Idle conversation with accepted command → leave claimable / no action paths.
    state = persistence.states[cid]
    persistence.states[cid] = state.model_copy(
        update={
            "active_turn": None,
            "conversation": state.conversation.model_copy(
                update={
                    "status": ConversationStatus.IDLE,
                    "active_turn_id": None,
                }
            ),
            "commands": {
                command_id: state.commands[command_id].model_copy(
                    update={
                        "status": CommandStatus.ACCEPTED,
                        "delivered_at": None,
                        "target_turn_id": None,
                    }
                )
            },
        }
    )
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    attempt_id = uuid4()
    persistence.recovery_attempts[attempt_id] = RecoveryAttempt(
        id=attempt_id,
        conversation_id=cid,
        binding_id=state.binding.id if state.binding else uuid4(),
        command_id=command_id,
        turn_id=turn_id,
        worker_id="worker-a",
        fence=fence,
        trigger=RecoveryTrigger.STARTUP,
        observed_delivery_phase=ObservedDeliveryPhase.NONE,
        action=RecoveryAction.NO_ACTION,
        result=None,
        reason_code=RecoveryReasonCode.NO_ACTION,
        started_at=_now(),
        completed_at=None,
    )
    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=attempt_id,
        trigger=RecoveryTrigger.STARTUP,
    )
    assert persistence.recovery_attempts[attempt_id].result in {
        RecoveryResultCode.NO_ACTION.value,
        RecoveryResultCode.SUCCESS.value,
    }


@pytest.mark.asyncio
async def test_handoff_fallback_failure_when_candidate_rejected() -> None:
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, requires_recreation=True)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch(supports_resume=False))  # type: ignore[method-assign]
    runtime.recovery_handoff_fallback = AsyncMock(return_value=None)  # type: ignore[method-assign]
    attempt_id = uuid4()
    binding_id = persistence.states[cid].binding.id  # type: ignore[union-attr]
    persistence.recovery_attempts[attempt_id] = RecoveryAttempt(
        id=attempt_id,
        conversation_id=cid,
        binding_id=binding_id,
        command_id=None,
        turn_id=None,
        worker_id="worker-a",
        fence=fence,
        trigger=RecoveryTrigger.STARTUP,
        observed_delivery_phase=ObservedDeliveryPhase.NONE,
        action=RecoveryAction.HANDOFF_FALLBACK,
        result=None,
        reason_code=RecoveryReasonCode.RECOVERY_FALLBACK,
        started_at=_now(),
        completed_at=None,
    )
    await coordinator._recover_owned(
        cid,
        fence,
        attempt_id=attempt_id,
        trigger=RecoveryTrigger.STARTUP,
    )
    assert persistence.recovery_attempts[attempt_id].result == RecoveryResultCode.FAILED.value


@pytest.mark.asyncio
async def test_begin_shutdown_terminalizes_inflight_delivery() -> None:
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(
        persistence,
        command_status=CommandStatus.DELIVERY_STARTED,
    )
    coordinator, _, runtime = _coordinator(persistence)
    _own(coordinator, persistence, cid)
    runtime.close = AsyncMock()  # type: ignore[method-assign]
    await coordinator.begin_shutdown(deadline=0.0)
    assert coordinator.draining is True
    assert persistence.states[cid].commands[command_id].status is CommandStatus.OUTCOME_UNKNOWN
    await coordinator.finish_shutdown()
    assert coordinator.heartbeat_healthy is False


@pytest.mark.asyncio
async def test_release_undelivered_claims_and_worker_lease_lost() -> None:
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(
        persistence,
        command_status=CommandStatus.CLAIMED,
    )
    state = persistence.states[cid]
    cmd = state.commands[command_id].model_copy(
        update={
            "status": CommandStatus.CLAIMED,
            "worker_id": "worker-a",
            "delivery_started_at": None,
            "lease_expires_at": _now() + timedelta(minutes=1),
        }
    )
    persistence.states[cid] = state.model_copy(update={"commands": {command_id: cmd}})
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    coordinator._worker_id = "worker-a"
    await coordinator._release_undelivered_claims()
    released = persistence.states[cid].commands[command_id]
    assert released.status is CommandStatus.ACCEPTED
    assert released.worker_id is None

    calls: list[str] = []

    async def let_go(conversation_id: UUID, *, reason: str) -> None:
        calls.append("let_go")

    runtime.split_sessions.let_go = let_go  # type: ignore[method-assign]
    runtime.split_sessions.detach_continuing = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda: calls.append("detach")
    )
    runtime.close_all = AsyncMock(side_effect=lambda **k: calls.append("close_all"))  # type: ignore[method-assign]
    from talktoharnesses.application.worker_coordinator import _OwnedConversation

    coordinator._owned[cid] = _OwnedConversation(fence=fence)
    await coordinator._on_worker_lease_lost()
    assert coordinator._lease_healthy is False
    assert cid not in coordinator.owned_fences
    # Turns in flight are let go of before anything is closed, all in one go.
    assert calls == ["detach", "close_all"]
    # Nothing the command worker started may write under the lost lease.
    with pytest.raises(DomainError) as exc:
        coordinator._processor.worker_fence(cid)
    assert exc.value.code is ErrorCode.STALE_OWNER


@pytest.mark.asyncio
async def test_idle_conversation_recovery_does_not_probe_its_sandbox() -> None:
    persistence = MemoryPersistence()
    conversation_id = uuid4()
    binding = ConversationHarnessBinding(
        conversation_id=conversation_id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws"),
        native_session_id="native-1",
        launch_snapshot=_launch(),
        created_at=_now(),
    )
    persistence.seed(
        new_conversation_state(
            owner_id="owner", now=_now(), binding=binding, conversation_id=conversation_id
        )
    )
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, conversation_id)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]

    await coordinator._recover_owned(
        conversation_id, fence, attempt_id=None, trigger=RecoveryTrigger.TAKEOVER
    )

    # Probing prepares the sandbox; an idle conversation must not restart it.
    runtime.prepare_launch_snapshot.assert_not_awaited()


class _BlockedClaims:
    """Stands in for claiming expired conversations; blocks until released."""

    def __init__(self) -> None:
        self.calls = 0
        self.claiming = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(
        self, worker_id: str, limit: int, *, lease_duration: float, trigger: RecoveryTrigger
    ) -> list[object]:
        self.calls += 1
        self.claiming.set()
        await self.release.wait()
        return []


async def _started_worker(policy: RuntimePolicy) -> tuple[WorkerCoordinator, MemoryPersistence]:
    """A worker past startup recovery, so its heartbeat runs takeover recovery."""
    coordinator, persistence, _ = _coordinator(policy=policy)
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()
    return coordinator, persistence


@pytest.mark.asyncio
async def test_heartbeat_keeps_renewing_while_a_recovery_runs() -> None:
    coordinator, persistence = await _started_worker(RuntimePolicy(lease_renewal_interval=0.01))
    claims = _BlockedClaims()
    persistence.claim_expired_conversations = claims  # type: ignore[method-assign]
    renew = AsyncMock(wraps=persistence.renew_worker_lease)
    persistence.renew_worker_lease = renew  # type: ignore[method-assign]
    await asyncio.wait_for(claims.claiming.wait(), timeout=3)
    renewed = renew.await_count

    # A recovery longer than a lease must not stop the renewals that keep
    # the leases it claims, and the heartbeat starts no second recovery.
    await _wait_until(lambda: renew.await_count >= renewed + 3)
    assert claims.calls == 1
    recovery = coordinator._recovery_task
    assert recovery is not None

    await coordinator.finish_shutdown()
    assert recovery.cancelled()


@pytest.mark.asyncio
async def test_losing_the_worker_lease_stops_a_running_recovery() -> None:
    coordinator, persistence = await _started_worker(RuntimePolicy(lease_renewal_interval=0.01))
    claims = _BlockedClaims()
    persistence.claim_expired_conversations = claims  # type: ignore[method-assign]
    await asyncio.wait_for(claims.claiming.wait(), timeout=3)
    recovery = coordinator._recovery_task
    assert recovery is not None

    await coordinator._on_worker_lease_lost()

    assert recovery.cancelled()
    await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_heartbeat_starts_takeover_recovery_only_after_startup_recovery() -> None:
    coordinator, persistence, _ = _coordinator(policy=RuntimePolicy(lease_renewal_interval=0.01))
    claim = persistence.claim_expired_conversations
    triggers: list[RecoveryTrigger] = []

    async def recording_claim(
        worker_id: str, limit: int, *, lease_duration: float, trigger: RecoveryTrigger
    ) -> Sequence[object]:
        triggers.append(trigger)
        return await claim(worker_id, limit, lease_duration=lease_duration, trigger=trigger)

    persistence.claim_expired_conversations = recording_claim  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")
    await asyncio.sleep(0.05)
    # Startup recovery claims first, so nothing races it for capacity.
    assert triggers == []

    await coordinator.run_initial_recovery()
    await _wait_until(lambda: RecoveryTrigger.TAKEOVER in triggers)

    assert triggers[0] is RecoveryTrigger.STARTUP
    await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_drain_stops_recovery_between_batches() -> None:
    coordinator, persistence, _ = _coordinator()
    coordinator._worker_id = "worker-a"
    coordinator._processor.initialize_worker("worker-a")
    claim = AsyncMock(
        return_value=[SimpleNamespace(conversation_id=uuid4(), fence=1, recovery_attempt_id=None)]
    )
    persistence.claim_expired_conversations = claim  # type: ignore[method-assign]

    async def shutdown_begins(*args: object, **kwargs: object) -> None:
        coordinator._draining = True

    coordinator._recover_without_sandbox = shutdown_begins  # type: ignore[method-assign]

    await coordinator._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)

    claim.assert_awaited_once()
    assert coordinator.initial_recovery_complete is False


def _seed_turn_with_cursor(persistence: MemoryPersistence) -> UUID:
    """A turn in flight whose split session the previous proxy was reading."""
    cid, _, _ = _seed_live_state(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    cursor = SplitStreamCursor(binding_id=state.binding.id, session_id=uuid4(), frame_id=4)
    persistence.states[cid] = state.model_copy(update={"split_stream": cursor})
    return cid


def _lost_turn_messages(persistence: MemoryPersistence, cid: UUID) -> list[str | None]:
    return [
        e.payload.message  # type: ignore[union-attr]
        for e in persistence.events.get(cid, [])
        if e.type == "turn_outcome_unknown"
    ]


@pytest.mark.asyncio
async def test_every_turn_is_reattached_before_any_sandbox_is_prepared() -> None:
    """A split session waits only its detach grace for the proxy to come back.

    On 2026-11-12 the first conversation's reattach failed and its fallback
    probed the sandbox, which built an image for two minutes; the other
    conversations' reattaches waited behind it and found their sessions gone.
    """
    persistence = MemoryPersistence()
    conversations = sorted(_seed_turn_with_cursor(persistence) for _ in range(3))
    # Claims come in conversation order: the first one's session is gone.
    gone = conversations[0]
    coordinator, _, runtime = _coordinator(persistence)
    order: list[tuple[str, UUID]] = []

    give_up = _given_up(persistence)

    async def reattach(conversation_id: UUID, *args: object, **kwargs: object) -> object:
        order.append(("reattach", conversation_id))
        if conversation_id == gone:
            return await give_up(conversation_id)
        return Reattach.ADOPTED

    async def probe(configuration: HarnessConfiguration) -> LaunchSnapshot:
        order.append(("prepare", gone))
        return _launch()

    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    runtime.prepare_launch_snapshot = probe  # type: ignore[method-assign]

    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        # Each turn is reattached to once, and all of them before the sandbox
        # of the one that failed is prepared.
        assert sorted(order[:3]) == [("reattach", cid) for cid in conversations]
        assert order[3:] == [("prepare", gone)]
        assert _lost_turn_messages(persistence, gone) == ["turn_lost_on_restart"]
        for cid in conversations[1:]:
            assert persistence.states[cid].active_turn is not None
            assert _lost_turn_messages(persistence, cid) == []
        assert coordinator.initial_recovery_complete is True
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_slow_reattach_does_not_hold_up_the_others() -> None:
    persistence = MemoryPersistence()
    conversations = sorted(_seed_turn_with_cursor(persistence) for _ in range(2))
    slow, quick = conversations
    coordinator, _, runtime = _coordinator(persistence)
    release = asyncio.Event()
    reattached: list[UUID] = []

    async def reattach(conversation_id: UUID, *args: object, **kwargs: object) -> object:
        if conversation_id == slow:
            await release.wait()
        reattached.append(conversation_id)
        return Reattach.ADOPTED

    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")
    recovery = asyncio.create_task(coordinator.run_initial_recovery())

    try:
        await _wait_until(lambda: reattached == [quick])
        assert not recovery.done()
        release.set()
        await asyncio.wait_for(recovery, timeout=3)
        assert reattached == [quick, slow]
    finally:
        release.set()
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_conversations_waiting_for_their_sandbox_count_against_capacity() -> None:
    """A conversation left for the sandbox pass may still need a runtime."""
    persistence = MemoryPersistence()
    # No turn in flight: each resumes natively, which starts a session.
    conversations = [_seed_live_state(persistence, turn_in_flight=False)[0] for _ in range(3)]
    coordinator, _, runtime = _coordinator(persistence, policy=RuntimePolicy(max_runtimes=2))
    claim = persistence.claim_expired_conversations
    limits: list[int] = []

    async def recording_claim(
        worker_id: str, limit: int, *, lease_duration: float, trigger: RecoveryTrigger
    ) -> Sequence[object]:
        limits.append(limit)
        return await claim(worker_id, limit, lease_duration=lease_duration, trigger=trigger)

    persistence.claim_expired_conversations = recording_claim  # type: ignore[method-assign]
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    resumed: list[UUID] = []

    async def resume(conversation_id: UUID, *args: object, **kwargs: object) -> object:
        resumed.append(conversation_id)
        return SimpleNamespace(conversation_id=conversation_id), RecoveryReasonCode.UNCHANGED_LAUNCH

    runtime.resume_for_recovery = resume  # type: ignore[method-assign]

    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        # Two claimed and left waiting fill the capacity: they are recovered
        # before the third is claimed. The doubles install no runtime, so the
        # capacity is free again afterwards.
        assert limits[:2] == [2, 2]
        assert sorted(resumed) == sorted(conversations)
        assert resumed[:2] == sorted(conversations)[:2]
        assert coordinator.initial_recovery_complete is True
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("cursor", "status"),
    [
        ("committed", CommandStatus.DELIVERED),
        ("none", CommandStatus.OUTCOME_UNKNOWN),
        ("of-another-session", CommandStatus.OUTCOME_UNKNOWN),
    ],
    ids=["reattachable", "no-cursor", "runtime-holds-another-session"],
)
async def test_begin_shutdown_leaves_a_reattachable_turn_for_the_next_process(
    cursor: str, status: CommandStatus
) -> None:
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    committed = SplitStreamCursor(binding_id=state.binding.id, session_id=uuid4(), frame_id=4)
    if cursor != "none":
        persistence.states[cid] = state.model_copy(update={"split_stream": committed})
    coordinator, _, runtime = _coordinator(persistence)
    _own(coordinator, persistence, cid)
    if cursor == "of-another-session":
        # A session a rotation or a handoff installed has no cursor until its
        # first event batch: the committed one names its predecessor, so the
        # runtime manager will close this session, not detach from it. The
        # coordinator must hear the same answer, or nothing settles the turn.
        adapter = _SplitSessionAdapter()
        adapter.cursor = committed.model_copy(update={"session_id": uuid4(), "frame_id": 0})
        runtime._runtimes[cid] = cast(
            ManagedRuntime, SimpleNamespace(closing=False, closed=False, adapter=adapter)
        )

    try:
        await coordinator.begin_shutdown(deadline=0.0)

        # The harness runs in the split: settling a turn the next process can
        # reattach to would throw its work away.
        continues = cursor == "committed"
        assert await runtime.split_sessions.continues(cid) is continues
        assert persistence.states[cid].commands[command_id].status is status
        assert (persistence.states[cid].active_turn is not None) is continues
    finally:
        runtime._runtimes.clear()
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_lost_turn_in_a_sandbox_that_is_not_ready_keeps_its_native_session() -> None:
    """A sandbox being built, or waiting to be replaced, cannot be probed.

    Reading that as "the harness cannot resume" sent the lost turn down the
    handoff path, which failed in the same sandbox and marked the binding for
    a fresh session.
    """
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(  # type: ignore[method-assign]
        side_effect=DomainError(ErrorCode.SANDBOX_PREPARING, "sandbox is being prepared")
    )
    runtime.recovery_handoff_fallback = AsyncMock()  # type: ignore[method-assign]

    await coordinator._recover_owned(cid, fence, attempt_id=None, trigger=RecoveryTrigger.STARTUP)

    # The session's own launch recorded that its harness resumes.
    runtime.recovery_handoff_fallback.assert_not_awaited()
    assert persistence.states[cid].commands[command_id].status is CommandStatus.OUTCOME_UNKNOWN
    assert _lost_turn_messages(persistence, cid) == ["turn_lost_on_restart"]
    binding = persistence.states[cid].binding
    assert binding is not None and binding.requires_session_recreation is False


def _sandbox_preparing() -> DomainError:
    return DomainError(ErrorCode.SANDBOX_PREPARING, "sandbox still runs 2 split session(s)")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["native-resume", "handoff"])
async def test_recovery_waits_for_a_sandbox_that_is_not_ready(decision: str) -> None:
    """Live work without a turn in flight is recovered by starting a session.

    A sandbox that is built, or that waits for its sessions to end before it
    is replaced, refuses that start for as long as a turn runs there. Until
    2026-11-13 recovery read the refusal as the harness rejecting the session:
    the native resume fell back to a handoff, which failed in the same sandbox
    and marked the binding for a fresh session.
    """
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    resumes = decision == "native-resume"
    runtime.prepare_launch_snapshot = AsyncMock(  # type: ignore[method-assign]
        return_value=_launch(supports_resume=resumes)
    )
    ready = False
    starts: list[str] = []

    async def resume(conversation_id: UUID, *args: object, **kwargs: object) -> object:
        starts.append("resume")
        if not ready:
            raise _sandbox_preparing()
        return SimpleNamespace(conversation_id=conversation_id), RecoveryReasonCode.UNCHANGED_LAUNCH

    async def start_candidate(**kwargs: object) -> object:
        starts.append("candidate")
        raise _sandbox_preparing()

    runtime.resume_for_recovery = resume  # type: ignore[method-assign]
    runtime.start_candidate = start_candidate  # type: ignore[method-assign]

    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        assert starts == ["resume" if resumes else "candidate"]
        # Startup does not wait for the sandbox, and the conversation keeps
        # its slot, its lease and its native session meanwhile.
        assert coordinator.initial_recovery_complete is True
        assert list(coordinator.waiting_conversations) == [cid]
        assert cid in coordinator.owned_fences
        binding = persistence.states[cid].binding
        assert binding is not None and binding.requires_session_recreation is False
        assert persistence.states[cid].commands[command_id].status is CommandStatus.DELIVERED
        assert [a.result for a in persistence.recovery_attempts.values()] == [None]

        if resumes:
            # The recovery a later heartbeat starts finds the sandbox ready.
            ready = True
            await coordinator._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)
            assert starts == ["resume", "resume"]
            assert coordinator.waiting_conversations == {}
            assert [a.result for a in persistence.recovery_attempts.values()] == ["success"]
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_waiting_conversation_whose_session_a_command_started_is_left_alone() -> None:
    """Commands are claimed while a conversation waits for its sandbox.

    Recovering it once a command started its session would start a second
    session for the conversation.
    """
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    resume = AsyncMock(side_effect=_sandbox_preparing())
    runtime.resume_for_recovery = resume  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        assert list(coordinator.waiting_conversations) == [cid]
        runtime._runtimes[cid] = cast(
            ManagedRuntime, SimpleNamespace(closing=False, closed=False, adapter=None)
        )
        await coordinator._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)

        resume.assert_awaited_once()
        assert coordinator.waiting_conversations == {}
        assert [a.result for a in persistence.recovery_attempts.values()] == ["no_action"]
    finally:
        runtime._runtimes.clear()
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_turn_left_on_its_split_is_reattached_to_by_a_later_recovery() -> None:
    """Only a reattach the split gave up is decided again.

    One that is left (no runtime slot, a manager that is shutting down, a
    write that did not go through) says nothing about the session. Until
    2026-11-13 such a refusal failed the recovery for good: the turn stayed in
    flight with no runtime, and nothing claimed the conversation again.
    """
    persistence = MemoryPersistence()
    cid = _seed_turn_with_cursor(persistence)
    coordinator, _, runtime = _coordinator(persistence)
    reattach = AsyncMock(side_effect=[Reattach.LEFT, Reattach.ADOPTED])
    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        # Left as it was, cursor included, and neither settled nor failed.
        state = persistence.states[cid]
        assert state.active_turn is not None and state.split_stream is not None
        assert _lost_turn_messages(persistence, cid) == []
        assert list(coordinator.waiting_conversations) == [cid]
        assert [a.result for a in persistence.recovery_attempts.values()] == [None]
        # The sandbox is never prepared for a turn that may still run.
        runtime.prepare_launch_snapshot.assert_not_awaited()

        await coordinator._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)

        assert reattach.await_count == 2
        assert coordinator.waiting_conversations == {}
        assert persistence.states[cid].active_turn is not None
        assert [a.result for a in persistence.recovery_attempts.values()] == ["success"]
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_reattach_given_up_is_decided_again_once_and_without_its_cursor() -> None:
    """A session given up is closed, so its turn is lost whatever the store
    still says of its cursor: decided again once, never in a loop."""
    persistence = MemoryPersistence()
    cid = _seed_turn_with_cursor(persistence)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    # Gives up without clearing the cursor, as no runtime manager does.
    reattach = AsyncMock(return_value=Reattach.GIVEN_UP)
    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]

    recovered = await coordinator._recover_owned(
        cid, fence, attempt_id=None, trigger=RecoveryTrigger.STARTUP
    )

    assert recovered is _Recovered.DONE
    reattach.assert_awaited_once()
    assert persistence.states[cid].active_turn is None
    assert _lost_turn_messages(persistence, cid) == ["turn_lost_on_restart"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["of-the-new-session", "none"])
async def test_a_lost_turn_is_settled_beside_the_session_a_command_started(cursor: str) -> None:
    """A command that starts a session replaces the split session of a turn
    in flight, so that turn is lost.

    Until 2026-11-13 the recovery of a waiting conversation that had a runtime
    again was completed without a decision: the turn stayed ``running`` on a
    session that never ran it, and the cursor that session committed made the
    next restart reattach to it.
    """
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence)
    coordinator, _, runtime = _coordinator(persistence)
    reattach = AsyncMock()
    runtime.split_sessions.reattach = reattach  # type: ignore[method-assign]
    runtime.recovery_handoff_fallback = AsyncMock()  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock()  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")

    async def command_starts_a_session(*args: object, **kwargs: object) -> _Recovered:
        """The first pass leaves the conversation waiting; a command's
        session start gets in before the pass that would go on."""
        state = persistence.states[cid]
        assert state.binding is not None
        if cursor == "of-the-new-session":
            # A session's start commits the cursor of its split session.
            started = SplitStreamCursor(binding_id=state.binding.id, session_id=uuid4())
            persistence.states[cid] = state.model_copy(update={"split_stream": started})
        runtime._runtimes[cid] = cast(
            ManagedRuntime, SimpleNamespace(closing=False, closed=False, adapter=None)
        )
        return _Recovered.NEEDS_SANDBOX

    coordinator._recover_without_sandbox = command_starts_a_session  # type: ignore[method-assign]
    await coordinator.run_initial_recovery()

    try:
        assert coordinator.waiting_conversations == {}
        assert persistence.states[cid].active_turn is None
        assert _lost_turn_messages(persistence, cid) == ["turn_lost_on_restart"]
        # No second session is started, the turn is not reattached to on a
        # session that never ran it, and the session there is left alone.
        runtime.recovery_handoff_fallback.assert_not_awaited()
        runtime.resume_for_recovery.assert_not_awaited()
        reattach.assert_not_awaited()
        assert cid in runtime._runtimes
    finally:
        runtime._runtimes.clear()
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
async def test_a_handoff_goes_on_once_its_sandbox_is_ready() -> None:
    """A handoff settles the turn before it starts its session.

    A sandbox that is not ready parks it after the settling. Until 2026-11-13
    the next pass decided again, found nothing live, and completed the
    recovery: the handoff never ran, and the next command resumed a native
    session recovery had judged not resumable.
    """
    persistence = MemoryPersistence()
    cid, command_id, _ = _seed_live_state(persistence, requires_recreation=True)
    coordinator, _, runtime = _coordinator(persistence)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    candidate = SimpleNamespace(
        session=SimpleNamespace(native_session_id="rotated-native", session_model=None),
        launch=_launch(),
    )
    handoff = AsyncMock(side_effect=[_sandbox_preparing(), (candidate, None)])
    runtime.recovery_handoff_fallback = handoff  # type: ignore[method-assign]
    runtime.close_candidate = AsyncMock()  # type: ignore[method-assign]
    runtime.promote_candidate = AsyncMock()  # type: ignore[method-assign]
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        # The lost turn does not wait for the sandbox to be settled.
        assert persistence.states[cid].active_turn is None
        assert persistence.states[cid].commands[command_id].status is CommandStatus.OUTCOME_UNKNOWN
        assert list(coordinator.waiting_conversations) == [cid]
        assert [a.result for a in persistence.recovery_attempts.values()] == [None]

        await coordinator._recover_until_empty(trigger=RecoveryTrigger.TAKEOVER)

        assert handoff.await_count == 2
        assert coordinator.waiting_conversations == {}
        binding = persistence.states[cid].binding
        assert binding is not None and binding.native_session_id == "rotated-native"
        assert [a.result for a in persistence.recovery_attempts.values()] == ["success"]
    finally:
        await coordinator.finish_shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code",
    [ErrorCode.CONVERSATION_BUSY, ErrorCode.OPTIMISTIC_CONFLICT],
    ids=["no-runtime-slot", "version-moved"],
)
async def test_a_native_resume_that_was_not_attempted_is_not_a_rejection(code: ErrorCode) -> None:
    """Falling back to a handoff is for a harness that rejected the session."""
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    fence = _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock(  # type: ignore[method-assign]
        side_effect=DomainError(code, "not attempted")
    )
    runtime.recovery_handoff_fallback = AsyncMock()  # type: ignore[method-assign]

    recovered = await coordinator._recover_owned(
        cid, fence, attempt_id=None, trigger=RecoveryTrigger.TAKEOVER
    )

    assert recovered is _Recovered.PARKED
    runtime.recovery_handoff_fallback.assert_not_awaited()
    binding = persistence.states[cid].binding
    assert binding is not None and binding.requires_session_recreation is False


@pytest.mark.asyncio
async def test_a_conversation_owned_before_startup_recovery_waits_for_its_sandbox_too() -> None:
    """What startup recovery does not claim it inspects, and may have to park."""
    persistence = MemoryPersistence()
    cid, _, _ = _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence)
    _own(coordinator, persistence, cid)
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    resume = AsyncMock(side_effect=_sandbox_preparing())
    runtime.resume_for_recovery = resume  # type: ignore[method-assign]

    await coordinator.run_initial_recovery()

    resume.assert_awaited_once()
    assert list(coordinator.waiting_conversations) == [cid]


@pytest.mark.asyncio
async def test_parked_conversations_that_hold_the_capacity_do_not_keep_the_worker_unready() -> None:
    """A conversation waits for its sandbox for as long as turns run there.

    Counting it against capacity left no room to claim the rest, and until
    2026-11-13 a recovery that ended for lack of room never counted as
    complete: the worker refused prompts and interrupts for that long.
    """
    persistence = MemoryPersistence()
    for _ in range(2):
        _seed_live_state(persistence, turn_in_flight=False)
    coordinator, _, runtime = _coordinator(persistence, policy=RuntimePolicy(max_runtimes=1))
    runtime.prepare_launch_snapshot = AsyncMock(return_value=_launch())  # type: ignore[method-assign]
    runtime.resume_for_recovery = AsyncMock(side_effect=_sandbox_preparing())  # type: ignore[method-assign]

    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()

    try:
        # One is parked and holds the only slot; the other is still to claim.
        assert len(coordinator.waiting_conversations) == 1
        assert len(coordinator.owned_fences) == 1
        assert coordinator.initial_recovery_complete is True
    finally:
        await coordinator.finish_shutdown()


class _SplitSessionAdapter(ResumingSdkAdapter):
    """A split session the proxy reads; its stream stays open until it is let go of."""

    kind = HarnessKind.GROK
    made: list[_SplitSessionAdapter] = []

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.cursor: SplitStreamCursor | None = None
        self.detached = False
        type(self).made.append(self)

    def import_seen(self, native_ids: frozenset[str], stream_offsets: frozenset[str]) -> None:
        pass

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(), frozenset()

    def split_cursor(self) -> SplitStreamCursor | None:
        return self.cursor

    async def reattach(
        self,
        session: object,
        *,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
    ) -> None:
        self.cursor = cursor

    async def detach(self) -> None:
        self.detached = True

    def shares_sandbox(self, other: object) -> bool:
        return isinstance(other, _SplitSessionAdapter)

    def events(self, session: object) -> Any:
        async def stream() -> Any:
            await asyncio.Event().wait()
            yield

        return stream()


@pytest.mark.asyncio
async def test_a_worker_that_lost_its_lease_reattaches_to_its_turns_once_it_has_it_back() -> None:
    """A host that slept past the lease must not cost the turns their sessions.

    Until 2026-11-12 the worker closed every runtime when it lost its lease,
    which deleted the split sessions, and the recovery that followed taking
    the lease back found nothing to reattach to.
    """
    persistence = MemoryPersistence()
    cid = _seed_turn_with_cursor(persistence)
    policy = RuntimePolicy(lease_renewal_interval=0.01)
    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, _SplitSessionAdapter)
    _SplitSessionAdapter.made = []
    publisher = RecordingPublisher()
    runtime = RuntimeManager(persistence, registry, clock=_now, policy=policy)
    processor = CommandProcessor(persistence, publisher, runtime, clock=_now)  # type: ignore[arg-type]
    coordinator = WorkerCoordinator(
        persistence,
        runtime,
        publisher,  # type: ignore[arg-type]
        processor,
        _now,
        policy,
        database_system="sqlite",
    )
    await coordinator.acquire_and_heartbeat("worker-a")
    await coordinator.run_initial_recovery()
    processor.set_claims_enabled(True)
    await processor.start("worker-a")
    (first,) = _SplitSessionAdapter.made
    assert runtime.get_runtime(cid) is not None and cid in processor.active_pumps
    events_before = [event.type for event in persistence.events.get(cid, [])]

    # The worker lease runs out while the conversation's own is still valid,
    # as for a conversation claimed just before the host slept.
    persistence.worker_leases["sqlite-supervisor"]["expires_at"] = datetime.now(UTC) - timedelta(
        seconds=1
    )
    await _wait_until(lambda: len(_SplitSessionAdapter.made) == 2 and coordinator.ready_for_work)

    try:
        # Let go of, not closed: the harness kept running in its split.
        assert first.detached
        assert not first.closed
        assert first.interrupt_calls == 0
        second = _SplitSessionAdapter.made[1]
        assert second.cursor == first.cursor
        assert runtime.get_runtime(cid) is not None
        assert runtime.get_runtime(cid).adapter is second  # type: ignore[union-attr]
        # The turn was neither settled nor its session closed meanwhile.
        assert persistence.states[cid].active_turn is not None
        assert [e.type for e in persistence.events.get(cid, [])] == events_before
        assert [a.trigger for a in persistence.recovery_attempts.values()] == [
            "startup",
            "takeover",
        ]
    finally:
        await _stop_worker(coordinator)
        await runtime.shutdown()
