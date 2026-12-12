"""Conversation ownership fencing via MemoryPersistence (Phase 9)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.runtime.memory_persistence import MemoryPersistence

from talktoharnesses.domain.enums import (
    CommandKind,
    CommandStatus,
    ConversationStatus,
    ErrorCode,
    HarnessKind,
)
from talktoharnesses.domain.errors import DomainError
from talktoharnesses.domain.models import (
    Command,
    ConversationHarnessBinding,
    HarnessConfiguration,
    SubmitTurnPayload,
)
from talktoharnesses.domain.transitions import ConversationState, new_conversation_state


def _now() -> datetime:
    return datetime(2026, 8, 9, 12, 0, tzinfo=UTC)


def _seed_active(persistence: MemoryPersistence) -> tuple[ConversationState, Command]:
    now = _now()
    state = new_conversation_state(owner_id="owner", now=now)
    binding = ConversationHarnessBinding(
        conversation_id=state.conversation.id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(kind=HarnessKind.GROK, working_directory="/tmp"),
        native_session_id="native-1",
        created_at=now,
    )
    command = Command(
        conversation_id=state.conversation.id,
        kind=CommandKind.SUBMIT_TURN,
        status=CommandStatus.ACCEPTED,
        idempotency_key="fence-1",
        payload=SubmitTurnPayload(prompt="hi"),
        created_at=now,
    )
    conversation = state.conversation.model_copy(
        update={
            "status": ConversationStatus.RUNNING,
            "current_binding_id": binding.id,
            "version": 1,
        }
    )
    state = state.model_copy(
        update={
            "binding": binding,
            "conversation": conversation,
            "commands": {command.id: command},
        }
    )
    persistence.seed(state)
    persistence.commands[command.id] = command
    persistence.accepted_queue.append(command.id)
    return state, command


@pytest.mark.asyncio
async def test_stale_fence_rejected_after_takeover() -> None:
    persistence = MemoryPersistence()
    persistence._sqlite_mode = False
    state, _command = _seed_active(persistence)
    cid = state.conversation.id

    claimed_a = await persistence.claim_commands("worker-a", 1, lease_duration=30.0)
    assert len(claimed_a) == 1
    fence_a = claimed_a[0].fence
    assert persistence.ownership[cid].worker_id == "worker-a"

    # Steal ownership with a higher fence.
    from talktoharnesses.application.persistence import ConversationLease

    persistence.ownership[cid] = ConversationLease(
        "worker-a",
        fence_a,
        datetime.now(UTC) - timedelta(seconds=1),
    )
    ownerships = await persistence.claim_expired_conversations(
        "worker-b",
        1,
        lease_duration=30.0,
    )
    assert len(ownerships) == 1
    assert ownerships[0].fence == fence_a + 1
    assert persistence.ownership[cid].worker_id == "worker-b"

    stale = claimed_a[0].command.model_copy(
        update={
            "status": CommandStatus.DELIVERY_STARTED,
            "delivery_started_at": _now(),
        }
    )
    with pytest.raises(DomainError) as exc:
        await persistence.update_command(stale, worker_id="worker-a", fence=fence_a)
    assert exc.value.code is ErrorCode.STALE_OWNER

    with pytest.raises(DomainError) as exc2:
        await persistence.commit_turn_batch(
            cid,
            state.conversation.version,
            state,
            (),
            (),
            worker_id="worker-a",
            fence=fence_a,
        )
    assert exc2.value.code is ErrorCode.STALE_OWNER


@pytest.mark.asyncio
async def test_second_worker_cannot_claim_live_owned_conversation() -> None:
    persistence = MemoryPersistence()
    persistence._sqlite_mode = False
    _state, command = _seed_active(persistence)

    claimed_a = await persistence.claim_commands("worker-a", 1, lease_duration=60.0)
    assert len(claimed_a) == 1

    # Return command to accepted while A still owns the conversation lease.
    released = claimed_a[0].command.model_copy(
        update={
            "status": CommandStatus.ACCEPTED,
            "worker_id": None,
            "lease_expires_at": None,
        }
    )
    await persistence.update_command(
        released,
        worker_id="worker-a",
        fence=claimed_a[0].fence,
    )
    persistence.accepted_queue.append(command.id)

    claimed_b = await persistence.claim_commands("worker-b", 1, lease_duration=60.0)
    assert claimed_b == ()


@pytest.mark.asyncio
async def test_memory_persistence_not_found_parity() -> None:
    from uuid import uuid4

    from talktoharnesses.application.persistence import (
        AutomaticPolicyEvaluation,
        CancelInteractionResolution,
        InteractionResolutionCommand,
        ManualInteractionResolution,
    )
    from talktoharnesses.domain.models import InteractionAnswer

    persistence = MemoryPersistence()
    state, _command = _seed_active(persistence)
    missing_id = uuid4()
    iid = uuid4()
    answer = InteractionAnswer(interaction_id=iid, submitted_at=_now())

    with pytest.raises(DomainError) as exc:
        await persistence.commit_runtime_lifecycle(missing_id, 0, state, None, None, ())
    assert exc.value.code is ErrorCode.NOT_FOUND

    commands: tuple[InteractionResolutionCommand, ...] = (
        AutomaticPolicyEvaluation(interaction_id=iid, evaluated_at=_now()),
        CancelInteractionResolution(
            expected_version=state.conversation.version,
            state=state,
            events=(),
            answer=answer,
            resolution_event_sequence=0,
        ),
        ManualInteractionResolution(
            expected_version=state.conversation.version,
            state=state,
            events=(),
            answer=answer,
            resolution_event_sequence=0,
        ),
    )
    for cmd in commands:
        with pytest.raises(DomainError) as missing_exc:
            await persistence.resolve_interaction_command(missing_id, "owner-1", cmd)
        assert missing_exc.value.code is ErrorCode.NOT_FOUND
        with pytest.raises(DomainError) as wrong_owner_exc:
            await persistence.resolve_interaction_command(state.conversation.id, "wrong-owner", cmd)
        assert wrong_owner_exc.value.code is ErrorCode.NOT_FOUND
