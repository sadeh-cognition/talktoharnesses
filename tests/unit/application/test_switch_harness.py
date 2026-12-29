"""Durable harness switching: acceptance, worker transaction, and compensation."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from tests.runtime.fakes import FakeAdapter, FollowingAdapter, SeedReply
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import RecordingPublisher
from tth_types.public_messages import public_message
from tth_types.sandbox import (
    SandboxPolicy,
    SandboxPolicyRef,
    SandboxPolicyRevision,
    SaveSandboxPolicy,
)

from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import (
    CommandKind,
    CommandStatus,
    DomainError,
    ErrorCode,
    HarnessConfiguration,
    HarnessKind,
    MessageRole,
    append_events,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.enums import TurnStatus
from talktoharnesses.domain.events import ConversationEvent, ProviderWarningPayload
from talktoharnesses.domain.models import Command, Message, SwitchHarnessPayload, Turn
from talktoharnesses.domain.transitions import ConversationState
from talktoharnesses.providers.registry import AdapterRegistry
from talktoharnesses.runtime.manager import RuntimeManager
from talktoharnesses.runtime.policy import RuntimePolicy
from talktoharnesses.sandbox_policies import SandboxPolicyStore


def _now() -> datetime:
    return datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC)


class _SwitchAdapter(FakeAdapter):
    """SDK-managed fake so switching needs no child process or executable."""

    sdk_managed = True

    def __init__(self, kind: HarnessKind, *, seed_reply: SeedReply = "completed") -> None:
        super().__init__(seed_reply=seed_reply)
        self.kind = kind


def _config(kind: HarnessKind, workdir: Path) -> HarnessConfiguration:
    return HarnessConfiguration(kind=kind, working_directory=str(workdir))


def _service(
    workdir: Path,
    *,
    target_seed: SeedReply = "completed",
    target_adapter: type[_SwitchAdapter] | type[FollowingAdapter] = _SwitchAdapter,
    sandbox_policies: SandboxPolicyStore | None = None,
) -> tuple[TalkToHarnessesService, MemoryPersistence, RecordingPublisher, list[FakeAdapter]]:
    persistence = MemoryPersistence()
    adapters: list[FakeAdapter] = []

    def factory(kind: HarnessKind, seed_reply: SeedReply) -> FakeAdapter:
        adapter_type = target_adapter if kind is HarnessKind.CODEX else _SwitchAdapter
        adapter = adapter_type(kind, seed_reply=seed_reply)
        adapters.append(adapter)
        return adapter

    registry = AdapterRegistry()
    registry.register(HarnessKind.GROK, lambda: factory(HarnessKind.GROK, "completed"))  # type: ignore[arg-type]
    registry.register(HarnessKind.CODEX, lambda: factory(HarnessKind.CODEX, target_seed))  # type: ignore[arg-type]
    publisher = RecordingPublisher()
    runtime = RuntimeManager(
        persistence,
        registry,
        policy=RuntimePolicy(start_resume_timeout=2.0, graceful_close_timeout=0.3),
        clock=_now,
    )
    service = TalkToHarnessesService(
        persistence, registry, publisher, _now, runtime, sandbox_policies=sandbox_policies
    )
    return service, persistence, publisher, adapters


async def _conversation_on_grok(
    service: TalkToHarnessesService,
    workdir: Path,
) -> tuple[UUID, UUID]:
    """Create a probed GROK conversation and a probed CODEX switch target."""
    source = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, workdir),
    )
    await service.probe_harness("owner", source.id)
    target = await service.create_harness(
        "owner",
        name="b",
        configuration=_config(HarnessKind.CODEX, workdir),
    )
    await service.probe_harness("owner", target.id)
    snapshot = await service.create_conversation("owner", source.id)
    return snapshot.detail.conversation.id, target.id


def _seed_retained_turn(persistence: MemoryPersistence, conversation_id: UUID) -> None:
    """Give the conversation one completed turn so the handoff is non-empty."""
    turn_id = uuid4()
    message_id = uuid4()
    persistence.turns[conversation_id][turn_id] = Turn(
        id=turn_id,
        conversation_id=conversation_id,
        status=TurnStatus.COMPLETED,
        user_message_id=message_id,
        created_at=_now(),
        completed_at=_now(),
    )
    persistence.turn_order[conversation_id].append(turn_id)
    persistence.messages[conversation_id][message_id] = Message(
        id=message_id,
        turn_id=turn_id,
        role=MessageRole.USER,
        text="build the thing",
        created_at=_now(),
    )


async def _claim(persistence: MemoryPersistence, kind: CommandKind) -> Command:
    claimed = await persistence.claim_commands("worker-1", 8, lease_duration=30.0)
    return next(item.command for item in claimed if item.command.kind is kind)


# ---------------------------------------------------------------------------
# Acceptance
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_switch_acceptance_is_idempotent(tmp_path: Path) -> None:
    service, persistence, publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    accepted = await service.switch_harness(
        "owner", cid, harness_id=target_id, idempotency_key="k1"
    )
    assert accepted.kind is CommandKind.SWITCH_HARNESS
    assert accepted.status is CommandStatus.ACCEPTED
    published = len(publisher.events)

    again = await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    assert again.id == accepted.id
    assert len(publisher.events) == published
    switches = [c for c in persistence.commands.values() if c.kind is CommandKind.SWITCH_HARNESS]
    assert len(switches) == 1


@pytest.mark.asyncio
async def test_switch_key_reuse_with_other_target_conflicts(tmp_path: Path) -> None:
    service, _persistence, _publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)
    other = await service.create_harness(
        "owner",
        name="c",
        configuration=_config(HarnessKind.CODEX, tmp_path),
    )
    await service.probe_harness("owner", other.id)

    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    with pytest.raises(DomainError) as exc:
        await service.switch_harness("owner", cid, harness_id=other.id, idempotency_key="k1")
    assert exc.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


@pytest.mark.asyncio
async def test_switch_requires_idle_conversation_and_owned_target(tmp_path: Path) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    with pytest.raises(DomainError) as missing_key:
        await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key=" ")
    assert missing_key.value.code is ErrorCode.INVALID_STATE

    with pytest.raises(DomainError) as cross_owner:
        await service.switch_harness("other", cid, harness_id=target_id, idempotency_key="k1")
    assert cross_owner.value.code in {ErrorCode.NOT_FOUND, ErrorCode.INVALID_STATE}

    await service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1")
    with pytest.raises(DomainError) as busy:
        await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    assert busy.value.code is ErrorCode.CONVERSATION_BUSY
    assert all(c.kind is not CommandKind.SWITCH_HARNESS for c in persistence.commands.values())


@pytest.mark.asyncio
async def test_switch_target_requires_successful_probe(tmp_path: Path) -> None:
    service, _persistence, _publisher, _adapters = _service(tmp_path)
    cid, _target_id = await _conversation_on_grok(service, tmp_path)
    unprobed = await service.create_harness(
        "owner",
        name="unprobed",
        configuration=_config(HarnessKind.CODEX, tmp_path),
    )

    with pytest.raises(DomainError) as exc:
        await service.switch_harness("owner", cid, harness_id=unprobed.id, idempotency_key="k1")
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == (
        "this Codex harness has no successful probe yet; probe it before switching to it"
    )


# ---------------------------------------------------------------------------
# Worker transaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_worker_switch_commits_new_binding_and_promotes_candidate(tmp_path: Path) -> None:
    service, persistence, publisher, adapters = _service(tmp_path, target_adapter=FollowingAdapter)
    try:
        cid, target_id = await _conversation_on_grok(service, tmp_path)
        _seed_retained_turn(persistence, cid)

        state = await persistence.get_worker_snapshot(cid)
        assert state.binding is not None
        previous_binding = state.binding
        await service._runtime.start(
            conversation_id=cid,
            owner_id="owner",
            configuration=previous_binding.configuration,
        )
        previous_runtime = service._runtime.get_runtime(cid)
        assert previous_runtime is not None

        await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
        claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
        service.processor._worker_id = "worker-1"
        created = len(adapters)
        await service.processor._execute_command(claimed)

        switched = await persistence.get_worker_snapshot(cid)
        assert switched.binding is not None
        assert switched.binding.kind is HarnessKind.CODEX
        assert switched.binding.id != previous_binding.id
        assert switched.binding.harness_instance_id == target_id
        assert switched.conversation.current_binding_id == switched.binding.id
        # A new binding never carries the previous native session identity.
        assert switched.binding.native_session_id is not None
        assert switched.binding.native_session_id != previous_binding.native_session_id

        assert [e.type for e in publisher.events if e.type.startswith("harness_switch")] == [
            "harness_switched"
        ]
        assert persistence.commands[claimed.id].status is CommandStatus.SETTLED

        promoted = service._runtime.get_runtime(cid)
        assert promoted is not None
        assert promoted.session.binding_id == switched.binding.id
        assert promoted is not previous_runtime
        assert previous_runtime.closed is True

        # The candidate received exactly the rendered retained handoff.
        (candidate_adapter,) = adapters[created:]
        assert candidate_adapter.kind is HarnessKind.CODEX
        assert [r.prompt.splitlines()[2:-2] for r in candidate_adapter.submissions] == [
            ["[user]: build the thing"]
        ]

        assert isinstance(candidate_adapter, FollowingAdapter)
        await asyncio.wait_for(candidate_adapter.subscribed.wait(), timeout=1)
        assert candidate_adapter.sessions == [promoted.session, promoted.session]
    finally:
        await service.stop()


@pytest.mark.asyncio
async def test_rejected_candidate_keeps_the_current_binding(tmp_path: Path) -> None:
    service, persistence, publisher, adapters = _service(tmp_path, target_seed="failed")
    cid, target_id = await _conversation_on_grok(service, tmp_path)
    _seed_retained_turn(persistence, cid)
    before = await persistence.get_worker_snapshot(cid)
    assert before.binding is not None

    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"
    created = len(adapters)
    await service.processor._execute_command(claimed)

    after = await persistence.get_worker_snapshot(cid)
    assert after.binding is not None
    assert after.binding.id == before.binding.id
    assert after.binding.kind is HarnessKind.GROK
    assert [e.type for e in publisher.events if e.type.startswith("harness_switch")] == [
        "harness_switch_failed"
    ]
    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED

    (candidate_adapter,) = adapters[created:]
    assert candidate_adapter.closed is True
    assert service._runtime.get_runtime(cid) is None

    await service.stop()


_SILENCE = ProviderWarningPayload(message="no stdout activity", code="provider_silence")


def _prune_retained_history(
    persistence: MemoryPersistence, state: ConversationState
) -> ConversationState:
    persistence.messages[state.conversation.id].clear()
    return state


def _keep(persistence: MemoryPersistence, state: ConversationState) -> ConversationState:
    del persistence
    return state


def _archived(persistence: MemoryPersistence, state: ConversationState) -> ConversationState:
    del persistence
    conversation = state.conversation.model_copy(update={"archived_at": _now()})
    return state.model_copy(update={"conversation": conversation})


def _with_second_switch(
    persistence: MemoryPersistence, state: ConversationState
) -> ConversationState:
    del persistence
    [switch] = [c for c in state.commands.values() if c.kind is CommandKind.SWITCH_HARNESS]
    second = switch.model_copy(update={"id": uuid4(), "status": CommandStatus.ACCEPTED})
    return state.model_copy(update={"commands": {**state.commands, second.id: second}})


async def _switch_over_a_commit_while_seeding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[MemoryPersistence, ConversationState], ConversationState],
    warning: ProviderWarningPayload,
) -> tuple[
    TalkToHarnessesService, MemoryPersistence, UUID, ConversationState, list[str], FakeAdapter
]:
    """Run a switch whose candidate is seeded while ``change`` and ``warning`` commit.

    Returns the service, persistence, conversation, its snapshot before the
    switch, the published switch events and the candidate adapter.
    """
    service, persistence, publisher, adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)
    _seed_retained_turn(persistence, cid)
    before = await persistence.get_worker_snapshot(cid)
    original_seed = service._runtime.seed_candidate

    async def seed_then_change(candidate: object, handoff: str) -> None:
        await original_seed(candidate, handoff)  # type: ignore[arg-type]
        current = await persistence.get_worker_snapshot(cid)
        changed = append_events(change(persistence, current), _now(), [warning])
        await persistence.commit_turn_batch(
            cid, current.conversation.version, changed[0], changed[1]
        )

    monkeypatch.setattr(service._runtime, "seed_candidate", seed_then_change)
    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"
    created = len(adapters)

    await service.processor._execute_command(claimed)

    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    switch_events = [e.type for e in publisher.events if e.type.startswith("harness_switch")]
    (candidate_adapter,) = adapters[created:]
    return service, persistence, cid, before, switch_events, candidate_adapter


@pytest.mark.asyncio
async def test_switch_commits_over_a_warning_committed_while_seeding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The outgoing runtime can commit a silence warning while the candidate is
    # seeded; the handoff the candidate got is still the conversation's.
    (
        service,
        persistence,
        cid,
        _before,
        switch_events,
        candidate,
    ) = await _switch_over_a_commit_while_seeding(tmp_path, monkeypatch, _keep, _SILENCE)

    after = await persistence.get_worker_snapshot(cid)
    assert after.binding is not None and after.binding.kind is HarnessKind.CODEX
    assert switch_events == ["harness_switched"]
    assert candidate.closed is False
    assert any(e.type == "provider_warning" for e in persistence.events[cid])
    assert len((await persistence.read_retained_handoff(cid)).entries) == 1
    await service.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "warning", "retained_entries"),
    [
        # The retained history the candidate was seeded with is gone.
        (
            _prune_retained_history,
            ProviderWarningPayload(message="concurrent retention commit"),
            0,
        ),
        # Only what committing events moves is retried over; an archive or
        # another accepted switch is a change the switch did not decide on.
        (_archived, _SILENCE, 1),
        (_with_second_switch, _SILENCE, 1),
    ],
    ids=["retained-history-pruned", "archived", "second-switch"],
)
async def test_switch_fails_over_a_change_committed_while_seeding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[MemoryPersistence, ConversationState], ConversationState],
    warning: ProviderWarningPayload,
    retained_entries: int,
) -> None:
    (
        service,
        persistence,
        cid,
        before,
        switch_events,
        candidate,
    ) = await _switch_over_a_commit_while_seeding(tmp_path, monkeypatch, change, warning)

    after = await persistence.get_worker_snapshot(cid)
    assert before.binding is not None and after.binding is not None
    assert after.binding.id == before.binding.id
    assert switch_events == ["harness_switch_failed"]
    assert candidate.closed is True
    assert len((await persistence.read_retained_handoff(cid)).entries) == retained_entries
    await service.stop()


@pytest.mark.asyncio
async def test_switch_renews_lease_during_slow_candidate_seed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)
    _seed_retained_turn(persistence, cid)
    renewals = 0
    original_renew = persistence.renew_command_lease
    original_seed = service._runtime.seed_candidate

    async def count_renewal(
        command_id: UUID,
        worker_id: str,
        *,
        lease_duration: float,
        fence: int | None = None,
    ) -> None:
        nonlocal renewals
        renewals += 1
        await original_renew(
            command_id,
            worker_id,
            lease_duration=lease_duration,
            fence=fence,
        )

    async def slow_seed(candidate: object, handoff: str) -> None:
        await asyncio.sleep(0.22)
        await original_seed(candidate, handoff)  # type: ignore[arg-type]

    monkeypatch.setattr(persistence, "renew_command_lease", count_renewal)
    runtime = service._runtime
    monkeypatch.setattr(runtime, "seed_candidate", slow_seed)
    service.processor._lease_seconds = 0.03
    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"

    await service.processor._execute_command(claimed)

    assert renewals >= 2
    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    await service.stop()


@pytest.mark.asyncio
async def test_switch_sanitizes_unexpected_failure_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, persistence, publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    async def fail_candidate(**_kwargs: object) -> object:
        raise RuntimeError("/secret/provider/path: raw payload")

    runtime = service._runtime
    monkeypatch.setattr(runtime, "start_candidate", fail_candidate)
    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"

    await service.processor._execute_command(claimed)

    failure = next(event for event in publisher.events if event.type == "harness_switch_failed")
    assert failure.payload.message == "invalid state"  # type: ignore[union-attr]
    settled = persistence.commands[claimed.id]
    assert settled.status is CommandStatus.SETTLED
    assert settled.recovery_attempt_id is None
    assert "/secret" not in failure.model_dump_json()
    assert "raw payload" not in failure.model_dump_json()
    await service.stop()


@pytest.mark.asyncio
async def test_switch_failure_settles_over_a_commit_that_raced_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The outgoing runtime keeps committing until the pump is quiesced. A
    # failure left unsettled would keep the switch in flight and refuse every
    # turn until the worker restarts.
    service, persistence, publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    async def fail_candidate(**_kwargs: object) -> object:
        raise RuntimeError("candidate refused")

    original_fail = persistence.commit_harness_switch_failure
    conflicts = 0

    async def conflict_once(*args: object, **kwargs: object) -> Sequence[ConversationEvent]:
        nonlocal conflicts
        if conflicts == 0:
            conflicts += 1
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "version moved")
        return await original_fail(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(service._runtime, "start_candidate", fail_candidate)
    monkeypatch.setattr(persistence, "commit_harness_switch_failure", conflict_once)
    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"

    await service.processor._execute_command(claimed)

    assert conflicts == 1
    assert persistence.commands[claimed.id].status is CommandStatus.SETTLED
    assert [e.type for e in publisher.events if e.type.startswith("harness_switch")] == [
        "harness_switch_failed"
    ]
    submitted = await service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1")
    assert submitted.command.kind is CommandKind.SUBMIT_TURN
    await service.stop()


@pytest.mark.asyncio
async def test_switch_claimed_while_busy_is_released_to_accepted(tmp_path: Path) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k1")
    # A turn starts between acceptance and the worker claim. Accepting a turn
    # now refuses while a switch is in flight, so the turn is built beside the
    # switch, as one accepted before that guard would have been.
    state = await persistence.get_worker_snapshot(cid)
    without_switch = state.model_copy(
        update={
            "commands": {
                key: command
                for key, command in state.commands.items()
                if command.kind is not CommandKind.SWITCH_HARNESS
            }
        }
    )
    queued = submit_turn(without_switch, prompt="hi", idempotency_key="turn-1", now=_now())
    running = start_turn(queued.state, now=_now())
    running_state = running.state.model_copy(
        update={"commands": {**state.commands, **running.state.commands}}
    )
    await persistence.commit_turn_batch(
        cid,
        state.conversation.version,
        running_state,
        (*queued.events, *running.events),
        tuple(running.state.commands.values()),
    )

    # The worker that runs the turn owns the conversation: a command's claim
    # never takes over one with a delivery in flight.
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[cid] = ConversationLease(
        "worker-1", 1, datetime.now(UTC) + timedelta(hours=1)
    )
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"
    created = len(adapters)
    await service.processor._execute_command(claimed)

    released = persistence.commands[claimed.id]
    assert released.status is CommandStatus.ACCEPTED
    assert released.worker_id is None
    # A deferred switch must not create a candidate session.
    assert adapters[created:] == []
    unchanged = await persistence.get_worker_snapshot(cid)
    assert unchanged.binding is not None
    assert unchanged.binding.kind is HarnessKind.GROK


# ---------------------------------------------------------------------------
# Refreshing the sandbox policy revision
# ---------------------------------------------------------------------------


class _Policies:
    """In-memory policy store: every save appends a revision."""

    def __init__(self) -> None:
        self.revisions: dict[UUID, list[SandboxPolicyRevision]] = {}

    async def get(
        self, owner_id: str, policy_id: UUID, revision: int | None = None
    ) -> SandboxPolicyRevision:
        del owner_id
        revisions = self.revisions[policy_id]
        return revisions[-1] if revision is None else revisions[revision - 1]

    async def save(
        self, owner_id: str, policy_id: UUID, request: SaveSandboxPolicy
    ) -> SandboxPolicyRevision:
        del owner_id
        revisions = self.revisions.setdefault(policy_id, [])
        saved = SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=policy_id, revision=len(revisions) + 1),
            policy=request.policy,
        )
        revisions.append(saved)
        return saved

    async def resolve(self, policy_id: UUID, revision: int) -> SandboxPolicyRevision:
        return self.revisions[policy_id][revision - 1]


async def _conversation_under_policy(
    service: TalkToHarnessesService, policies: _Policies, workdir: Path
) -> tuple[UUID, UUID, SandboxPolicyRef]:
    """A conversation on a probed GROK harness under revision 1 of a policy."""
    first = await policies.save(
        "owner",
        uuid4(),
        SaveSandboxPolicy(policy=SandboxPolicy(project_root=str(workdir)), expected_revision=0),
    )
    harness = await service.create_harness(
        "owner",
        name="a",
        configuration=_config(HarnessKind.GROK, workdir).model_copy(
            update={"sandbox_policy": first.ref, "model": "grok-x"}
        ),
    )
    await service.probe_harness("owner", harness.id)
    snapshot = await service.create_conversation("owner", harness.id)
    return snapshot.detail.conversation.id, harness.id, first.ref


async def _save_next_revision(
    policies: _Policies, ref: SandboxPolicyRef, workdir: Path
) -> SandboxPolicyRef:
    saved = await policies.save(
        "owner",
        ref.id,
        SaveSandboxPolicy(
            policy=SandboxPolicy(project_root=str(workdir), read_only_roots=(str(workdir),)),
            expected_revision=ref.revision,
        ),
    )
    return saved.ref


@pytest.mark.asyncio
async def test_refresh_with_nothing_to_adopt_does_not_wait_for_an_idle_conversation(
    tmp_path: Path,
) -> None:
    # Callers refresh on every resume, so a busy conversation already on the
    # latest revision must not fail the resume.
    policies = _Policies()
    service, persistence, _publisher, _adapters = _service(tmp_path, sandbox_policies=policies)
    cid, _harness_id, _ref = await _conversation_under_policy(service, policies, tmp_path)
    await service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1")

    assert await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1") is None
    assert [c.kind for c in persistence.commands.values()] == [CommandKind.SUBMIT_TURN]


def test_only_a_refresh_persists_the_refresh_flag(tmp_path: Path) -> None:
    # Builds before the flag forbid unknown payload fields, so a plain switch
    # row must stay readable by them.
    configuration = _config(HarnessKind.GROK, tmp_path)
    plain = SwitchHarnessPayload(configuration=configuration)
    refresh = SwitchHarnessPayload(configuration=configuration, sandbox_policy_refresh=True)

    assert "sandbox_policy_refresh" not in plain.model_dump(mode="json")
    assert "sandbox_policy_refresh" not in plain.model_dump_json()
    assert refresh.model_dump(mode="json")["sandbox_policy_refresh"] is True
    for payload in (plain, refresh):
        assert SwitchHarnessPayload.model_validate_json(payload.model_dump_json()) == payload


@pytest.mark.asyncio
async def test_refresh_accepts_a_switch_to_the_latest_revision_idempotently(
    tmp_path: Path,
) -> None:
    policies = _Policies()
    service, persistence, _publisher, _adapters = _service(tmp_path, sandbox_policies=policies)
    cid, harness_id, first = await _conversation_under_policy(service, policies, tmp_path)
    second = await _save_next_revision(policies, first, tmp_path)

    accepted = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    again = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")

    assert accepted is not None
    assert accepted.kind is CommandKind.SWITCH_HARNESS
    assert again == accepted
    (command,) = persistence.commands.values()
    assert isinstance(command.payload, SwitchHarnessPayload)
    # Only the revision changes; the harness and the rest of the binding stay.
    assert command.payload.harness_instance_id == harness_id
    assert command.payload.configuration.sandbox_policy == second
    assert command.payload.configuration.model == "grok-x"
    state = await persistence.get_worker_snapshot(cid)
    assert state.binding is not None
    assert command.payload.configuration == state.binding.configuration.model_copy(
        update={"sandbox_policy": second}
    )
    # The key cannot be reused for a switch to another harness.
    with pytest.raises(DomainError) as conflict:
        await service.switch_harness("owner", cid, harness_id=uuid4(), idempotency_key="k1")
    assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT


@pytest.mark.asyncio
async def test_refresh_requires_an_idle_conversation(tmp_path: Path) -> None:
    policies = _Policies()
    service, persistence, _publisher, _adapters = _service(tmp_path, sandbox_policies=policies)
    cid, _harness_id, first = await _conversation_under_policy(service, policies, tmp_path)
    await _save_next_revision(policies, first, tmp_path)
    await service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1")

    with pytest.raises(DomainError) as busy:
        await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    assert busy.value.code is ErrorCode.CONVERSATION_BUSY
    with pytest.raises(DomainError) as keyless:
        await service.refresh_sandbox_policy("owner", cid, idempotency_key=" ")
    assert keyless.value.code is ErrorCode.INVALID_STATE
    assert all(c.kind is not CommandKind.SWITCH_HARNESS for c in persistence.commands.values())


@pytest.mark.asyncio
async def test_nothing_else_is_accepted_while_a_refresh_is_in_flight(tmp_path: Path) -> None:
    policies = _Policies()
    service, persistence, _publisher, _adapters = _service(tmp_path, sandbox_policies=policies)
    cid, harness_id, first = await _conversation_under_policy(service, policies, tmp_path)
    await _save_next_revision(policies, first, tmp_path)
    accepted = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    assert accepted is not None

    # A second switch would copy the outgoing binding and undo or repeat the
    # first, and a turn could run on the outgoing binding before the switch.
    attempts: list[Callable[[], Awaitable[object]]] = [
        lambda: service.refresh_sandbox_policy("owner", cid, idempotency_key="k2"),
        lambda: service.switch_harness("owner", cid, harness_id=harness_id, idempotency_key="k3"),
        lambda: service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1"),
        # Steering an idle conversation queues a new turn, so it waits too.
        lambda: service.steer("owner", cid, prompt="hi", idempotency_key="steer-1"),
    ]
    for attempt in attempts:
        with pytest.raises(DomainError) as busy:
            await attempt()
        assert busy.value.code is ErrorCode.CONVERSATION_BUSY
    again = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    assert again == accepted
    assert [c.kind for c in persistence.commands.values()] == [CommandKind.SWITCH_HARNESS]

    # Once the switch settles, the turn runs on the new binding.
    service.processor._worker_id = "worker-1"
    await service.processor._execute_command(await _claim(persistence, CommandKind.SWITCH_HARNESS))
    submitted = await service.submit_turn("owner", cid, prompt="hi", idempotency_key="turn-1")
    assert submitted.command.kind is CommandKind.SUBMIT_TURN

    await service.stop()


@pytest.mark.asyncio
async def test_refresh_replay_matches_the_request_not_the_binding(tmp_path: Path) -> None:
    policies = _Policies()
    service, persistence, _publisher, _adapters = _service(tmp_path, sandbox_policies=policies)
    cid, harness_id, first = await _conversation_under_policy(service, policies, tmp_path)
    second = await _save_next_revision(policies, first, tmp_path)
    other = await service.create_harness(
        "owner",
        name="b",
        configuration=_config(HarnessKind.GROK, tmp_path).model_copy(
            update={"sandbox_policy": second, "model": "grok-y"}
        ),
    )
    await service.probe_harness("owner", other.id)
    service.processor._worker_id = "worker-1"

    refreshed = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    assert refreshed is not None
    await service.processor._execute_command(await _claim(persistence, CommandKind.SWITCH_HARNESS))
    await service.switch_harness("owner", cid, harness_id=other.id, idempotency_key="k2")
    await service.processor._execute_command(await _claim(persistence, CommandKind.SWITCH_HARNESS))

    # A retried refresh is still the refresh, though the binding has moved on.
    retried = await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    assert retried is not None
    assert retried.id == refreshed.id
    # A harness switch's key is no refresh, though the binding is its target,
    with pytest.raises(DomainError) as as_refresh:
        await service.refresh_sandbox_policy("owner", cid, idempotency_key="k2")
    assert as_refresh.value.code is ErrorCode.IDEMPOTENCY_CONFLICT
    # and a refresh's key is no switch to the harness it kept.
    with pytest.raises(DomainError) as as_switch:
        await service.switch_harness("owner", cid, harness_id=harness_id, idempotency_key="k1")
    assert as_switch.value.code is ErrorCode.IDEMPOTENCY_CONFLICT

    await service.stop()


@pytest.mark.asyncio
async def test_worker_moves_the_binding_onto_the_latest_revision(tmp_path: Path) -> None:
    policies = _Policies()
    service, persistence, publisher, adapters = _service(tmp_path, sandbox_policies=policies)
    cid, harness_id, first = await _conversation_under_policy(service, policies, tmp_path)
    second = await _save_next_revision(policies, first, tmp_path)
    _seed_retained_turn(persistence, cid)
    before = await persistence.get_worker_snapshot(cid)
    assert before.binding is not None

    await service.refresh_sandbox_policy("owner", cid, idempotency_key="k1")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"
    created = len(adapters)
    await service.processor._execute_command(claimed)

    after = await persistence.get_worker_snapshot(cid)
    assert after.binding is not None
    assert after.binding.id != before.binding.id
    assert after.binding.kind is HarnessKind.GROK
    assert after.binding.harness_instance_id == harness_id
    assert after.binding.configuration == before.binding.configuration.model_copy(
        update={"sandbox_policy": second}
    )
    snapshot = await service.get_conversation("owner", cid)
    assert snapshot.detail.sandbox_policy == second
    assert [e.type for e in publisher.events if e.type.startswith("harness_switch")] == [
        "harness_switched"
    ]
    # The new session was seeded with the retained transcript.
    (candidate_adapter,) = adapters[created:]
    assert [r.prompt.splitlines()[2:-2] for r in candidate_adapter.submissions] == [
        ["[user]: build the thing"]
    ]
    # Once on the latest revision there is nothing more to refresh.
    assert await service.refresh_sandbox_policy("owner", cid, idempotency_key="k2") is None

    await service.stop()


@pytest.mark.asyncio
async def test_switch_stale_owner_after_quiesce_closes_candidate_and_lets_go(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """STALE_OWNER during switch commit closes candidate, avoids ensure_pump/_fail, and lets go."""
    service, persistence, publisher, _adapters = _service(tmp_path)
    cid, target_id = await _conversation_on_grok(service, tmp_path)

    closed_candidates: list[UUID] = []
    original_close_candidate = service._runtime.close_candidate

    async def spy_close_candidate(binding_id: UUID) -> None:
        closed_candidates.append(binding_id)
        await original_close_candidate(binding_id)

    ensure_pump_calls: list[UUID] = []
    original_ensure_pump = service.processor.ensure_pump

    def spy_ensure_pump(conversation_id: UUID) -> None:
        ensure_pump_calls.append(conversation_id)
        original_ensure_pump(conversation_id)

    let_go_calls: list[tuple[UUID, str]] = []
    original_let_go = service.processor.let_go

    async def spy_let_go(conversation_id: UUID, *, reason: str) -> None:
        let_go_calls.append((conversation_id, reason))
        await original_let_go(conversation_id, reason=reason)

    failure_commits: list[UUID] = []
    original_fail_commit = persistence.commit_harness_switch_failure

    async def spy_fail_commit(*args: object, **kwargs: object) -> Sequence[ConversationEvent]:
        failure_commits.append(cid)
        return await original_fail_commit(*args, **kwargs)  # type: ignore[arg-type]

    async def raise_stale_owner(*_args: object, **_kwargs: object) -> Sequence[ConversationEvent]:
        raise DomainError(ErrorCode.STALE_OWNER, "stale conversation owner")

    monkeypatch.setattr(service._runtime, "close_candidate", spy_close_candidate)
    monkeypatch.setattr(service.processor, "ensure_pump", spy_ensure_pump)
    monkeypatch.setattr(service.processor, "let_go", spy_let_go)
    monkeypatch.setattr(persistence, "commit_harness_switch_failure", spy_fail_commit)
    monkeypatch.setattr(persistence, "commit_harness_switch", raise_stale_owner)

    await service.switch_harness("owner", cid, harness_id=target_id, idempotency_key="k-stale")
    claimed = await _claim(persistence, CommandKind.SWITCH_HARNESS)
    service.processor._worker_id = "worker-1"
    service.processor.set_fence(cid, 1)

    await service.processor._handle_command(claimed)

    assert len(closed_candidates) == 1
    assert ensure_pump_calls == []
    assert failure_commits == []
    assert let_go_calls == [(cid, "stale_owner")]
    assert not any(event.type == "harness_switch_failed" for event in publisher.events)
    with pytest.raises(DomainError) as exc:
        service.processor.worker_fence(cid)
    assert exc.value.code is ErrorCode.STALE_OWNER
    await service.stop()
