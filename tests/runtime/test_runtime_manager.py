"""RuntimeManager lifecycle, concurrency, idle reap, and shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from tests.runtime.fakes import (
    FakeAdapter,
    MemoryPersistence,
    ResumingSdkAdapter,
    conversation_id_of,
    make_state,
)
from tth_types.process import (
    ProcessExitedEvent,
    ProcessForcedTerminationEvent,
    ProcessSilenceWarningEvent,
    ProcessStderrTruncatedEvent,
)
from tth_types.split_api import ProcessFrame, ProcessSnapshot

from talktoharnesses.application.persistence import ConversationLease
from talktoharnesses.application.persistence_types import WorkerFence
from talktoharnesses.domain import DomainError, ErrorCode, HarnessKind, append_events, submit_turn
from talktoharnesses.domain.enums import (
    ActivityStatus,
    CommandKind,
    CommandStatus,
    ProcessStatus,
    RecoveryReasonCode,
)
from talktoharnesses.domain.errors import SandboxReplacementDeferred
from talktoharnesses.domain.events import ProviderWarningPayload
from talktoharnesses.domain.models import (
    BackgroundActivity,
    Command,
    HarnessCapabilities,
    HarnessConfiguration,
    SplitStreamCursor,
    SwitchHarnessPayload,
)
from talktoharnesses.domain.transitions import ConversationState, start_turn
from talktoharnesses.providers import AdapterRegistry
from talktoharnesses.providers.adapter import (
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
)
from talktoharnesses.remote.handle import RemoteProcessHandle
from talktoharnesses.runtime import RuntimeManager, RuntimePolicy
from talktoharnesses.runtime.manager import _await_start_resume
from talktoharnesses.runtime.split_sessions import Reattach


@pytest.mark.asyncio
async def test_remote_start_uses_split_owned_timeout_budget() -> None:
    class Remote:
        remote = True

    expected = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
    )

    async def delayed() -> HarnessSession:
        await asyncio.sleep(0.02)
        return expected

    actual = await _await_start_resume(
        Remote(),  # type: ignore[arg-type]
        delayed(),
        timeout=0.001,
    )

    assert actual is expected


@pytest.mark.asyncio
async def test_start_and_close(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    config = state.binding.configuration
    session = await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    assert session.native_session_id
    assert mgr.get_runtime(cid) is not None
    # Launch history recorded.
    assert persistence.launch_history[cid]
    await mgr.close(cid, reason="test")
    assert mgr.get_runtime(cid) is None
    events = persistence.events[cid]
    types = {e.type for e in events}
    assert "session_started" in types
    assert "session_closed" in types
    assert types & {"process_exited", "process_forced_termination"}


@pytest.mark.asyncio
async def test_concurrent_start_same_conversation(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]

    async def start_one() -> object:
        return await mgr.start(
            conversation_id=cid,
            owner_id="owner-1",
            configuration=config,
        )

    results = await asyncio.gather(start_one(), start_one(), return_exceptions=True)
    successes = [r for r in results if not isinstance(r, Exception)]
    failures = [r for r in results if isinstance(r, DomainError)]
    assert len(successes) == 1
    assert len(failures) == 1
    assert failures[0].code is ErrorCode.CONVERSATION_BUSY
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_distinct_adapter_instances(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    created: list[FakeAdapter] = []

    def factory() -> FakeAdapter:
        adapter = FakeAdapter()
        created.append(adapter)
        return adapter

    store = MemoryPersistence()
    s1 = make_state(now=now, workdir=workdir, owner_id="o1")
    s2 = make_state(now=now, workdir=workdir, owner_id="o2")
    store.seed(s1)
    store.seed(s2)
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, factory)
    mgr = RuntimeManager(store, reg, policy=short_policy)

    await mgr.start(
        conversation_id=s1.conversation.id,
        owner_id="o1",
        configuration=s1.binding.configuration,  # type: ignore[union-attr]
    )
    await mgr.start(
        conversation_id=s2.conversation.id,
        owner_id="o2",
        configuration=s2.binding.configuration,  # type: ignore[union-attr]
    )
    assert len(created) == 2
    assert created[0] is not created[1]
    assert created[0].instance_id != created[1].instance_id
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_idle_reap_preserves_native_id(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
) -> None:
    policy = RuntimePolicy(
        idle_reap=0.2,
        start_resume_timeout=5,
        creation_timeout=5,
        graceful_close_timeout=1,
        interrupt_timeout=1,
        terminate_escalation=0.2,
        shutdown_budget=2,
        silence_warning=60,
    )
    mgr = RuntimeManager(persistence, registry, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    session = await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    native = session.native_session_id
    assert await mgr.reap_if_eligible(cid)
    assert mgr.get_runtime(cid) is None
    state = persistence.states[cid]
    assert state.binding is not None
    assert state.binding.native_session_id == native
    assert persistence.launch_history[cid]
    types = {e.type for e in persistence.events[cid]}
    assert "session_reaped" in types


@pytest.mark.asyncio
async def test_idle_reap_does_not_close_runtime_after_concurrent_prompt(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    now: datetime,
) -> None:
    policy = short_policy.model_copy(update={"idle_reap": 60})
    mgr = RuntimeManager(persistence, registry, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    managed = mgr.get_runtime(cid)
    assert managed is not None

    original_get_snapshot = persistence.get_snapshot
    inject_prompt = True

    async def get_snapshot_with_concurrent_prompt(
        conversation_id: Any,
        owner_id: str,
    ) -> Any:
        nonlocal inject_prompt
        state = await original_get_snapshot(conversation_id, owner_id)
        if inject_prompt:
            inject_prompt = False
            queued = submit_turn(
                state,
                prompt="arrived during reap",
                idempotency_key="reap-race",
                now=now,
            )
            await persistence.commit_turn_batch(
                conversation_id,
                state.conversation.version,
                queued.state,
                queued.events,
                (queued.command,),  # type: ignore[arg-type]
            )
        return state

    persistence.get_snapshot = get_snapshot_with_concurrent_prompt  # type: ignore[method-assign]

    assert not await mgr.reap_if_eligible(cid)
    assert mgr.get_runtime(cid) is managed
    assert managed.adapter.closed is False  # type: ignore[attr-defined]
    assert "session_reaped" not in {event.type for event in persistence.events[cid]}
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_background_activity_suppresses_reap(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    now: datetime,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    # Mark a running background activity on the aggregate.
    state = persistence.states[cid]
    activity = BackgroundActivity(
        conversation_id=cid,
        parent_turn_id=uuid4(),
        status=ActivityStatus.RUNNING,
        created_at=now,
    )
    # Force idle_reap_eligible false via activity bookkeeping.
    from talktoharnesses.domain.enums import ConversationStatus

    persistence.states[cid] = state.model_copy(
        update={
            "activities": {activity.id: activity},
            "conversation": state.conversation.model_copy(
                update={"status": ConversationStatus.BACKGROUND_ACTIVE}
            ),
        }
    )
    assert not await mgr.reap_if_eligible(cid)
    assert mgr.get_runtime(cid) is not None
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_interrupt_timeout_escalates(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    FakeAdapter.instances.clear()
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    reg = AdapterRegistry()
    reg.register(
        HarnessKind.OPENCODE,
        lambda: FakeAdapter(hang_interrupt=True),
    )
    mgr = RuntimeManager(
        store, reg, policy=short_policy.model_copy(update={"interrupt_timeout": 0.05})
    )
    cid = state.conversation.id
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    with pytest.raises(DomainError) as ei:
        await mgr.interrupt(cid)
    assert ei.value.code is ErrorCode.RUNTIME_TIMEOUT
    assert mgr.get_runtime(cid) is None
    types = {event.type for event in store.events[cid]}
    # No local supervised process: the timed-out runtime settles as an exit
    # (the split-side process is terminated over HTTP by the remote handle).
    assert "process_exited" in types
    process = next(iter(store.processes.values()))
    assert process.status.value == "exited"


@pytest.mark.asyncio
async def test_shutdown_idempotent(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    await mgr.shutdown()
    await mgr.shutdown()  # idempotent
    assert mgr.get_runtime(cid) is None
    with pytest.raises(DomainError):
        await mgr.start(
            conversation_id=cid,
            owner_id="owner-1",
            configuration=config,
        )


@pytest.mark.asyncio
async def test_fresh_adapter_after_reap_resume(
    persistence: MemoryPersistence,
) -> None:
    created: list[FakeAdapter] = []

    def factory() -> FakeAdapter:
        adapter = FakeAdapter()
        created.append(adapter)
        return adapter

    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, factory)
    policy = RuntimePolicy(
        idle_reap=60,
        start_resume_timeout=5,
        creation_timeout=5,
        graceful_close_timeout=1,
        interrupt_timeout=1,
        terminate_escalation=0.2,
        shutdown_budget=2,
        silence_warning=60,
    )
    mgr = RuntimeManager(persistence, reg, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    session = await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )
    native = session.native_session_id
    assert native
    assert len(created) == 1
    first = created[0]
    assert await mgr.reap_if_eligible(cid)
    await mgr.resume(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
        native_session_id=native,
    )
    assert len(created) == 2
    assert created[1] is not first
    # The model the session started on rides along, so a leftover override is undone.
    assert [r.session_model for r in created[1].resume_requests] == ["session-model"]
    assert persistence.states[cid].binding.session_model == "session-model"  # type: ignore[union-attr]
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_resume_forwards_recorded_session_usage_baseline(
    persistence: MemoryPersistence,
    short_policy: RuntimePolicy,
) -> None:
    from tth_types.usage import SessionUsageTotals

    created: list[FakeAdapter] = []

    def factory() -> FakeAdapter:
        adapter = FakeAdapter()
        created.append(adapter)
        return adapter

    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, factory)
    policy = short_policy.model_copy(
        update={"idle_reap_timeout": 0.0, "graceful_close_timeout": 0.2}
    )
    mgr = RuntimeManager(persistence, reg, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    session = await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    native = session.native_session_id
    assert native
    assert await mgr.reap_if_eligible(cid)

    prior = SessionUsageTotals(
        input_tokens=25_533,
        cached_input_tokens=8_360,
        output_tokens=342,
        cost="0.0846",
        currency="USD",
    )
    state = persistence.states[cid]
    assert state.binding is not None
    persistence.states[cid] = state.model_copy(
        update={"binding": state.binding.model_copy(update={"session_usage": prior})}
    )

    await mgr.resume(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
        native_session_id=native,
    )
    assert [r.session_usage for r in created[1].resume_requests] == [prior]
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_seed_candidate_captures_seed_turn_usage_and_cost_for_post_rotation_resume(
    persistence: MemoryPersistence,
    short_policy: RuntimePolicy,
) -> None:
    from tth_types.events import (
        CostUpdatedPayload,
        HarnessEvent,
        TurnCompletedPayload,
        UsageUpdatedPayload,
    )
    from tth_types.usage import SessionUsageTotals

    class UsageSeedingAdapter(FakeAdapter):
        def _seed_events(self, turn_id: UUID) -> tuple[HarnessEvent, ...]:
            return (
                UsageUpdatedPayload(
                    turn_id=turn_id, input_tokens=1_200, output_tokens=45, cached_input_tokens=800
                ),
                CostUpdatedPayload(turn_id=turn_id, cost="0.0091", currency="USD"),
                TurnCompletedPayload(turn_id=turn_id, terminal_reason="end_turn"),
            )

    created: list[UsageSeedingAdapter] = []

    def factory() -> UsageSeedingAdapter:
        adapter = UsageSeedingAdapter()
        created.append(adapter)
        return adapter

    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, factory)
    mgr = RuntimeManager(persistence, reg, policy=short_policy)
    cid = conversation_id_of(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    config = state.binding.configuration

    candidate = await mgr.start_candidate(
        conversation_id=cid,
        owner_id="owner-1",
        binding_id=state.binding.id,
        configuration=config,
    )
    seed_usage = await mgr.seed_candidate(candidate, "prior handoff context")
    expected = SessionUsageTotals(
        input_tokens=1_200,
        output_tokens=45,
        cached_input_tokens=800,
        cost="0.0091",
        currency="USD",
    )
    assert seed_usage == expected

    await persistence.commit_session_rotation(
        cid,
        state.conversation.version,
        native_session_id=candidate.session.native_session_id,
        session_model=candidate.session.session_model,
        launch_snapshot=candidate.launch,
        session_usage=seed_usage,
    )
    await mgr.close_candidate(state.binding.id)

    assert candidate.session.native_session_id is not None
    await mgr.resume(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
        native_session_id=candidate.session.native_session_id,
    )
    assert [r.session_usage for r in created[1].resume_requests] == [expected]
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_launch_snapshot_survives_adapter_start_timeout(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, lambda: FakeAdapter(hang_start=True))
    policy = short_policy.model_copy(update={"start_resume_timeout": 0.05})
    mgr = RuntimeManager(store, reg, policy=policy)
    with pytest.raises(DomainError) as exc_info:
        await mgr.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )
    assert exc_info.value.code is ErrorCode.RUNTIME_TIMEOUT
    stored = store.states[state.conversation.id]
    assert stored.binding is not None
    assert stored.binding.launch_snapshot is not None
    assert store.launch_history[state.conversation.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("candidate", [False, True], ids=["start", "candidate"])
@pytest.mark.parametrize(
    "failure",
    [
        RuntimeError("private startup detail"),
        DomainError(ErrorCode.PROTOCOL_ERROR, "split refused the session"),
    ],
    ids=["unexpected", "domain-error"],
)
async def test_unexpected_start_failures_become_runtime_start_failed(
    candidate: bool,
    failure: Exception,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    class FailingSdkAdapter(FakeAdapter):
        sdk_managed = True

        async def start(self, request: StartSessionRequest):
            del request
            raise failure

    FakeAdapter.instances.clear()
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    assert state.binding is not None
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, FailingSdkAdapter)
    manager = RuntimeManager(store, registry, policy=short_policy)

    with pytest.raises(DomainError) as exc_info:
        if candidate:
            await manager.start_candidate(
                conversation_id=state.conversation.id,
                owner_id="owner-1",
                binding_id=uuid4(),
                configuration=state.binding.configuration,
            )
        else:
            await manager.start(
                conversation_id=state.conversation.id,
                owner_id="owner-1",
                configuration=state.binding.configuration,
            )

    # Classified domain failures pass through; anything else is named here,
    # so callers' catch-alls never have to guess that startup failed.
    if isinstance(failure, DomainError):
        assert exc_info.value is failure
    else:
        assert exc_info.value.code is ErrorCode.RUNTIME_START_FAILED
        assert exc_info.value.__cause__ is failure
    # The SDK client that failed to start is closed, never leaked.
    assert [adapter.closed for adapter in FakeAdapter.instances] == [True]
    await manager.shutdown()


@pytest.mark.asyncio
async def test_shutdown_cancels_overlapping_start(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, lambda: FakeAdapter(start_delay=1))
    mgr = RuntimeManager(store, reg, policy=short_policy)
    start_task = asyncio.create_task(
        mgr.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )
    )
    for _ in range(50):
        if store.processes:
            break
        await asyncio.sleep(0.01)
    await mgr.shutdown()
    assert isinstance((await asyncio.gather(start_task, return_exceptions=True))[0], BaseException)
    assert mgr.get_runtime(state.conversation.id) is None
    assert all(process.status.value != "running" for process in store.processes.values())


@pytest.mark.asyncio
async def test_lifecycle_conflict_is_retried(
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    class ConflictOncePersistence(MemoryPersistence):
        conflict = True

        async def commit_runtime_lifecycle(self, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
            events = args[5]
            if self.conflict and any(event.type == "process_exited" for event in events):  # type: ignore[union-attr]
                self.conflict = False
                raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "injected conflict")
            return await super().commit_runtime_lifecycle(*args, **kwargs)  # type: ignore[arg-type]

    store = ConflictOncePersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    mgr = RuntimeManager(
        store, registry, policy=short_policy.model_copy(update={"idle_reap": 0.05})
    )
    await mgr.start(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    for _ in range(50):
        if any(event.type == "process_exited" for event in store.events[state.conversation.id]):
            break
        await asyncio.sleep(0.02)
    assert any(event.type == "process_exited" for event in store.events[state.conversation.id])


@pytest.mark.asyncio
async def test_shutdown_force_phase_is_concurrent_and_within_budget(
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    states = [
        make_state(
            now=now,
            workdir=workdir,
            owner_id=f"owner-{index}",
        )
        for index in range(2)
    ]
    for state in states:
        store.seed(state)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, lambda: FakeAdapter(hang_close=True))
    policy = RuntimePolicy(
        creation_timeout=1,
        start_resume_timeout=1,
        idle_reap=60,
        silence_warning=60,
        interrupt_timeout=0.05,
        graceful_close_timeout=0.15,
        terminate_escalation=0.05,
        shutdown_budget=0.2,
    )
    manager = RuntimeManager(store, registry, policy=policy)
    for index, state in enumerate(states):
        await manager.start(
            conversation_id=state.conversation.id,
            owner_id=f"owner-{index}",
            configuration=state.binding.configuration,  # type: ignore[union-attr]
        )

    started = time.monotonic()
    await manager.shutdown()
    elapsed = time.monotonic() - started
    assert elapsed < 0.5
    assert all(manager.get_runtime(state.conversation.id) is None for state in states)


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True], ids=["sdk", "remote-process"])
async def test_shutdown_force_phase_settles_sessions_and_releases_resources(
    remote: bool, workdir: Path, now: datetime, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = MemoryPersistence()
    states = [make_state(now=now, workdir=workdir) for _ in range(2)]
    arrived = 0
    both_arrived = asyncio.Event()

    async def arrive() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == len(states):
            both_arrived.set()
        await both_arrived.wait()

    async def terminate(reason: str | None) -> None:
        if reason == "shutdown":
            await arrive()

    async def close(session: HarnessSession) -> None:
        await arrive()

    def factory() -> FakeAdapter:
        if remote:
            adapter = _RemoteFakeAdapter()
            adapter.process_handle = RemoteProcessHandle(pid=4242, terminate=terminate)
            return adapter
        adapter = FakeAdapter()
        monkeypatch.setattr(adapter, "close", close)
        return adapter

    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, factory)
    manager = RuntimeManager(
        store,
        registry,
        policy=RuntimePolicy(idle_reap=60, shutdown_budget=2, graceful_close_timeout=0.5),
    )
    for state in states:
        store.seed(state)
        assert state.binding is not None
        await manager.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,
        )
    managed = [manager.get_runtime(state.conversation.id) for state in states]
    background_tasks = [
        task for runtime in managed if runtime is not None for task in runtime.tasks
    ]
    if remote:
        for runtime in managed:
            assert runtime is not None and isinstance(runtime.process, RemoteProcessHandle)
            # The latest snapshot reports truncated stderr, but the corresponding
            # notification was lost when the transport closed.
            runtime.process.mark_stream_closed()
            runtime.process.on_frame(
                ProcessFrame(
                    event=ProcessStderrTruncatedEvent(
                        process_id=runtime.process_record.id, retained_bytes=4
                    ),
                    snapshot=ProcessSnapshot(
                        pid=4242,
                        stderr_truncated=True,
                        retained_stderr_bytes=4,
                        redacted_stderr_tail="tail",
                    ),
                )
            )

    # An external shutdown deadline leaves only the force reserve, no grace period.
    await asyncio.wait_for(
        manager.shutdown(deadline=asyncio.get_running_loop().time() + 0.75), timeout=1.5
    )

    assert both_arrived.is_set(), "all runtimes must be forced concurrently"
    for state, runtime in zip(states, managed, strict=True):
        assert runtime is not None and runtime.closed
        assert manager.get_runtime(state.conversation.id) is None
        assert runtime.adapter.interrupt_calls == 0  # type: ignore[attr-defined]
        types = [event.type for event in store.events[state.conversation.id]]
        assert types.count("session_closed") == 1
        terminal = "process_forced_termination" if remote else "process_exited"
        assert types.count(terminal) == 1
        process = store.processes[runtime.process_record.id]
        assert process.status.value == ("terminated" if remote else "exited")
        if remote:
            assert runtime.process is not None and runtime.process.forced_reason == "shutdown"
            assert types.count("process_stderr_truncated") == 1
            assert types.index("process_stderr_truncated") < types.index(terminal)
            assert process.redacted_stderr_tail == "tail"
    assert all(task.done() for task in background_tasks)
    assert not manager._idle_tasks
    event_counts = {cid: len(events) for cid, events in store.events.items()}
    await manager.shutdown()
    assert {cid: len(events) for cid, events in store.events.items()} == event_counts


@pytest.mark.asyncio
@pytest.mark.parametrize("close_fails", [False, True])
async def test_shutdown_closes_unpromoted_remote_candidate_without_changing_binding(
    close_fails: bool,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    assert state.binding is not None
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _RemoteFakeAdapter)
    manager = RuntimeManager(store, registry, policy=short_policy)
    binding_id = uuid4()
    candidate = await manager.start_candidate(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        binding_id=binding_id,
        configuration=state.binding.configuration,
    )
    close = AsyncMock(side_effect=RuntimeError("split close failed") if close_fails else None)
    monkeypatch.setattr(candidate.adapter, "close", close)

    await asyncio.wait_for(manager.shutdown(), timeout=1.5)

    close.assert_awaited_once_with(candidate.session)
    assert manager.get_candidate(binding_id) is None
    assert candidate.closed
    assert candidate.process is not None
    assert candidate.process.forced is close_fails
    if close_fails:
        assert candidate.process.forced_reason == "candidate_rejected"
    assert await store.get_worker_snapshot(state.conversation.id) == state
    assert not store.events.get(state.conversation.id)
    assert not store.processes
    with pytest.raises(DomainError) as exc:
        await manager.start_candidate(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            binding_id=uuid4(),
            configuration=state.binding.configuration,
        )
    assert exc.value.code is ErrorCode.INVALID_STATE


class _NoResumeSdkAdapter(FakeAdapter):
    sdk_managed = True


class _ResumeRejectingAdapter(ResumingSdkAdapter):
    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        del request
        raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "native resume rejected")


class _ProbeFailingAdapter(ResumingSdkAdapter):
    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        del config
        raise DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "probe refused")


class _SandboxNotReadyAdapter(ResumingSdkAdapter):
    """The probe prepares the sandbox, which is being built or waits to be replaced."""

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        del config
        raise DomainError(ErrorCode.SANDBOX_PREPARING, "sandbox for opencode is being prepared")


def _recovery_manager(
    adapter: type[FakeAdapter],
    policy: RuntimePolicy,
    *,
    workdir: Path,
    now: datetime,
    native_session_id: str = "n1",
    session_model: str | None = None,
    fence: int = 1,
) -> tuple[RuntimeManager, MemoryPersistence, UUID, HarnessConfiguration]:
    """A manager whose conversation ``worker-a`` owns at ``fence``, ready to resume."""
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    assert state.binding is not None
    binding = state.binding.model_copy(
        update={"native_session_id": native_session_id, "session_model": session_model}
    )
    store.seed(state.model_copy(update={"binding": binding}))
    cid = state.conversation.id
    store.ownership[cid] = ConversationLease(
        "worker-a", fence, datetime.now(UTC) + timedelta(hours=1)
    )
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, adapter)
    return RuntimeManager(store, registry, policy=policy), store, cid, binding.configuration


@pytest.mark.asyncio
async def test_resume_for_recovery_happy_path(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    from talktoharnesses.domain.models import LaunchSnapshot

    mgr, store, cid, configuration = _recovery_manager(
        ResumingSdkAdapter,
        short_policy,
        workdir=workdir,
        now=now,
        native_session_id="native-resume-1",
        session_model="model-1",
        fence=3,
    )
    previous = LaunchSnapshot(
        harness_version="test-1",
        working_directory=str(workdir),
        adapter_version="0",
        capabilities=HarnessCapabilities(
            kind=HarnessKind.OPENCODE,
            version="test-1",
            supports_resume=True,
        ),
    )

    managed, reason = await mgr.resume_for_recovery(
        cid,
        "owner-1",
        configuration,
        "native-resume-1",
        lease=WorkerFence(worker_id="worker-a", fence=3),
        expected_binding_kind=HarnessKind.OPENCODE,
        previous_launch=previous,
    )
    assert managed.session.native_session_id == "native-resume-1"
    assert managed.adapter.resume_requests[0].session_model == "model-1"  # type: ignore[attr-defined]
    assert store.states[cid].binding.session_model == "model-1"  # type: ignore[union-attr]
    assert mgr.get_runtime(cid) is managed
    assert reason is RecoveryReasonCode.UNCHANGED_LAUNCH
    await mgr.close(cid, reason="test")


class _RefusingRecordedModelAdapter(ResumingSdkAdapter):
    """A provider that refused to switch back to the recorded model, so the
    adapter settled the session on the one it reports."""

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        session = await super().resume(request)
        return session.model_copy(update={"session_model": "model-2"})


@pytest.mark.asyncio
async def test_resume_records_the_session_model_the_adapter_settled_on(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    mgr, store, cid, configuration = _recovery_manager(
        _RefusingRecordedModelAdapter,
        short_policy,
        workdir=workdir,
        now=now,
        native_session_id="native-resume-1",
        session_model="retired-model",
        fence=3,
    )

    managed, _reason = await mgr.resume_for_recovery(
        cid,
        "owner-1",
        configuration,
        "native-resume-1",
        lease=WorkerFence(worker_id="worker-a", fence=3),
        expected_binding_kind=HarnessKind.OPENCODE,
        previous_launch=None,
    )

    # The adapter, not the probe's model list, decides whether the recorded
    # model still works, so later resumes stop switching back to it.
    assert managed.adapter.resume_requests[0].session_model == "retired-model"  # type: ignore[attr-defined]
    assert store.states[cid].binding.session_model == "model-2"  # type: ignore[union-attr]
    await mgr.close(cid, reason="test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("adapter", "prepare", "expected_kind", "code", "message"),
    [
        pytest.param(
            ResumingSdkAdapter,
            "already_running",
            HarnessKind.OPENCODE,
            ErrorCode.CONVERSATION_BUSY,
            "conversation already has an active runtime",
            id="busy",
        ),
        pytest.param(
            ResumingSdkAdapter,
            None,
            HarnessKind.GROK,
            ErrorCode.INVALID_STATE,
            RecoveryReasonCode.INVARIANT_FAILURE.value,
            id="kind-mismatch",
        ),
        pytest.param(
            ResumingSdkAdapter,
            "shutting_down",
            HarnessKind.OPENCODE,
            ErrorCode.INVALID_STATE,
            "runtime manager is shutting down",
            id="shutting-down",
        ),
        pytest.param(
            _NoResumeSdkAdapter,
            None,
            HarnessKind.OPENCODE,
            ErrorCode.PROVIDER_INCOMPATIBLE,
            RecoveryReasonCode.RESUME_UNSUPPORTED.value,
            id="resume-unsupported",
        ),
        pytest.param(
            _ResumeRejectingAdapter,
            None,
            HarnessKind.OPENCODE,
            ErrorCode.PROVIDER_INCOMPATIBLE,
            RecoveryReasonCode.PROVIDER_INCOMPATIBLE.value,
            id="resume-rejected",
        ),
        pytest.param(
            _ProbeFailingAdapter,
            None,
            HarnessKind.OPENCODE,
            ErrorCode.PROVIDER_INCOMPATIBLE,
            RecoveryReasonCode.PROVIDER_INCOMPATIBLE.value,
            id="probe-failure",
        ),
    ],
)
async def test_resume_for_recovery_rejects(
    adapter: type[FakeAdapter],
    prepare: str | None,
    expected_kind: HarnessKind,
    code: ErrorCode,
    message: str,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    mgr, _store, cid, configuration = _recovery_manager(
        adapter, short_policy, workdir=workdir, now=now
    )

    async def resume() -> object:
        return await mgr.resume_for_recovery(
            cid,
            "owner-1",
            configuration,
            "n1",
            lease=WorkerFence(worker_id="worker-a", fence=1),
            expected_binding_kind=expected_kind,
            previous_launch=None,
        )

    if prepare == "already_running":
        await resume()
    elif prepare == "shutting_down":
        mgr._shutting_down = True
    with pytest.raises(DomainError) as exc:
        await resume()
    assert exc.value.code is code
    assert exc.value.message == message
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_recovery_handoff_fallback_success_and_failure(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    assert state.binding is not None
    store.seed(state)
    cid = state.conversation.id
    binding_id = state.binding.id
    store.ownership[cid] = ConversationLease("worker-a", 2, datetime.now(UTC) + timedelta(hours=1))
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, ResumingSdkAdapter)
    mgr = RuntimeManager(store, registry, policy=short_policy)

    fallback = await mgr.recovery_handoff_fallback(
        cid,
        "owner-1",
        binding_id,
        state.binding.configuration,
        "handoff text",
        lease=WorkerFence(worker_id="worker-a", fence=2),
    )
    assert fallback is not None
    candidate, seed_usage = fallback
    assert seed_usage is None
    assert mgr.get_candidate(binding_id) is candidate
    await mgr.close_candidate(binding_id)

    # Failure path: start_candidate raises → requires_session_recreation.
    mgr.start_candidate = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]
    failed = await mgr.recovery_handoff_fallback(
        cid,
        "owner-1",
        uuid4(),
        state.binding.configuration,
        "handoff text",
        lease=WorkerFence(worker_id="worker-a", fence=2),
    )
    assert failed is None
    binding = store.states[cid].binding
    assert binding is not None
    assert binding.requires_session_recreation is True
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_recovery_keeps_a_session_whose_sandbox_is_not_ready(
    short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """Not ready says nothing about the harness or its native session.

    Read as "cannot resume", it sent the conversation down the handoff path,
    which failed in the same sandbox and marked the binding for a fresh
    session. A sandbox waits for its replacement as long as a turn runs in it.
    """
    mgr, store, cid, configuration = _recovery_manager(
        _SandboxNotReadyAdapter, short_policy, workdir=workdir, now=now
    )
    FakeAdapter.instances.clear()

    with pytest.raises(DomainError) as resumed:
        await mgr.resume_for_recovery(
            cid,
            "owner-1",
            configuration,
            "n1",
            lease=WorkerFence(worker_id="worker-a", fence=1),
            expected_binding_kind=HarnessKind.OPENCODE,
            previous_launch=None,
        )
    # Retryable, as for a command's own session start.
    assert resumed.value.code is ErrorCode.SANDBOX_PREPARING
    # The probing adapter is released: it would hold its sandbox in use.
    assert FakeAdapter.instances[-1].closed

    binding = store.states[cid].binding
    assert binding is not None
    with pytest.raises(DomainError) as handed_off:
        await mgr.recovery_handoff_fallback(
            cid,
            "owner-1",
            binding.id,
            configuration,
            "handoff text",
            lease=WorkerFence(worker_id="worker-a", fence=1),
        )
    assert handed_off.value.code is ErrorCode.SANDBOX_PREPARING
    assert mgr.get_candidate(binding.id) is None
    binding = store.states[cid].binding
    assert binding is not None and binding.requires_session_recreation is False
    await mgr.shutdown()


def test_map_resume_reason_branches() -> None:
    from talktoharnesses.runtime.manager import (
        _map_resume_reason,
    )

    assert (
        _map_resume_reason(
            DomainError(
                ErrorCode.PROVIDER_INCOMPATIBLE,
                RecoveryReasonCode.RESUME_UNSUPPORTED.value,
            )
        )
        is RecoveryReasonCode.RESUME_UNSUPPORTED
    )
    assert (
        _map_resume_reason(DomainError(ErrorCode.PROVIDER_INCOMPATIBLE, "other"))
        is RecoveryReasonCode.PROVIDER_INCOMPATIBLE
    )
    assert (
        _map_resume_reason(DomainError(ErrorCode.RUNTIME_TIMEOUT, "timeout"))
        is RecoveryReasonCode.RESUME_REJECTED
    )
    assert (
        _map_resume_reason(DomainError(ErrorCode.INVALID_STATE, "x"))
        is RecoveryReasonCode.RESUME_REJECTED
    )


@pytest.mark.asyncio
async def test_persist_failure_retries_conflict_then_swallows(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    from talktoharnesses.domain.models import ProcessRecord

    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, FakeAdapter)
    mgr = RuntimeManager(store, registry, policy=short_policy)

    calls = {"n": 0}
    original = store.commit_runtime_lifecycle

    async def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "retry")
        if calls["n"] == 2:
            raise DomainError(ErrorCode.INVALID_STATE, "give up")
        return await original(*args, **kwargs)

    store.commit_runtime_lifecycle = flaky  # type: ignore[method-assign]
    record = ProcessRecord(
        conversation_id=cid,
        binding_id=state.binding.id,  # type: ignore[union-attr]
        status=ProcessStatus.STARTING,
    )
    await mgr._persist_failure(
        cid,
        "owner-1",
        record,
        None,
        ErrorCode.INVALID_STATE.value,
        "boom",
    )
    assert calls["n"] == 2

    async def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("db down")

    store.commit_runtime_lifecycle = boom  # type: ignore[method-assign]
    await mgr._persist_failure(
        cid,
        "owner-1",
        record,
        None,
        ErrorCode.INVALID_STATE.value,
        "boom",
    )
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_recovery_handoff_recreation_flag_failure_is_swallowed(
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    binding_id = state.binding.id  # type: ignore[union-attr]
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, ResumingSdkAdapter)
    mgr = RuntimeManager(store, registry, policy=short_policy)
    mgr.start_candidate = AsyncMock(side_effect=RuntimeError("boom"))  # type: ignore[method-assign]

    async def fail_recreation(*_a: object, **_k: object) -> None:
        raise RuntimeError("cannot mark")

    store.commit_rotation_requires_recreation = fail_recreation  # type: ignore[method-assign]
    failed = await mgr.recovery_handoff_fallback(
        cid,
        "owner-1",
        binding_id,
        state.binding.configuration,  # type: ignore[union-attr]
        "handoff",
        lease=WorkerFence(worker_id="worker-a", fence=1),
    )
    assert failed is None
    await mgr.shutdown()


class _RemoteFakeAdapter(FakeAdapter):
    """FakeAdapter that mirrors a split-supervised process like RemoteHarnessAdapter."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        from talktoharnesses.remote.handle import RemoteProcessHandle

        async def _terminate(_reason: str | None) -> None:
            return None

        self.process_handle = RemoteProcessHandle(pid=4242, terminate=_terminate)


@pytest.mark.asyncio
async def test_idle_timer_reap_removes_remote_runtime_from_live_map(
    persistence: MemoryPersistence,
) -> None:
    """The idle timer's reap must free the capacity slot of a runtime with a lifecycle pump.

    Regression: ``_teardown_runtime`` cancelled the idle task that was running the
    reap, so the cancellation fired at the next await and skipped the live-map pop.
    """
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _RemoteFakeAdapter)
    policy = RuntimePolicy(
        idle_reap=0.05,
        start_resume_timeout=5,
        creation_timeout=5,
        graceful_close_timeout=1,
        interrupt_timeout=1,
        terminate_escalation=0.2,
        shutdown_budget=2,
        silence_warning=60,
    )
    mgr = RuntimeManager(persistence, registry, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    managed = mgr.get_runtime(cid)
    assert managed is not None
    assert managed.process is not None

    deadline = time.monotonic() + 3.0
    while mgr._runtimes and time.monotonic() < deadline:
        await asyncio.sleep(0.01)

    assert "session_reaped" in {e.type for e in persistence.events[cid]}
    assert mgr.get_runtime(cid) is None
    assert not mgr._runtimes
    await mgr.shutdown()


class _SteppedClock:
    """A clock the test moves; the idle timer's own waits stay real."""

    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


_IDLE_TIMER_POLICY = RuntimePolicy(
    idle_reap=0.2,
    start_resume_timeout=5,
    creation_timeout=5,
    graceful_close_timeout=1,
    interrupt_timeout=1,
    terminate_escalation=0.2,
    shutdown_budget=2,
    silence_warning=60,
)


def _record_activity(
    persistence: MemoryPersistence, cid: UUID, at: datetime, *, idle: bool
) -> None:
    """Leave the conversation as a committed event at ``at`` would: busy or idle since then."""
    state = persistence.states[cid]
    activities: dict[UUID, BackgroundActivity] = (
        {}
        if idle
        else {
            (
                act := BackgroundActivity(
                    conversation_id=cid,
                    parent_turn_id=uuid4(),
                    status=ActivityStatus.RUNNING,
                    created_at=at,
                )
            ).id: act
        }
    )
    persistence.states[cid] = state.model_copy(
        update={
            "activities": activities,
            "conversation": state.conversation.model_copy(update={"updated_at": at}),
        }
    )


class _IdleSleeper:
    """Deterministic gate for ``RuntimeManager``'s idle-timer sleep calls."""

    def __init__(self) -> None:
        self.delays: list[float] = []
        self._waiting = asyncio.Event()
        self._proceed = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        self._waiting.set()
        await self._proceed.wait()
        self._proceed.clear()

    async def step(self, mgr: RuntimeManager, cid: UUID) -> float:
        """Release one idle wait and wait until the timer re-arms or exits."""
        await asyncio.wait_for(self._waiting.wait(), timeout=2.0)
        task = mgr._idle_tasks.get(cid)
        assert task is not None
        delay = self.delays[-1]
        self._waiting.clear()
        self._proceed.set()
        next_wait = asyncio.create_task(self._waiting.wait())
        try:
            done, _ = await asyncio.wait(
                {task, next_wait},
                timeout=2.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            assert done, "idle timer neither re-armed nor exited"
        finally:
            next_wait.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await next_wait
        return delay


@pytest.mark.asyncio
async def test_idle_reap_counts_from_the_last_activity_not_the_session_start(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    now: datetime,
) -> None:
    """Before 2026-11-17 the timer slept once from the session's start, so a
    conversation whose last turn ended late in that wait was reaped at once."""
    clock = _SteppedClock(now)
    sleeper = _IdleSleeper()
    mgr = RuntimeManager(
        persistence, registry, policy=_IDLE_TIMER_POLICY, clock=clock, sleep=sleeper
    )
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)

    # A turn ends 0.15 s into the idle period; 0.25 s in, the session is older
    # than the period but has been idle for 0.1 s.
    clock.advance(0.15)
    _record_activity(persistence, cid, clock.now, idle=True)
    clock.advance(0.1)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is not None
    assert "session_reaped" not in {e.type for e in persistence.events[cid]}

    clock.advance(0.1)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is None
    assert "session_reaped" in {e.type for e in persistence.events[cid]}
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_runtime_busy_when_the_idle_timer_fires_is_reaped_once_it_has_been_idle(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    now: datetime,
) -> None:
    """Before 2026-11-17 a runtime that was busy when its one timer fired was
    never reaped afterwards."""
    clock = _SteppedClock(now)
    sleeper = _IdleSleeper()
    mgr = RuntimeManager(
        persistence, registry, policy=_IDLE_TIMER_POLICY, clock=clock, sleep=sleeper
    )
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    managed = mgr.get_runtime(cid)
    assert managed is not None

    # Busy well past the idle period: never reaped, however old the session.
    _record_activity(persistence, cid, clock.now, idle=False)
    clock.advance(60)
    await sleeper.step(mgr, cid)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is managed
    assert managed.adapter.closed is False  # type: ignore[attr-defined]

    # The turn ends: the idle period starts there.
    _record_activity(persistence, cid, clock.now, idle=True)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is managed

    clock.advance(0.25)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is None
    assert "session_reaped" in {e.type for e in persistence.events[cid]}
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_a_silence_warning_does_not_restart_the_idle_period(
    persistence: MemoryPersistence,
    now: datetime,
) -> None:
    """A supervised process is reported silent partway into every idle spell;
    the event that records it is not activity of the conversation."""
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _RemoteFakeAdapter)
    clock = _SteppedClock(now)
    sleeper = _IdleSleeper()
    mgr = RuntimeManager(
        persistence, registry, policy=_IDLE_TIMER_POLICY, clock=clock, sleep=sleeper
    )
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    managed = mgr.get_runtime(cid)
    assert managed is not None
    started_at = persistence.states[cid].conversation.updated_at

    clock.advance(0.1)
    for event in (
        ProcessSilenceWarningEvent(process_id=managed.process_record.id),
        ProcessStderrTruncatedEvent(process_id=managed.process_record.id, retained_bytes=1),
    ):
        clock.advance(0.01)
        await mgr._handle_process_event(managed, event)
    # Recorded, without counting as the conversation's activity.
    recorded = {e.type for e in persistence.events[cid]}
    assert {"provider_warning", "process_stderr_truncated"} <= recorded
    assert persistence.states[cid].conversation.updated_at == started_at

    # Idle for the whole period since the session started, though the
    # warnings were recorded only moments ago.
    clock.advance(0.1)
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is None
    assert "session_reaped" in {e.type for e in persistence.events[cid]}
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_idle_timer_survives_a_failed_check(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    now: datetime,
) -> None:
    """One failed state read must not leave the runtime without a timer."""
    clock = _SteppedClock(now)
    sleeper = _IdleSleeper()
    mgr = RuntimeManager(
        persistence, registry, policy=_IDLE_TIMER_POLICY, clock=clock, sleep=sleeper
    )
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    original_get_snapshot = persistence.get_snapshot
    failures = 0

    async def failing_once(conversation_id: Any, owner_id: str) -> Any:
        nonlocal failures
        if failures == 0:
            failures += 1
            raise RuntimeError("database unavailable")
        return await original_get_snapshot(conversation_id, owner_id)

    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    persistence.get_snapshot = failing_once  # type: ignore[method-assign]

    clock.advance(0.25)
    await sleeper.step(mgr, cid)
    assert failures == 1
    assert mgr.get_runtime(cid) is not None
    await sleeper.step(mgr, cid)
    assert mgr.get_runtime(cid) is None
    assert "session_reaped" in {e.type for e in persistence.events[cid]}
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_idle_reap_frees_runtime_of_deleted_conversation(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    """A conversation deleted underneath its runtime must not pin a capacity slot."""
    mgr = RuntimeManager(
        persistence, registry, policy=short_policy.model_copy(update={"idle_reap": 60})
    )
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    state = persistence.states[cid]
    persistence.states[cid] = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"deleted_at": state.conversation.updated_at}
            )
        }
    )

    assert await mgr.reap_if_eligible(cid)

    assert mgr.get_runtime(cid) is None
    assert not mgr._runtimes
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_close_idle_loses_to_turn_started_after_snapshot(
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    """The close is reserved under OCC: a turn committed after the idle check wins."""

    class TurnStartsAfterSnapshot(MemoryPersistence):
        armed = False

        async def get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState:
            stale = await super().get_snapshot(conversation_id, owner_id)
            if self.armed:
                self.armed = False
                # Another worker path commits RUNNING between the snapshot and the reservation.
                running = start_turn(
                    submit_turn(stale, prompt="go", idempotency_key="race", now=now).state,
                    now=now,
                )
                await self.commit_facade_mutation(
                    conversation_id,
                    owner_id,
                    stale.conversation.version,
                    running.state,
                    running.events,
                    commands=(),
                )
            return stale

    store = TurnStartsAfterSnapshot()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    store.armed = True

    with pytest.raises(DomainError) as exc:
        await mgr.close_idle(cid, reason="client_close")

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert mgr.get_runtime(cid) is not None
    assert "session_closed" not in {e.type for e in store.events[cid]}
    assert store.states[cid].active_turn is not None
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_close_idle_and_reap_refuse_while_switch_in_flight(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    now: datetime,
) -> None:
    mgr = RuntimeManager(
        persistence, registry, policy=short_policy.model_copy(update={"idle_reap": 60})
    )
    cid = conversation_id_of(persistence)
    state = persistence.states[cid]
    config = state.binding.configuration  # type: ignore[union-attr]
    await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=config)
    switch = Command(
        conversation_id=cid,
        kind=CommandKind.SWITCH_HARNESS,
        status=CommandStatus.DELIVERY_STARTED,
        idempotency_key="sw",
        payload=SwitchHarnessPayload(configuration=config),
        created_at=now,
    )
    state = persistence.states[cid]
    persistence.states[cid] = state.model_copy(
        update={"commands": {**state.commands, switch.id: switch}}
    )

    assert await mgr.reap_if_eligible(cid) is False
    with pytest.raises(DomainError) as exc:
        await mgr.close_idle(cid, reason="client_close")
    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert mgr.get_runtime(cid) is not None

    settled = switch.model_copy(update={"status": CommandStatus.SETTLED})
    state = persistence.states[cid]
    persistence.states[cid] = state.model_copy(
        update={"commands": {**state.commands, switch.id: settled}}
    )
    assert await mgr.close_idle(cid, reason="client_close") is True
    assert mgr.get_runtime(cid) is None
    assert "session_closed" in {e.type for e in persistence.events[cid]}
    # Without a local runtime the close reports False instead of success.
    assert await mgr.close_idle(cid, reason="client_close") is False
    await mgr.shutdown()


class _DeletedAfterReservation(MemoryPersistence):
    """Another worker deletes the conversation once the session close is durable."""

    armed = False
    lifecycle_commits = 0

    async def commit_runtime_lifecycle(self, *args: Any, **kwargs: Any) -> Any:
        events = await super().commit_runtime_lifecycle(*args, **kwargs)
        self.lifecycle_commits += 1
        if self.armed:
            self.armed = False
            cid = args[0]
            state = self.states[cid]
            self.states[cid] = state.model_copy(
                update={
                    "conversation": state.conversation.model_copy(
                        update={"deleted_at": state.conversation.updated_at}
                    )
                }
            )
        return events


async def _started_manager(
    store: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> tuple[RuntimeManager, UUID]:
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    return mgr, cid


@pytest.mark.asyncio
@pytest.mark.parametrize("forced", [False, True], ids=["process-crash", "split-forced-kill"])
async def test_remote_process_failure_stream_rebases_events_and_releases_runtime(
    forced: bool,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryPersistence()
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _RemoteFakeAdapter)
    manager, cid = await _started_manager(store, registry, short_policy, workdir, now)
    managed = manager.get_runtime(cid)
    assert managed is not None and managed.process is not None
    handle = managed.process
    assert isinstance(handle, RemoteProcessHandle)
    process_id = managed.process_record.id
    tasks = list(managed.tasks)
    original_commit = store.commit_runtime_lifecycle
    raced = False

    async def commit_with_concurrent_update(*args: Any, **kwargs: Any) -> Any:
        nonlocal raced
        if not raced:
            raced = True
            current = await store.get_worker_snapshot(cid)
            changed, events = append_events(
                current, now, [ProviderWarningPayload(message="concurrent update")]
            )
            await store.commit_turn_batch(cid, current.conversation.version, changed, events)
        return await original_commit(*args, **kwargs)

    monkeypatch.setattr(store, "commit_runtime_lifecycle", commit_with_concurrent_update)
    snapshot = ProcessSnapshot(
        pid=4242,
        returncode=-9 if forced else 17,
        forced=forced,
        forced_reason="split_shutdown" if forced else None,
        redacted_stderr_tail="provider failed: [REDACTED]",
        stderr_truncated=True,
        retained_stderr_bytes=27,
    )
    terminal = (
        ProcessForcedTerminationEvent(process_id=process_id, reason="split_shutdown")
        if forced
        else ProcessExitedEvent(process_id=process_id, exit_code=17)
    )
    for event in (
        ProcessSilenceWarningEvent(process_id=process_id),
        ProcessStderrTruncatedEvent(process_id=process_id, retained_bytes=27),
        terminal,
    ):
        handle.on_frame(ProcessFrame(event=event, snapshot=snapshot))
    handle.mark_stream_closed()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=1)

    assert raced
    events = store.events[cid]
    assert (
        sum(
            isinstance(event.payload, ProviderWarningPayload)
            and event.payload.message == "concurrent update"
            for event in events
        )
        == 1
    )
    assert (
        sum(
            isinstance(event.payload, ProviderWarningPayload)
            and event.payload.code == "provider_silence"
            for event in events
        )
        == 1
    )
    types = [event.type for event in events]
    assert types.count("process_stderr_truncated") == 1
    terminal_type = "process_forced_termination" if forced else "process_exited"
    assert types.count(terminal_type) == 1
    assert types.index("process_stderr_truncated") < types.index(terminal_type)
    assert types.count("session_failed") == (0 if forced else 1)
    sequences = [event.sequence for event in events]
    assert sequences == list(range(sequences[0], sequences[0] + len(sequences)))
    process = store.processes[process_id]
    assert process.status.value == ("terminated" if forced else "failed")
    assert process.exit_code == snapshot.returncode
    assert process.redacted_stderr_tail == snapshot.redacted_stderr_tail
    assert manager.get_runtime(cid) is None
    assert managed.closed and not managed.tasks
    assert not manager._idle_tasks
    event_count = len(events)
    await manager.shutdown()
    assert len(store.events[cid]) == event_count


@pytest.mark.asyncio
async def test_close_idle_frees_slot_when_terminal_persist_fails(
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    """A reserved close whose process settlement fails must not pin the runtime."""
    store = _DeletedAfterReservation()
    mgr, cid = await _started_manager(store, registry, short_policy, workdir, now)
    store.armed = True

    with pytest.raises(DomainError) as exc:
        await mgr.close_idle(cid, reason="client_close")

    # The session close was reserved, then the terminal persist hit the delete.
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert "session_closed" in {e.type for e in store.events[cid]}
    assert mgr.get_runtime(cid) is None
    assert not mgr._runtimes
    assert not mgr._idle_tasks
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_close_frees_slot_when_terminal_persist_fails(
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    """The unreserved close path tears the runtime down on a persist failure too."""

    class SnapshotGone(MemoryPersistence):
        armed = False

        async def get_snapshot(self, conversation_id: UUID, owner_id: str) -> ConversationState:
            if self.armed:
                raise DomainError(ErrorCode.NOT_FOUND, "conversation not found")
            return await super().get_snapshot(conversation_id, owner_id)

    store = SnapshotGone()
    mgr, cid = await _started_manager(store, registry, short_policy, workdir, now)
    store.armed = True

    with pytest.raises(DomainError) as exc:
        await mgr.close(cid, reason="deleted")

    assert exc.value.code is ErrorCode.NOT_FOUND
    assert mgr.get_runtime(cid) is None
    assert not mgr._runtimes
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_close_idle_forces_process_when_adapter_close_times_out(
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    """The reserved close escalates like the unreserved one instead of leaking the process."""
    store = MemoryPersistence()
    remote_registry = AdapterRegistry()
    remote_registry.register(HarnessKind.OPENCODE, _RemoteFakeAdapter)
    mgr, cid = await _started_manager(
        store,
        remote_registry,
        short_policy.model_copy(update={"graceful_close_timeout": 0.05}),
        workdir,
        now,
    )
    managed = mgr.get_runtime(cid)
    assert managed is not None and managed.process is not None

    async def _hang(_session: HarnessSession) -> None:
        await asyncio.sleep(10)

    managed.adapter.close = _hang  # type: ignore[method-assign]
    forced = AsyncMock()
    managed.process.force_terminate = forced  # type: ignore[method-assign]

    assert await mgr.close_idle(cid, reason="client_close") is True

    # The first escalation is the timeout; teardown may force again afterwards.
    forced.assert_awaited()
    assert forced.await_args_list[0].kwargs["reason"] == "graceful_close_timeout"
    assert mgr.get_runtime(cid) is None
    await mgr.shutdown()


class _ReattachingAdapter(ResumingSdkAdapter):
    """An adapter whose split session outlived the proxy."""

    reattached: list[SplitStreamCursor] = []
    # What the split answers the reattach with, when it does not take it.
    refusal: Exception | None = None
    hang = False

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.cursor: SplitStreamCursor | None = None
        self.detached = False

    def import_seen(self, native_ids: frozenset[str], stream_offsets: frozenset[str]) -> None:
        pass

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(), frozenset()

    def split_cursor(self) -> SplitStreamCursor | None:
        return self.cursor

    async def reattach(
        self,
        session: HarnessSession,
        *,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
    ) -> None:
        if type(self).hang:
            await asyncio.sleep(3600)
        refusal = type(self).refusal
        if refusal is not None:
            raise refusal
        type(self).reattached.append(cursor)
        self.cursor = cursor

    async def detach(self) -> None:
        self.detached = True

    def shares_sandbox(self, other: object) -> bool:
        return isinstance(other, type(self))


def _reattach_setup(
    store: MemoryPersistence, workdir: Path, now: datetime
) -> tuple[UUID, HarnessConfiguration, SplitStreamCursor]:
    from talktoharnesses.domain.models import LaunchSnapshot

    state = make_state(now=now, workdir=workdir)
    assert state.binding is not None
    launch = LaunchSnapshot(
        harness_version="test-1",
        working_directory=str(workdir),
        adapter_version="0",
        capabilities=HarnessCapabilities(
            kind=HarnessKind.OPENCODE, version="test-1", supports_resume=True
        ),
    )
    binding = state.binding.model_copy(
        update={"native_session_id": "native-1", "launch_snapshot": launch, "session_model": "m1"}
    )
    store.seed(state.model_copy(update={"binding": binding}))
    cid = state.conversation.id
    store.ownership[cid] = ConversationLease("worker-a", 3, datetime.now(UTC) + timedelta(hours=1))
    cursor = SplitStreamCursor(binding_id=binding.id, session_id=uuid4(), frame_id=9)
    return cid, binding.configuration, cursor


@pytest.mark.asyncio
async def test_reattach_for_recovery_installs_a_runtime_on_the_surviving_session(
    short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    store = MemoryPersistence()
    cid, configuration, cursor = _reattach_setup(store, workdir, now)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _ReattachingAdapter)
    _ReattachingAdapter.reattached = []
    mgr = RuntimeManager(store, registry, policy=short_policy)

    assert await _reattach(mgr, cid, configuration, cursor) is Reattach.ADOPTED

    managed = mgr.get_runtime(cid)
    assert managed is not None
    assert managed.session.native_session_id == "native-1"
    # The surviving session still runs on the baseline the binding recorded.
    assert managed.session.session_model == "m1"
    assert _ReattachingAdapter.reattached == [cursor]
    assert [p.status for p in store.processes.values()] == [ProcessStatus.RUNNING]
    # The harness never stopped, so no session event is committed.
    assert "session_resumed" not in {e.type for e in store.events.get(cid, [])}
    await mgr.close(cid, reason="test")


async def _reattach(
    mgr: RuntimeManager, cid: UUID, configuration: HarnessConfiguration, cursor: SplitStreamCursor
) -> Reattach:
    return await mgr.split_sessions.reattach(
        cid, "owner-1", configuration, cursor, lease=WorkerFence(worker_id="worker-a", fence=3)
    )


def _reattach_manager(
    store: MemoryPersistence, policy: RuntimePolicy, workdir: Path, now: datetime
) -> tuple[RuntimeManager, UUID, HarnessConfiguration, SplitStreamCursor]:
    """A manager about to reattach to the split session the committed cursor names."""
    cid, configuration, cursor = _reattach_setup(store, workdir, now)
    store.states[cid] = store.states[cid].model_copy(update={"split_stream": cursor})
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _ReattachingAdapter)
    FakeAdapter.instances.clear()
    return RuntimeManager(store, registry, policy=policy), cid, configuration, cursor


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "verdict",
    [
        ErrorCode.NOT_FOUND,
        ErrorCode.INVALID_CURSOR,
        ErrorCode.CONVERSATION_BUSY,
        ErrorCode.PROTOCOL_ERROR,
        None,
    ],
    ids=["session-gone", "frames-gone", "still-attached", "unreachable", "split-silent"],
)
async def test_a_reattach_that_is_given_up_closes_the_session_and_clears_its_cursor(
    verdict: ErrorCode | None, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """Recovery reattaches before anything else, so one silent split must not
    hold it up for good; and what it gives up must not be reattached to again."""
    store = MemoryPersistence()
    mgr, cid, configuration, cursor = _reattach_manager(
        store, short_policy.model_copy(update={"start_resume_timeout": 0.05}), workdir, now
    )
    _ReattachingAdapter.hang = verdict is None
    _ReattachingAdapter.refusal = DomainError(verdict, "refused") if verdict else None

    try:
        assert await _reattach(mgr, cid, configuration, cursor) is Reattach.GIVEN_UP
    finally:
        _ReattachingAdapter.hang, _ReattachingAdapter.refusal = False, None

    adapter = FakeAdapter.instances[-1]
    assert isinstance(adapter, _ReattachingAdapter)
    assert adapter.closed and not adapter.detached
    assert mgr.get_runtime(cid) is None
    assert store.processes == {}
    # Gone from the store, so recovery decides again as without a split session.
    assert store.states[cid].split_stream is None


def _left_as_it_was(
    mgr: RuntimeManager, store: MemoryPersistence, cid: UUID, cursor: SplitStreamCursor
) -> None:
    """The split session was let go of, not closed, and its cursor stands."""
    adapter = FakeAdapter.instances[-1]
    assert isinstance(adapter, _ReattachingAdapter)
    assert adapter.detached and not adapter.closed
    assert mgr.get_runtime(cid) is None
    assert store.states[cid].split_stream == cursor


def _write_by_a_client(store: MemoryPersistence, cid: UUID) -> None:
    """What an approval answer does to the conversation: its version moves."""
    state = store.states[cid]
    store.states[cid] = state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"version": state.conversation.version + 1}
            )
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["while-the-split-is-asked", "under-the-commit"])
async def test_a_client_write_during_a_reattach_does_not_cost_the_turn_its_session(
    when: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """A reattach waits up to 23.5 s for the split, and clients keep writing.

    Until 2026-11-13 the process row was committed on the snapshot read before
    the split was asked. An approval answered meanwhile made that commit
    conflict, which was read as a reattach given up: the session of the very
    turn that was answered was closed and its cursor cleared.
    """
    store = MemoryPersistence()
    mgr, cid, configuration, cursor = _reattach_manager(store, short_policy, workdir, now)
    commit = store.commit_runtime_lifecycle

    class AnsweredMeanwhile(_ReattachingAdapter):
        async def reattach(self, session: HarnessSession, **kwargs: Any) -> None:
            await super().reattach(session, **kwargs)
            _write_by_a_client(store, cid)

    async def conflicting_once(conversation_id: UUID, *args: Any, **kwargs: Any) -> Any:
        store.commit_runtime_lifecycle = commit  # type: ignore[method-assign]
        _write_by_a_client(store, cid)
        return await commit(conversation_id, *args, **kwargs)

    if when == "while-the-split-is-asked":
        mgr._registry._factories[HarnessKind.OPENCODE] = AnsweredMeanwhile
    else:
        store.commit_runtime_lifecycle = conflicting_once  # type: ignore[method-assign]

    assert await _reattach(mgr, cid, configuration, cursor) is Reattach.ADOPTED

    managed = mgr.get_runtime(cid)
    assert managed is not None and isinstance(managed.adapter, _ReattachingAdapter)
    assert not managed.adapter.closed and not managed.adapter.detached
    assert store.states[cid].split_stream == cursor
    assert [p.status for p in store.processes.values()] == [ProcessStatus.RUNNING]
    await mgr.close(cid, reason="test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["write-fails", "version-keeps-moving", "split-answers-otherwise", "cursor-is-not-cleared"],
)
async def test_a_reattach_that_fails_here_leaves_the_session_as_it_was(
    failure: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """Only the split's own verdict gives a session up.

    A write that does not go through, or an answer that says nothing about
    the session, leaves the turn on its split with its cursor: a later
    recovery reattaches. Giving up a session whose cursor cannot be cleared
    must not close it either, or the next recovery finds a cursor that names
    a session that is gone.
    """
    store = MemoryPersistence()
    mgr, cid, configuration, cursor = _reattach_manager(store, short_policy, workdir, now)

    async def failing(*args: Any, **kwargs: Any) -> Any:
        if failure == "version-keeps-moving":
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "optimistic concurrency conflict")
        raise RuntimeError("database is away")

    if failure == "split-answers-otherwise":
        _ReattachingAdapter.refusal = DomainError(ErrorCode.INVALID_STATE, "split is confused")
    else:
        store.commit_runtime_lifecycle = failing  # type: ignore[method-assign]
        if failure == "cursor-is-not-cleared":
            _ReattachingAdapter.refusal = DomainError(ErrorCode.NOT_FOUND, "session not found")

    try:
        assert await _reattach(mgr, cid, configuration, cursor) is Reattach.LEFT
    finally:
        _ReattachingAdapter.refusal = None

    _left_as_it_was(mgr, store, cid, cursor)
    assert store.processes == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancelled", "lease-lost"])
async def test_an_interrupted_reattach_leaves_the_session_for_the_next_owner(
    interruption: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """A second restart, or a lost lease, while recovery reattaches.

    The rollback of a failed reattach closes the split session. Closing it
    here would end the very turn the next owner is about to reattach to.
    """
    store = MemoryPersistence()
    mgr, cid, configuration, cursor = _reattach_manager(store, short_policy, workdir, now)

    if interruption == "cancelled":
        _ReattachingAdapter.hang = True
        try:
            reattaching = asyncio.create_task(_reattach(mgr, cid, configuration, cursor))
            await asyncio.sleep(0.01)
            reattaching.cancel()
            with pytest.raises(asyncio.CancelledError):
                await reattaching
        finally:
            _ReattachingAdapter.hang = False
    else:
        # Another worker took the conversation over while the split answered.
        store.ownership[cid] = ConversationLease(
            "worker-b", 4, datetime.now(UTC) + timedelta(hours=1)
        )
        with pytest.raises(DomainError) as exc:
            await _reattach(mgr, cid, configuration, cursor)
        assert exc.value.code is ErrorCode.STALE_OWNER

    _left_as_it_was(mgr, store, cid, cursor)


@pytest.mark.asyncio
@pytest.mark.parametrize("refused", ["shutting-down", "no-slot", "runtime-there"])
async def test_a_reattach_refused_before_the_split_is_asked_leaves_the_session(
    refused: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """Without a slot the split is not asked, so nothing is known of the turn.

    A manager that is shutting down leaves it to the next process, one at
    capacity to a later recovery. Until 2026-11-13 such a refusal failed the
    recovery, which also closed the runtime a command had just started.
    """
    store = MemoryPersistence()
    policy = short_policy.model_copy(
        update={"idle_reap": 60, "max_runtimes": 0 if refused == "no-slot" else 4}
    )
    mgr, cid, configuration, cursor = _reattach_manager(store, policy, workdir, now)
    if refused == "shutting-down":
        mgr._shutting_down = True
    elif refused == "runtime-there":
        await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=configuration)
        store.states[cid] = store.states[cid].model_copy(update={"split_stream": cursor})
    started = list(FakeAdapter.instances)

    assert await _reattach(mgr, cid, configuration, cursor) is Reattach.LEFT

    # No adapter was made for it, and what runs there keeps running.
    assert FakeAdapter.instances == started
    assert all(not adapter.closed for adapter in started)
    assert (mgr.get_runtime(cid) is not None) is (refused == "runtime-there")
    assert store.states[cid].split_stream == cursor
    mgr._shutting_down = False
    await mgr.shutdown()


def _put_turn_in_flight(
    store: MemoryPersistence, cid: UUID, now: datetime, cursor: SplitStreamCursor | None
) -> UUID:
    """Make the conversation's turn run, delivered, with ``cursor`` committed."""
    submitted = submit_turn(store.states[cid], prompt="go", idempotency_key="turn", now=now)
    running = start_turn(submitted.state, now=now).state
    assert running.active_turn is not None and running.active_turn.command_id is not None
    command_id = running.active_turn.command_id
    delivered = running.commands[command_id].model_copy(
        update={"status": CommandStatus.DELIVERED, "delivered_at": now}
    )
    store.states[cid] = running.model_copy(
        update={"commands": {**running.commands, command_id: delivered}, "split_stream": cursor}
    )
    return command_id


async def _reattached_manager(
    store: MemoryPersistence, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> tuple[RuntimeManager, UUID, SplitStreamCursor, _ReattachingAdapter]:
    """A manager holding one runtime reattached to a split session."""
    cid, configuration, cursor = _reattach_setup(store, workdir, now)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _ReattachingAdapter)
    _ReattachingAdapter.reattached = []
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    assert await _reattach(mgr, cid, configuration, cursor) is Reattach.ADOPTED
    managed = mgr.get_runtime(cid)
    assert managed is not None and isinstance(managed.adapter, _ReattachingAdapter)
    return mgr, cid, cursor, managed.adapter


@pytest.mark.asyncio
async def test_shutdown_leaves_a_turn_in_flight_running_on_its_split(
    short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """A proxy restart must not end the turns its splits are running.

    Before 2026-11-12 shutdown interrupted every runtime and closed its split
    session, so the next process found nothing to reattach to.
    """
    store = MemoryPersistence()
    mgr, cid, cursor, adapter = await _reattached_manager(store, short_policy, workdir, now)
    command_id = _put_turn_in_flight(store, cid, now, cursor)
    events_before = [event.type for event in store.events.get(cid, [])]

    await mgr.shutdown()

    assert adapter.detached
    assert not adapter.closed
    assert adapter.interrupt_calls == 0
    assert mgr.get_runtime(cid) is None
    # As a crash would leave it, which is what recovery reattaches from.
    state = store.states[cid]
    assert state.active_turn is not None
    assert state.commands[command_id].status is CommandStatus.DELIVERED
    assert state.split_stream == cursor
    assert [event.type for event in store.events.get(cid, [])] == events_before
    assert [process.status for process in store.processes.values()] == [ProcessStatus.RUNNING]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["idle", "no-cursor", "cursor-of-another-session"])
async def test_shutdown_closes_a_session_nothing_would_reattach_to(
    case: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    store = MemoryPersistence()
    mgr, cid, cursor, adapter = await _reattached_manager(store, short_policy, workdir, now)
    if case == "no-cursor":
        _put_turn_in_flight(store, cid, now, None)
    elif case == "cursor-of-another-session":
        _put_turn_in_flight(store, cid, now, cursor.model_copy(update={"session_id": uuid4()}))

    await mgr.shutdown()

    assert not adapter.detached
    assert adapter.closed
    assert mgr.get_runtime(cid) is None
    assert "session_closed" in [event.type for event in store.events[cid]]


@pytest.mark.asyncio
async def test_shutdown_detaches_from_all_its_turns_at_once(
    short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """One after the other, a few slow splits would use up the shutdown
    budget, and what is not detached in time is interrupted and closed."""
    both = asyncio.Barrier(2)

    class Slow(_ReattachingAdapter):
        async def detach(self) -> None:
            # Passes only while the other runtime is being detached as well.
            await both.wait()
            await super().detach()

    store = MemoryPersistence()
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, Slow)
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    adapters: list[object] = []
    for _ in range(2):
        cid, configuration, cursor = _reattach_setup(store, workdir, now)
        assert await _reattach(mgr, cid, configuration, cursor) is Reattach.ADOPTED
        managed = mgr.get_runtime(cid)
        assert managed is not None
        adapters.append(managed.adapter)
        _put_turn_in_flight(store, cid, now, cursor)

    await mgr.shutdown()

    assert all(isinstance(a, Slow) and a.detached and not a.closed for a in adapters)


class _SplitProcessAdapter(_ReattachingAdapter):
    """A split session with a split-supervised process, as Codex or Grok have."""

    terminated: list[str | None] = []

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)

        async def terminate(reason: str | None) -> None:
            type(self).terminated.append(reason)

        self.process_handle = RemoteProcessHandle(pid=4242, terminate=terminate)

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        session = await super().start(request)
        self.cursor = SplitStreamCursor(binding_id=request.binding_id, session_id=uuid4())
        return session

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        session = await super().resume(request)
        self.cursor = SplitStreamCursor(binding_id=request.binding_id, session_id=uuid4())
        return session


@pytest.mark.asyncio
async def test_detaching_at_shutdown_keeps_the_split_supervised_process(
    short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    assert state.binding is not None
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _SplitProcessAdapter)
    _SplitProcessAdapter.terminated = []
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    await mgr.start(
        conversation_id=cid, owner_id="owner-1", configuration=state.binding.configuration
    )
    managed = mgr.get_runtime(cid)
    assert managed is not None and isinstance(managed.adapter, _SplitProcessAdapter)
    process = managed.process
    assert process is not None
    # The session's start committed its cursor: no event batch has, and the
    # turn is reattachable all the same, from the session's first frame.
    started_at = managed.adapter.split_cursor()
    assert started_at is not None and started_at.frame_id == 0
    assert store.states[cid].split_stream == started_at
    _put_turn_in_flight(store, cid, now, started_at)

    await mgr.shutdown()

    assert managed.adapter.detached
    # Terminating the process would end the session the turn continues on.
    assert _SplitProcessAdapter.terminated == []
    assert not process.forced
    assert mgr.get_runtime(cid) is None
    assert "session_closed" not in [event.type for event in store.events[cid]]


class _OutdatedSandboxAdapter(_ReattachingAdapter):
    """Adapters of one sandbox, which becomes outdated while sessions run in it."""

    outdated = False

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        if type(self).outdated:
            raise SandboxReplacementDeferred(
                config.kind, "tth-opencode", part="container", sessions=2
            )
        return await super().probe(config)


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["start", "candidate", "recovery-resume"])
async def test_a_start_an_outdated_sandbox_defers_closes_the_idle_sessions_there(
    how: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """An outdated sandbox is replaced once its split holds no session.

    A runtime waiting for its next turn would hold that up until its idle reap,
    and for good while it keeps getting turns; a turn in flight must stay.
    """
    store = MemoryPersistence()
    idle, busy, starting = (make_state(now=now, workdir=workdir) for _ in range(3))
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _OutdatedSandboxAdapter)
    _OutdatedSandboxAdapter.outdated = False
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))
    for state in (idle, busy, starting):
        store.seed(state)
    for state in (idle, busy):
        assert state.binding is not None
        await mgr.start(
            conversation_id=state.conversation.id,
            owner_id="owner-1",
            configuration=state.binding.configuration,
        )
    _put_turn_in_flight(store, busy.conversation.id, now, None)
    assert starting.binding is not None

    starting_id = starting.conversation.id
    store.ownership[starting_id] = ConversationLease(
        "worker-a", 1, datetime.now(UTC) + timedelta(hours=1)
    )
    configuration = starting.binding.configuration

    async def start_session() -> object:
        # Every way a session starts: a command's, a switch's or rotation's
        # candidate, and recovery's native resume.
        if how == "start":
            return await mgr.start(
                conversation_id=starting_id, owner_id="owner-1", configuration=configuration
            )
        if how == "candidate":
            return await mgr.start_candidate(
                conversation_id=starting_id,
                owner_id="owner-1",
                binding_id=uuid4(),
                configuration=configuration,
            )
        return await mgr.resume_for_recovery(
            starting_id,
            "owner-1",
            configuration,
            "native-1",
            lease=WorkerFence(worker_id="worker-a", fence=1),
            expected_binding_kind=HarnessKind.OPENCODE,
            previous_launch=None,
        )

    _OutdatedSandboxAdapter.outdated = True
    try:
        with pytest.raises(DomainError) as exc:
            await start_session()
    finally:
        _OutdatedSandboxAdapter.outdated = False

    # Retryable: the command is delivered again once the sandbox was replaced.
    assert exc.value.code is ErrorCode.SANDBOX_PREPARING
    assert mgr.get_runtime(idle.conversation.id) is None
    closed = [e for e in store.events[idle.conversation.id] if e.type == "session_closed"]
    assert [e.payload.reason for e in closed] == ["sandbox_outdated"]  # type: ignore[union-attr]
    assert mgr.get_runtime(busy.conversation.id) is not None
    assert "session_closed" not in [e.type for e in store.events[busy.conversation.id]]
    await mgr.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["start", "resume", "recovery-resume"])
async def test_a_session_commits_its_stream_cursor_when_it_starts(
    how: str, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """A turn is reattachable before its session's first event batch.

    Until 2026-11-12 the cursor first appeared with that batch, so a proxy
    that stopped earlier left a turn nothing could reattach to; and after a
    resume the cursor still named the previous split session.
    """
    store = MemoryPersistence()
    cid, configuration, previous = _reattach_setup(store, workdir, now)
    store.states[cid] = store.states[cid].model_copy(update={"split_stream": previous})
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, _SplitProcessAdapter)
    mgr = RuntimeManager(store, registry, policy=short_policy.model_copy(update={"idle_reap": 60}))

    if how == "start":
        await mgr.start(conversation_id=cid, owner_id="owner-1", configuration=configuration)
    elif how == "resume":
        await mgr.resume(
            conversation_id=cid,
            owner_id="owner-1",
            configuration=configuration,
            native_session_id="native-1",
        )
    else:
        await mgr.resume_for_recovery(
            cid,
            "owner-1",
            configuration,
            "native-1",
            lease=WorkerFence(worker_id="worker-a", fence=3),
            expected_binding_kind=HarnessKind.OPENCODE,
            previous_launch=None,
        )

    managed = mgr.get_runtime(cid)
    assert managed is not None and isinstance(managed.adapter, _SplitProcessAdapter)
    held = managed.adapter.split_cursor()
    assert held is not None and held.session_id != previous.session_id
    assert store.states[cid].split_stream == held
    await mgr.close(cid, reason="test")


@pytest.mark.asyncio
@pytest.mark.parametrize("continues", [True, False], ids=["turn-in-flight", "idle"])
async def test_letting_go_detaches_a_turn_in_flight_and_closes_an_idle_session(
    continues: bool, short_policy: RuntimePolicy, workdir: Path, now: datetime
) -> None:
    """What a worker does with a runtime it may no longer own."""
    store = MemoryPersistence()
    mgr, cid, cursor, adapter = await _reattached_manager(store, short_policy, workdir, now)
    if continues:
        _put_turn_in_flight(store, cid, now, cursor)
    events_before = [event.type for event in store.events.get(cid, [])]

    await mgr.split_sessions.let_go(cid, reason="lease_lost")

    assert mgr.get_runtime(cid) is None
    assert adapter.detached is continues
    assert adapter.closed is not continues
    assert adapter.interrupt_calls == 0
    types = [event.type for event in store.events.get(cid, [])]
    if continues:
        # Nothing is written without the lease.
        assert types == events_before
        assert store.states[cid].active_turn is not None
    else:
        closed = [e for e in store.events[cid] if e.type == "session_closed"]
        assert [e.payload.reason for e in closed] == ["lease_lost"]  # type: ignore[union-attr]
    # Letting go of a conversation that has no runtime is a no-op.
    await mgr.split_sessions.let_go(cid, reason="lease_lost")
    await mgr.shutdown()


@pytest.mark.asyncio
async def test_shutdown_force_phase_forces_runtime_already_in_closing_phase(
    workdir: Path, now: datetime
) -> None:
    """A runtime stuck in CLOSING when graceful shutdown times out is still force-closed."""
    from talktoharnesses.runtime.managed_runtime import RuntimePhase

    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    assert state.binding is not None

    terminated: list[str | None] = []

    async def terminate(reason: str | None) -> None:
        terminated.append(reason)

    adapter = _RemoteFakeAdapter()
    adapter.process_handle = RemoteProcessHandle(pid=5151, terminate=terminate)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, lambda: adapter)
    manager = RuntimeManager(
        store,
        registry,
        policy=RuntimePolicy(idle_reap=60, shutdown_budget=2, graceful_close_timeout=0.5),
    )
    await manager.start(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        configuration=state.binding.configuration,
    )
    managed = manager._runtimes[state.conversation.id]
    # Simulate graceful close having transitioned ACTIVE -> CLOSING before timing out.
    assert managed.begin_close() is True
    assert managed.phase is RuntimePhase.CLOSING

    await manager._force_all(asyncio.get_running_loop().time() + 1.0)

    assert terminated[0] == "shutdown"
    assert managed.process is not None and managed.process.forced_reason == "shutdown"
    assert managed.phase is RuntimePhase.CLOSED
    assert managed.terminal_persisted is True
    assert manager.live_runtime_count() == 0
    types = [event.type for event in store.events[state.conversation.id]]
    assert types.count("process_forced_termination") == 1
    assert types.count("session_closed") == 1


@pytest.mark.asyncio
async def test_shutdown_force_phase_skips_runtime_already_closed_idempotently(
    workdir: Path, now: datetime
) -> None:
    """A runtime already in CLOSED is skipped by _force_all without duplicate teardown."""
    from talktoharnesses.runtime.managed_runtime import RuntimePhase

    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    assert state.binding is not None

    terminated: list[str | None] = []

    async def terminate(reason: str | None) -> None:
        terminated.append(reason)

    adapter = _RemoteFakeAdapter()
    adapter.process_handle = RemoteProcessHandle(pid=5252, terminate=terminate)
    registry = AdapterRegistry()
    registry.register(HarnessKind.OPENCODE, lambda: adapter)
    manager = RuntimeManager(
        store,
        registry,
        policy=RuntimePolicy(idle_reap=60, shutdown_budget=2, graceful_close_timeout=0.5),
    )
    await manager.start(
        conversation_id=state.conversation.id,
        owner_id="owner-1",
        configuration=state.binding.configuration,
    )
    managed = manager._runtimes[state.conversation.id]
    assert managed.mark_closed() is True
    assert managed.phase is RuntimePhase.CLOSED
    events_before = list(store.events[state.conversation.id])

    await manager._force_all(asyncio.get_running_loop().time() + 1.0)

    assert terminated == []
    assert managed.phase is RuntimePhase.CLOSED
    assert store.events[state.conversation.id] == events_before
    assert manager.live_runtime_count() == 0
