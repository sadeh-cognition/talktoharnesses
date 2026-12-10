"""Facade mutations rerun from a fresh snapshot when a worker commit races them."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.service_doubles import grok_service

from talktoharnesses.application import conflict_retry
from talktoharnesses.application.conflict_retry import (
    CONFLICT_ATTEMPTS,
    conflict_backoff,
    retry_on_conflict,
)
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessConfiguration,
    HarnessKind,
)
from talktoharnesses.domain.enums import CommandKind, TurnStatus
from talktoharnesses.domain.events import ConversationEvent
from talktoharnesses.domain.transitions import start_turn, submit_turn


@pytest.fixture(autouse=True)
def _no_conflict_sleep(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    """Skip real backoff sleeps except in the test that verifies the backoff schedule."""
    if request.node.name == "test_retry_backs_off_like_the_command_processor":
        return

    def _no_backoff(_attempt: int) -> float:
        return 0.0

    monkeypatch.setattr(conflict_retry, "conflict_backoff", _no_backoff)


def _now() -> datetime:
    return datetime(2026, 8, 8, 15, 0, 0, tzinfo=UTC)


async def _conversation(
    service: TalkToHarnessesService, persistence: MemoryPersistence, *, running: bool
) -> UUID:
    config = HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/ws")
    harness = await service.create_harness("owner", name="h", configuration=config)
    await service.probe_harness("owner", harness.id)
    cid = (await service.create_conversation("owner", harness.id)).detail.conversation.id
    if running:
        state = await persistence.get_snapshot(cid, "owner")
        result = submit_turn(state, prompt="go", idempotency_key="s1", now=_now())
        result = start_turn(result.state, now=_now())
        await persistence.commit_facade_mutation(
            cid, "owner", state.conversation.version, result.state, result.events
        )
    return cid


def _race_worker_commits(
    monkeypatch: pytest.MonkeyPatch, persistence: MemoryPersistence, *, races: int = 1
) -> list[int]:
    """Land a worker commit between each of the next ``races`` facade reads and commits."""
    commit = persistence.commit_facade_mutation
    expected_versions: list[int] = []

    async def racing_commit(
        conversation_id: UUID, owner_id: str, expected_version: int, *args: Any, **kwargs: Any
    ) -> Sequence[ConversationEvent]:
        expected_versions.append(expected_version)
        if len(expected_versions) <= races:
            latest = await persistence.get_snapshot(conversation_id, owner_id)
            version = latest.conversation.version
            bumped = latest.model_copy(
                update={
                    "conversation": latest.conversation.model_copy(update={"version": version + 1})
                }
            )
            await commit(conversation_id, owner_id, version, bumped, ())
        return await commit(conversation_id, owner_id, expected_version, *args, **kwargs)

    monkeypatch.setattr(persistence, "commit_facade_mutation", racing_commit)
    return expected_versions


@pytest.mark.asyncio
async def test_interrupt_reruns_after_a_racing_worker_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, persistence, _publisher = grok_service(_now)
    cid = await _conversation(service, persistence, running=True)
    expected_versions = _race_worker_commits(monkeypatch, persistence)

    command = await service.interrupt("owner", cid)

    # The rerun read the version the worker commit produced.
    assert expected_versions == [expected_versions[0], expected_versions[0] + 1]
    assert command.kind is CommandKind.INTERRUPT
    stored = await persistence.get_snapshot(cid, "owner")
    interrupts = [c for c in stored.commands.values() if c.kind is CommandKind.INTERRUPT]
    assert [c.id for c in interrupts] == [command.id]


@pytest.mark.asyncio
async def test_steer_reruns_after_a_racing_worker_commit_and_publishes_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, persistence, publisher = grok_service(_now)
    cid = await _conversation(service, persistence, running=True)
    published_before = len(publisher.events)
    expected_versions = _race_worker_commits(monkeypatch, persistence, races=2)

    command = await service.steer("owner", cid, prompt="nudge", idempotency_key="steer-1")

    assert len(expected_versions) == 3
    assert command.kind is CommandKind.STEER
    stored = await persistence.get_snapshot(cid, "owner")
    steers = [c for c in stored.commands.values() if c.kind is CommandKind.STEER]
    assert [c.id for c in steers] == [command.id]
    # Only the committed attempt's events are published, exactly once.
    published = publisher.events[published_before:]
    assert published == persistence.events[cid][-len(published) :]
    assert len({event.sequence for event in published}) == len(published)

    # A replay with the same key returns the committed steer without a commit.
    replay = await service.steer("owner", cid, prompt="nudge", idempotency_key="steer-1")
    assert replay.id == command.id
    assert len(expected_versions) == 3


@pytest.mark.asyncio
async def test_switch_harness_and_metadata_mutations_rerun_after_a_racing_worker_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, persistence, _publisher = grok_service(_now)
    cid = await _conversation(service, persistence, running=False)
    target = await service.create_harness(
        "owner",
        name="target",
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp/other"),
    )
    await service.probe_harness("owner", target.id)
    expected_versions = _race_worker_commits(monkeypatch, persistence, races=2)

    command = await service.switch_harness(
        "owner", cid, harness_id=target.id, idempotency_key="switch-1"
    )
    assert command.kind is CommandKind.SWITCH_HARNESS
    pinned = await service.pin_conversation("owner", cid)

    assert pinned.detail.conversation.pinned_at is not None
    assert len(expected_versions) == 4


@pytest.mark.asyncio
async def test_prompt_mutations_rerun_after_a_racing_worker_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, p, _pub = grok_service(_now)
    cid = await _conversation(service, p, running=False)
    commit = p.commit_facade_mutation
    conflicts = 0

    async def racing_commit(*args: Any, **kwargs: Any) -> Any:
        nonlocal conflicts
        if conflicts % 2 == 0:
            conflicts += 1
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "optimistic conflict")
        conflicts += 1
        return await commit(*args, **kwargs)

    monkeypatch.setattr(p, "commit_facade_mutation", racing_commit)
    submitted = await service.submit_turn("owner", cid, prompt="hello", idempotency_key="k1")
    assert submitted.turn.status is TurnStatus.QUEUED
    await service.edit_queued_prompt("owner", cid, prompt="edited")
    assert await service.cancel_queued_prompt("owner", cid) is not None
    assert conflicts == 6

    async def always_conflicts(*args: Any, **kwargs: Any) -> Any:
        raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "optimistic conflict")

    monkeypatch.setattr(p, "commit_facade_mutation", always_conflicts)
    with pytest.raises(DomainError) as exc:
        await service.submit_turn("owner", cid, prompt="again", idempotency_key="k2")
    assert exc.value.code is ErrorCode.OPTIMISTIC_CONFLICT


@pytest.mark.asyncio
async def test_interrupt_gives_up_after_the_retry_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    service, persistence, _publisher = grok_service(_now)
    cid = await _conversation(service, persistence, running=True)
    expected_versions = _race_worker_commits(monkeypatch, persistence, races=CONFLICT_ATTEMPTS)

    with pytest.raises(DomainError) as exc:
        await service.interrupt("owner", cid)

    assert exc.value.code is ErrorCode.OPTIMISTIC_CONFLICT
    assert len(expected_versions) == CONFLICT_ATTEMPTS


@pytest.mark.asyncio
async def test_retry_backs_off_like_the_command_processor(monkeypatch: pytest.MonkeyPatch) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(conflict_retry.asyncio, "sleep", fake_sleep)
    calls = 0

    async def conflicting() -> str:
        nonlocal calls
        calls += 1
        if calls < CONFLICT_ATTEMPTS:
            raise DomainError(ErrorCode.OPTIMISTIC_CONFLICT, "conflict")
        return "ok"

    assert await retry_on_conflict(conflicting) == "ok"
    assert sleeps == [0.05, 0.1] == [conflict_backoff(1), conflict_backoff(2)]

    async def other_error() -> str:
        raise DomainError(ErrorCode.CONVERSATION_BUSY, "busy")

    sleeps.clear()
    with pytest.raises(DomainError) as exc:
        await retry_on_conflict(other_error)
    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    assert sleeps == []
