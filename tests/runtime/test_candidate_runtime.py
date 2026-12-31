"""Transient candidate runtimes for durable switching and rotation."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from tests.runtime.fakes import (
    FakeAdapter,
    MemoryPersistence,
    SeedReply,
    conversation_id_of,
    make_state,
)

from talktoharnesses.domain import DomainError, ErrorCode, HarnessKind
from talktoharnesses.domain.enums import ProcessStatus
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers import AdapterRegistry, HarnessSession, StartSessionRequest
from talktoharnesses.remote.handle import ProcessFrame, ProcessSnapshot, RemoteProcessHandle
from talktoharnesses.runtime import RuntimeManager, RuntimePolicy
from talktoharnesses.runtime.events import ProcessExitedEvent


class FakeSdkAdapter(FakeAdapter):
    """Candidate without a child process; exercises the SDK-managed path."""

    sdk_managed = True


def _registry(factory: Callable[[], FakeAdapter]) -> AdapterRegistry:
    reg = AdapterRegistry()
    reg.register(HarnessKind.OPENCODE, factory)  # type: ignore[arg-type]
    return reg


@pytest.mark.asyncio
async def test_candidate_starts_without_touching_live_state(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    binding_id = uuid4()

    candidate = await mgr.start_candidate(
        conversation_id=cid,
        owner_id="owner-1",
        binding_id=binding_id,
        configuration=state.binding.configuration,
    )

    assert candidate.session.binding_id == binding_id
    assert candidate.session.native_session_id
    assert candidate.process_record.status is ProcessStatus.RUNNING
    # The candidate is invisible to the conversation and wrote no durable rows.
    assert mgr.get_runtime(cid) is None
    assert mgr.get_candidate(binding_id) is candidate
    assert persistence.events[cid] == []
    assert persistence.processes == {}
    assert persistence.launch_history[cid] == []
    assert persistence.states[cid].binding is state.binding

    await mgr.close_candidate(binding_id)
    assert mgr.get_candidate(binding_id) is None
    await mgr.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handoff", "prompts"),
    [("", []), ("[user]: hello", ["[user]: hello"])],
    ids=["empty-handoff-sends-no-synthetic-turn", "drains-content-until-terminal"],
)
async def test_seed_submits_the_handoff_without_persisting_events(
    handoff: str,
    prompts: list[str],
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    adapters: list[FakeAdapter] = []

    def factory() -> FakeAdapter:
        adapter = FakeSdkAdapter()
        adapters.append(adapter)
        return adapter

    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    mgr = RuntimeManager(store, _registry(factory), policy=short_policy)
    binding_id = uuid4()

    candidate = await mgr.start_candidate(
        conversation_id=state.conversation.id,
        owner_id=state.conversation.owner_id,
        binding_id=binding_id,
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    await mgr.seed_candidate(candidate, handoff)

    assert [request.prompt for request in adapters[0].submissions] == prompts
    # Seeding never publishes or persists the candidate's own events.
    assert store.events[state.conversation.id] == []
    await mgr.close_candidate(binding_id)
    assert adapters[0].closed is True


@pytest.mark.parametrize(
    ("seed_reply", "code"),
    [
        ("interaction", ErrorCode.PROTOCOL_ERROR),
        ("failed", ErrorCode.PROTOCOL_ERROR),
        ("foreign_turn", ErrorCode.PROTOCOL_ERROR),
        ("silent", ErrorCode.PROTOCOL_ERROR),
        ("hang", ErrorCode.RUNTIME_TIMEOUT),
    ],
)
@pytest.mark.asyncio
async def test_seed_rejects_unusable_candidate(
    seed_reply: SeedReply,
    code: ErrorCode,
    short_policy: RuntimePolicy,
    workdir: Path,
    now: datetime,
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    mgr = RuntimeManager(
        store,
        _registry(lambda: FakeSdkAdapter(seed_reply=seed_reply)),
        policy=short_policy,
    )
    binding_id = uuid4()

    candidate = await mgr.start_candidate(
        conversation_id=state.conversation.id,
        owner_id=state.conversation.owner_id,
        binding_id=binding_id,
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    with pytest.raises(DomainError) as exc:
        await mgr.seed_candidate(candidate, "[user]: hello", timeout=0.2)
    assert exc.value.code is code

    await mgr.close_candidate(binding_id)
    assert store.events[state.conversation.id] == []


@pytest.mark.asyncio
async def test_promotion_replaces_the_live_runtime(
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
    previous = mgr.get_runtime(cid)
    assert previous is not None

    binding_id = uuid4()
    candidate = await mgr.start_candidate(
        conversation_id=cid,
        owner_id="owner-1",
        binding_id=binding_id,
        configuration=config,
    )
    promoted = await mgr.promote_candidate(cid, binding_id)

    assert promoted is candidate
    assert mgr.get_runtime(cid) is candidate
    assert mgr.get_candidate(binding_id) is None

    await mgr.close_replaced_runtime(previous)
    # Closing the replaced runtime leaves the promoted one live.
    assert mgr.get_runtime(cid) is candidate
    assert previous.closed is True
    assert "session_closed" not in {e.type for e in persistence.events[cid]}

    await mgr.shutdown()


@pytest.mark.asyncio
async def test_candidates_count_against_runtime_capacity(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    policy = short_policy.model_copy(update={"max_runtimes": 1})
    mgr = RuntimeManager(persistence, registry, policy=policy)
    cid = conversation_id_of(persistence)
    config = persistence.states[cid].binding.configuration  # type: ignore[union-attr]
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=config,
    )

    with pytest.raises(DomainError) as exc:
        await mgr.start_candidate(
            conversation_id=cid,
            owner_id="owner-1",
            binding_id=uuid4(),
            configuration=config,
        )
    assert exc.value.code is ErrorCode.CONVERSATION_BUSY

    await mgr.shutdown()


@pytest.mark.asyncio
async def test_stale_binding_closes_the_live_runtime(
    persistence: MemoryPersistence,
    registry: AdapterRegistry,
    short_policy: RuntimePolicy,
) -> None:
    mgr = RuntimeManager(persistence, registry, policy=short_policy)
    cid = conversation_id_of(persistence)
    state = persistence.states[cid]
    assert state.binding is not None
    await mgr.start(
        conversation_id=cid,
        owner_id="owner-1",
        configuration=state.binding.configuration,
    )

    current = await persistence.get_worker_snapshot(cid)
    assert await mgr.ensure_binding_current(cid, current) is not None

    rotated = current.model_copy(
        update={
            "binding": current.binding.model_copy(  # type: ignore[union-attr]
                update={"native_session_id": "replacement-native"}
            )
        }
    )
    assert await mgr.ensure_binding_current(cid, rotated) is None
    assert mgr.get_runtime(cid) is None

    await mgr.shutdown()


@pytest.mark.asyncio
async def test_seed_waits_for_its_own_budget_not_the_start_timeout(
    workdir: Path, now: datetime
) -> None:
    store = MemoryPersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    # A seed is a model turn over the transcript: the start budget does not bound it.
    policy = RuntimePolicy(start_resume_timeout=0.02, handoff_seed_timeout=0.1)
    mgr = RuntimeManager(store, _registry(lambda: FakeSdkAdapter(seed_reply="hang")), policy=policy)
    candidate = await mgr.start_candidate(
        conversation_id=state.conversation.id,
        owner_id=state.conversation.owner_id,
        binding_id=uuid4(),
        configuration=state.binding.configuration,  # type: ignore[union-attr]
    )
    started = asyncio.get_running_loop().time()
    with pytest.raises(DomainError) as exc:
        await mgr.seed_candidate(candidate, "[user]: hello")
    assert exc.value.code is ErrorCode.RUNTIME_TIMEOUT
    assert asyncio.get_running_loop().time() - started >= 0.08
    await mgr.close_candidate(candidate.session.binding_id)


class _ThreadSensitivePersistence(MemoryPersistence):
    """Routes persistence calls through ``sync_to_async(..., thread_sensitive=True)``,
    matching ``DjangoPersistence``'s ``CurrentThreadExecutor`` sensitivity."""

    async def get_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        await sync_to_async(lambda: None, thread_sensitive=True)()
        return await super().get_snapshot(*args, **kwargs)

    async def get_worker_snapshot(self, *args: Any, **kwargs: Any) -> Any:
        await sync_to_async(lambda: None, thread_sensitive=True)()
        return await super().get_worker_snapshot(*args, **kwargs)

    async def commit_runtime_lifecycle(self, *args: Any, **kwargs: Any) -> Any:
        await sync_to_async(lambda: None, thread_sensitive=True)()
        return await super().commit_runtime_lifecycle(*args, **kwargs)


class _ProcessCandidateAdapter(FakeSdkAdapter):
    """Candidate adapter exposing a remote supervised process handle."""

    def __init__(self) -> None:
        super().__init__()
        self.process_handle: RemoteProcessHandle | None = None

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        session = await super().start(request)

        async def _terminate(_reason: str | None) -> None:
            return None

        self.process_handle = RemoteProcessHandle(pid=4242, terminate=_terminate)
        return session


async def _promote_candidate_in_request(mgr: RuntimeManager, state: ConversationState) -> None:
    """Start and promote a candidate inside a short-lived ``CurrentThreadExecutor``."""
    assert state.binding is not None
    binding = state.binding
    binding_id = uuid4()

    async def promote_in_request() -> None:
        await mgr.start_candidate(
            conversation_id=state.conversation.id,
            owner_id=state.conversation.owner_id,
            binding_id=binding_id,
            configuration=binding.configuration,
        )
        await mgr.promote_candidate(state.conversation.id, binding_id)

    def request() -> None:
        async_to_sync(promote_in_request)()

    await sync_to_async(request, thread_sensitive=True)()


@pytest.mark.asyncio
async def test_promoted_candidate_idle_reap_outlives_request_executor(
    workdir: Path, now: datetime
) -> None:
    store = _ThreadSensitivePersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    release_idle = asyncio.Event()
    current_time = now

    async def gated_sleep(_delay: float) -> None:
        await release_idle.wait()
        release_idle.clear()

    policy = RuntimePolicy(idle_reap=1.0)
    mgr = RuntimeManager(
        store,
        _registry(FakeSdkAdapter),
        policy=policy,
        clock=lambda: current_time,
        sleep=gated_sleep,
    )
    try:
        await _promote_candidate_in_request(mgr, state)
        idle_task = mgr._idle_tasks[cid]
        current_time = now + timedelta(seconds=5)
        release_idle.set()
        await asyncio.wait_for(idle_task, timeout=2.0)

        assert mgr.get_runtime(cid) is None
        assert "session_reaped" in {event.type for event in store.events[cid]}
    finally:
        await mgr.shutdown()


@pytest.mark.asyncio
async def test_promoted_candidate_lifecycle_pump_outlives_request_executor(
    workdir: Path, now: datetime
) -> None:
    store = _ThreadSensitivePersistence()
    state = make_state(now=now, workdir=workdir)
    store.seed(state)
    cid = state.conversation.id
    mgr = RuntimeManager(
        store,
        _registry(_ProcessCandidateAdapter),
        policy=RuntimePolicy(idle_reap=60.0),
        clock=lambda: now,
    )
    try:
        await _promote_candidate_in_request(mgr, state)
        managed = mgr.get_runtime(cid)
        assert managed is not None and isinstance(managed.process, RemoteProcessHandle)
        process_id = managed.process_record.id
        tasks = list(managed.tasks)

        managed.process.on_frame(
            ProcessFrame(
                event=ProcessExitedEvent(process_id=process_id, exit_code=17),
                snapshot=ProcessSnapshot(
                    pid=4242,
                    returncode=17,
                    forced=False,
                    forced_reason=None,
                    redacted_stderr_tail="boom",
                    stderr_truncated=False,
                    retained_stderr_bytes=4,
                ),
            )
        )
        managed.process.mark_stream_closed()
        await asyncio.wait_for(asyncio.gather(*tasks), timeout=2.0)

        assert mgr.get_runtime(cid) is None
        assert "process_exited" in {event.type for event in store.events[cid]}
        assert store.processes[process_id].status is ProcessStatus.FAILED
    finally:
        await mgr.shutdown()
