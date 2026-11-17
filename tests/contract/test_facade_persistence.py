"""Owner-scoped projection persistence contracts (Django)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessKind,
    append_events,
    archive_conversation,
    new_conversation_state,
    pin_conversation,
    soft_delete_conversation,
    start_turn,
    submit_turn,
)
from talktoharnesses.domain.events import (
    ActivityStartedPayload,
    AssistantMessageCompletedPayload,
    AssistantMessageStartedPayload,
    PlanCreatedPayload,
    ToolRequestedPayload,
)
from talktoharnesses.domain.models import ConversationHarnessBinding, HarnessInstance, PlanItem
from talktoharnesses.domain.transitions import ConversationState


def _now() -> datetime:
    return datetime(2026, 8, 8, 12, 0, 0, tzinfo=UTC)


def _binding(conversation_id: UUID, *, model: str = "grok") -> ConversationHarnessBinding:
    return ConversationHarnessBinding(
        conversation_id=conversation_id,
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp/ws",
            model=model,
            mode="default",
        ),
        created_at=_now(),
    )


def _idle(owner: str = "owner-a") -> ConversationState:
    cid = uuid4()
    binding = _binding(cid)
    state = new_conversation_state(
        owner_id=owner,
        now=_now(),
        binding=binding,
        conversation_id=cid,
        capabilities=HarnessCapabilities(kind=HarnessKind.GROK, version="1.0.0"),
    )
    return state.model_copy(
        update={
            "conversation": state.conversation.model_copy(
                update={"current_binding_id": binding.id, "title_manual": "Alpha chat"}
            )
        }
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_django_list_search_owner_isolation_and_cursors() -> None:
    from talktoharnesses.django.persistence import DjangoPersistence

    p = DjangoPersistence()
    a = _idle("owner-a")
    b = _idle("owner-b")
    await p.save_snapshot(a)
    await p.save_snapshot(b)

    # Mutate title into search doc via materialize after pin (refreshes search).
    pinned = pin_conversation(a, now=_now())
    await p.commit_facade_mutation(
        a.conversation.id,
        "owner-a",
        a.conversation.version,
        pinned.state,
        pinned.events,
    )

    page = await p.list_conversations("owner-a")
    assert {s.id for s in page.items} == {a.conversation.id}

    with pytest.raises(DomainError) as exc:
        await p.get_conversation_snapshot(b.conversation.id, "owner-a")
    assert exc.value.code is ErrorCode.NOT_FOUND

    harness = HarnessInstance(
        owner_id="owner-a",
        name="h1",
        kind=HarnessKind.GROK,
        configuration=HarnessConfiguration(
            kind=HarnessKind.GROK,
            working_directory="/tmp",
        ),
        created_at=_now(),
    )
    await p.create_harness(harness)
    listed = await p.list_harnesses("owner-b")
    assert listed.items == ()

    archived = archive_conversation(pinned.state, now=_now())
    await p.commit_facade_mutation(
        a.conversation.id,
        "owner-a",
        pinned.state.conversation.version,
        archived.state,
        archived.events,
    )
    still = await p.list_conversations("owner-a", include_archived=False)
    assert still.items == ()
    with_arch = await p.list_conversations("owner-a", include_archived=True)
    assert len(with_arch.items) == 1
    by_id = await p.list_conversations("owner-a", ids=[a.conversation.id, b.conversation.id])
    assert [s.id for s in by_id.items] == [a.conversation.id]
    assert (await p.list_conversations("owner-a", ids=[uuid4()])).items == ()
    assert (
        await p.list_conversations("owner-a", ids=[a.conversation.id], include_archived=False)
    ).items == ()

    deleted = soft_delete_conversation(archived.state, now=_now())
    await p.commit_facade_mutation(
        a.conversation.id,
        "owner-a",
        archived.state.conversation.version,
        deleted.state,
        deleted.events,
    )
    with pytest.raises(DomainError):
        await p.get_conversation_snapshot(a.conversation.id, "owner-a")
    stream_snapshot = await p.get_conversation_snapshot(
        a.conversation.id,
        "owner-a",
        include_deleted=True,
    )
    assert stream_snapshot.detail.conversation.deleted_at is not None


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_django_facade_mutation_creates_command_and_events() -> None:
    from talktoharnesses.django.persistence import DjangoPersistence

    p = DjangoPersistence()
    state = _idle("owner")
    await p.save_snapshot(state)
    result = submit_turn(state, prompt="hello", idempotency_key="k1", now=_now())
    events = await p.commit_facade_mutation(
        state.conversation.id,
        "owner",
        state.conversation.version,
        result.state,
        result.events,
        commands=(result.command,) if result.command else (),
    )
    assert events
    loaded = await p.get_snapshot(state.conversation.id, "owner")
    assert loaded.conversation.version == result.state.conversation.version
    snap = await p.get_conversation_snapshot(state.conversation.id, "owner")
    assert snap.sequence == max(0, result.state.conversation.next_event_sequence - 1)


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_django_snapshot_includes_selected_turn_children_in_canonical_order() -> None:
    from talktoharnesses.django.persistence import DjangoPersistence

    p = DjangoPersistence()
    state = _idle("owner")
    await p.save_snapshot(state)
    queued = submit_turn(state, prompt="hello", idempotency_key="k1", now=_now())
    assert queued.command is not None
    await p.commit_facade_mutation(
        state.conversation.id,
        "owner",
        state.conversation.version,
        queued.state,
        queued.events,
        commands=(queued.command,),
    )
    started = start_turn(queued.state, now=_now())
    await p.commit_facade_mutation(
        state.conversation.id,
        "owner",
        queued.state.conversation.version,
        started.state,
        started.events,
        commands=tuple(started.state.commands.values()),
    )
    assert started.state.active_turn is not None
    turn_id = started.state.active_turn.id
    message_id = uuid4()
    first_tool_id = UUID(int=2)
    second_tool_id = UUID(int=1)
    first_plan_id = UUID(int=4)
    second_plan_id = UUID(int=3)
    projected, events = append_events(
        started.state,
        _now() + timedelta(seconds=1),
        [
            AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
            AssistantMessageCompletedPayload(
                turn_id=turn_id,
                message_id=message_id,
                text="response",
            ),
            ToolRequestedPayload(
                turn_id=turn_id,
                tool_id=first_tool_id,
                tool_name="first",
            ),
            ToolRequestedPayload(
                turn_id=turn_id,
                tool_id=second_tool_id,
                tool_name="second",
            ),
            PlanCreatedPayload(
                turn_id=turn_id,
                plan_id=first_plan_id,
                items=(PlanItem(id="1", title="first"),),
            ),
            PlanCreatedPayload(
                turn_id=turn_id,
                plan_id=second_plan_id,
                items=(PlanItem(id="2", title="second"),),
            ),
            ActivityStartedPayload(
                activity_id=uuid4(),
                parent_turn_id=turn_id,
                title="child",
            ),
        ],
    )
    await p.commit_facade_mutation(
        state.conversation.id,
        "owner",
        started.state.conversation.version,
        projected,
        events,
    )

    snapshot = await p.get_conversation_snapshot(state.conversation.id, "owner")
    assert len(snapshot.detail.turns) == 1
    assert snapshot.detail.turns[0].user_message_id is not None
    assert [message.text for message in snapshot.detail.messages] == ["hello", "response"]
    assert [tool.id for tool in snapshot.detail.tools] == [first_tool_id, second_tool_id]
    assert [plan.id for plan in snapshot.detail.plans] == [first_plan_id, second_plan_id]
    assert len(snapshot.detail.activity) == 1

    tool_page = await p.page_tools(state.conversation.id, "owner")
    plan_page = await p.page_plans(state.conversation.id, "owner")
    assert [tool.id for tool in tool_page.items] == [second_tool_id, first_tool_id]
    assert [plan.id for plan in plan_page.items] == [second_plan_id, first_plan_id]


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_django_snapshot_keeps_newest_20_user_anchored_turns_in_order() -> None:
    from talktoharnesses.django.models import MessageRecord, TurnRecord
    from talktoharnesses.django.persistence import DjangoPersistence
    from talktoharnesses.domain.enums import MessageRole, TurnStatus

    p = DjangoPersistence()
    state = _idle("owner")
    await p.save_snapshot(state)
    cid = state.conversation.id
    for i in range(25):
        turn_id = uuid4()
        message_id = uuid4()
        created_at = _now() + timedelta(seconds=i)
        await TurnRecord.objects.acreate(
            turn_id=turn_id,
            conversation_id=cid,
            status=TurnStatus.COMPLETED.value,
            user_message_id=message_id,
            created_at=created_at,
            order_index=2 * i + 1,
        )
        await MessageRecord.objects.acreate(
            message_id=message_id,
            conversation_id=cid,
            turn_id=turn_id,
            role=MessageRole.USER.value,
            text=f"msg {i}",
            completed=True,
            created_at=created_at,
            order_index=2 * i + 1,
        )
        # A tool-only turn after each user turn must not push user turns out.
        await TurnRecord.objects.acreate(
            turn_id=uuid4(),
            conversation_id=cid,
            status=TurnStatus.COMPLETED.value,
            user_message_id=None,
            created_at=created_at + timedelta(milliseconds=1),
            order_index=2 * i + 2,
        )

    snapshot = await p.get_conversation_snapshot(cid, "owner")

    assert len(snapshot.detail.turns) == 20
    assert all(turn.user_message_id is not None for turn in snapshot.detail.turns)
    texts = {message.id: message.text for message in snapshot.detail.messages}
    assert [texts[turn.user_message_id] for turn in snapshot.detail.turns] == [  # type: ignore[index]
        f"msg {i}" for i in range(5, 25)
    ]
