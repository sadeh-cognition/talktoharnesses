"""Forking a conversation: a new one that begins with a copy of its history."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from tests.runtime.fakes import SeedReply
from tests.runtime.memory_persistence import MemoryPersistence
from tests.unit.application.test_transcript_import import _config, _ImportAdapter, _service

from talktoharnesses.application.handoff import (
    HandoffDocument,
    HandoffMessage,
    HandoffTool,
    render_handoff,
)
from talktoharnesses.application.service import TalkToHarnessesService
from talktoharnesses.application.transcripts import copied_handoff
from talktoharnesses.domain import (
    DomainError,
    ErrorCode,
    HarnessKind,
    MessageRole,
    ToolOutcome,
    TurnStatus,
)
from talktoharnesses.domain.events import HarnessEvent
from talktoharnesses.domain.models import CanonicalToolResult, Message, Turn
from talktoharnesses.domain.turn_summaries import TurnSummaryQuery
from talktoharnesses.providers import HarnessSession


def _now() -> datetime:
    return datetime(2026, 8, 9, 12, 0, 0, tzinfo=UTC)


def _turn(
    persistence: MemoryPersistence,
    conversation_id: UUID,
    prompt: str,
    answer: str | None,
    *,
    status: TurnStatus = TurnStatus.COMPLETED,
    tool: bool = False,
) -> UUID:
    """A turn of the conversation as the persistence retains one: its prompt,
    then a tool result and the answer where asked for."""
    turn_id, prompt_id = uuid4(), uuid4()
    persistence.turns[conversation_id][turn_id] = Turn(
        id=turn_id,
        conversation_id=conversation_id,
        status=status,
        user_message_id=prompt_id,
        created_at=_now(),
        completed_at=_now() if status is TurnStatus.COMPLETED else None,
    )
    persistence.turn_order[conversation_id].append(turn_id)
    order = persistence.item_order_index.setdefault(conversation_id, {})
    messages = persistence.messages.setdefault(conversation_id, {})
    messages[prompt_id] = Message(
        id=prompt_id, turn_id=turn_id, role=MessageRole.USER, text=prompt, created_at=_now()
    )
    order[prompt_id] = len(order) + 1
    if tool:
        tool_id = uuid4()
        persistence.tools.setdefault(conversation_id, {})[tool_id] = CanonicalToolResult(
            id=tool_id,
            turn_id=turn_id,
            tool_name="shell",
            arguments={"cmd": "make"},
            outcome=ToolOutcome.SUCCESS,
            output_tail="ok",
        )
        order[tool_id] = len(order) + 1
    if answer is not None:
        answer_id = uuid4()
        messages[answer_id] = Message(
            id=answer_id,
            turn_id=turn_id,
            role=MessageRole.ASSISTANT,
            text=answer,
            created_at=_now(),
        )
        order[answer_id] = len(order) + 1
    return turn_id


async def _source(
    service: TalkToHarnessesService, persistence: MemoryPersistence, tmp_path: Path
) -> tuple[UUID, UUID]:
    """A harness and a conversation on it with one ended turn and one running."""
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    snapshot = await service.create_conversation("owner", harness.id)
    conversation_id = snapshot.detail.conversation.id
    _turn(persistence, conversation_id, "build the thing", "done", tool=True)
    _turn(persistence, conversation_id, "now ship it", "shipping", status=TurnStatus.RUNNING)
    return harness.id, conversation_id


@pytest.mark.asyncio
async def test_fork_copies_the_ended_turns_into_a_conversation_of_its_own(
    tmp_path: Path,
) -> None:
    service, persistence, publisher, adapters = _service(tmp_path)
    harness_id, source_id = await _source(service, persistence, tmp_path)
    before = await persistence.read_retained_handoff(source_id, owner_id="owner")
    created = len(adapters)

    snapshot = await service.fork_conversation(
        "owner", source_id, harness_id, approval_subject="person:1"
    )

    fork_id = snapshot.detail.conversation.id
    assert fork_id != source_id
    copied = await persistence.read_retained_handoff(fork_id, owner_id="owner")
    # The turn that had ended, whole and in order; nothing of the running one.
    assert render_handoff(copied).splitlines()[2:-2] == [
        "[user]: build the thing",
        '[tool:shell] outcome=success arguments={"cmd": "make"} output=ok',
        "[assistant]: done",
    ]
    # The copy is the fork's own: no id of the source's is reused.
    assert not {entry.id for entry in copied.entries} & {entry.id for entry in before.entries}
    assert not {entry.turn_id for entry in copied.entries} & set(persistence.turns[source_id])
    # The source is as it was.
    assert await persistence.read_retained_handoff(source_id, owner_id="owner") == before
    assert len(persistence.turns[source_id]) == 2

    # A session of its own, told the copied history and nothing else.
    (adapter,) = adapters[created:]
    assert "[user]: build the thing" in adapter.submissions[0].prompt
    assert "now ship it" not in adapter.submissions[0].prompt
    fork_binding = persistence.states[fork_id].binding
    source_binding = persistence.states[source_id].binding
    assert fork_binding is not None and source_binding is not None
    assert fork_binding.id != source_binding.id
    assert fork_binding.native_session_id
    assert fork_binding.native_session_id != source_binding.native_session_id
    assert service._runtime.get_runtime(fork_id) is not None

    conversation = snapshot.detail.conversation
    assert conversation.title_manual is None
    assert conversation.approval_subject == "person:1"
    # Its first event is a bounded import count notification.
    (imported,) = [event for event in publisher.events if event.type == "transcript_imported"]
    assert imported.conversation_id == fork_id
    assert imported.payload.turn_count == 1  # type: ignore[union-attr]
    assert (imported.payload.message_count, imported.payload.tool_count) == (2, 1)  # type: ignore[union-attr]
    # Snapshot rows already arrive in conversation-wide canonical order.
    assert [
        (message.order_index, message.role, message.text) for message in snapshot.detail.messages
    ] == [
        (1, MessageRole.USER, "build the thing"),
        (3, MessageRole.ASSISTANT, "done"),
    ]
    assert [(tool.order_index, tool.tool_name) for tool in snapshot.detail.tools] == [(2, "shell")]
    # The copied turn is the fork's history, and no run of its own.
    assert [turn.copied for turn in snapshot.detail.turns] == [True]
    assert set(persistence.turn_order[fork_id]) <= persistence.copied_turns
    summaries = await service.query_turn_summaries(
        "owner", TurnSummaryQuery(conversation_ids=(fork_id,))
    )
    assert summaries.items == ()
    (usage,) = await service.conversation_usage("owner", [fork_id])
    assert usage.turns == 0
    await service.stop()


@pytest.mark.asyncio
async def test_fork_through_a_turn_copies_nothing_after_it(tmp_path: Path) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    source_id = (await service.create_conversation("owner", harness.id)).detail.conversation.id
    first = _turn(persistence, source_id, "build the thing", "done")
    second = _turn(persistence, source_id, "now ship it", "shipped")
    running = _turn(persistence, source_id, "and again", None, status=TurnStatus.RUNNING)
    created = len(adapters)

    early = await service.fork_conversation(
        "owner", source_id, harness.id, through_turn_id=first, idempotency_key="k"
    )
    retry = await service.fork_conversation(
        "owner", source_id, harness.id, through_turn_id=first, idempotency_key="k"
    )
    late = await service.fork_conversation(
        "owner", source_id, harness.id, through_turn_id=second, idempotency_key="k-late"
    )

    assert [message.text for message in early.detail.messages] == ["build the thing", "done"]
    assert "now ship it" not in adapters[created].submissions[0].prompt
    # A key names one fork of the source: matching through_turn_id replays,
    # while any differing through_turn_id (another turn or None) conflicts.
    assert retry.detail.conversation.id == early.detail.conversation.id
    assert late.detail.conversation.id != early.detail.conversation.id
    assert [message.text for message in late.detail.messages] == [
        "build the thing",
        "done",
        "now ship it",
        "shipped",
    ]
    for conflicting_turn in (second, None):
        with pytest.raises(DomainError) as conflict:
            await service.fork_conversation(
                "owner",
                source_id,
                harness.id,
                through_turn_id=conflicting_turn,
                idempotency_key="k",
            )
        assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT

    whole = await service.fork_conversation(
        "owner", source_id, harness.id, idempotency_key="k-whole"
    )
    whole_retry = await service.fork_conversation(
        "owner", source_id, harness.id, idempotency_key="k-whole"
    )
    assert whole_retry.detail.conversation.id == whole.detail.conversation.id
    with pytest.raises(DomainError) as whole_conflict:
        await service.fork_conversation(
            "owner", source_id, harness.id, through_turn_id=first, idempotency_key="k-whole"
        )
    assert whole_conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT

    # read_retained_handoff with ended_only=False honors through_turn_id without
    # enforcing fork's terminal-turn restriction.
    through_running = await persistence.read_retained_handoff(
        source_id, owner_id="owner", ended_only=False, through_turn_id=running
    )
    assert {entry.turn_id for entry in through_running.entries} == {first, second, running}

    for turn_id, code in ((running, ErrorCode.INVALID_STATE), (uuid4(), ErrorCode.NOT_FOUND)):
        with pytest.raises(DomainError) as refused:
            await service.fork_conversation("owner", source_id, harness.id, through_turn_id=turn_id)
        assert refused.value.code is code
    await service.stop()


@pytest.mark.asyncio
async def test_fork_of_a_conversation_without_ended_turns_starts_empty(tmp_path: Path) -> None:
    service, persistence, publisher, adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    source = await service.create_conversation("owner", harness.id)
    source_id = source.detail.conversation.id
    _turn(persistence, source_id, "still going", None, status=TurnStatus.RUNNING)
    created = len(adapters)

    snapshot = await service.fork_conversation("owner", source_id, harness.id)

    fork_id = snapshot.detail.conversation.id
    assert (await persistence.read_retained_handoff(fork_id, owner_id="owner")).entries == ()
    assert persistence.turn_order.get(fork_id, []) == []
    # There is nothing to tell the new session.
    (adapter,) = adapters[created:]
    assert adapter.submissions == []
    (imported,) = [event for event in publisher.events if event.type == "transcript_imported"]
    assert (
        imported.payload.turn_count,  # type: ignore[union-attr]
        imported.payload.message_count,  # type: ignore[union-attr]
        imported.payload.tool_count,  # type: ignore[union-attr]
    ) == (0, 0, 0)
    await service.stop()


@pytest.mark.asyncio
async def test_keyed_fork_retry_returns_the_first_fork_even_once_the_source_is_gone(
    tmp_path: Path,
) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path)
    harness_id, source_id = await _source(service, persistence, tmp_path)
    created = len(adapters)

    first = await service.fork_conversation(
        "owner", source_id, harness_id, approval_subject="person:1", idempotency_key="k"
    )
    retry = await service.fork_conversation(
        "owner", source_id, harness_id, approval_subject="person:1", idempotency_key="k"
    )
    other = await service.fork_conversation("owner", source_id, harness_id, idempotency_key="k2")

    assert retry.detail.conversation.id == first.detail.conversation.id
    assert other.detail.conversation.id != first.detail.conversation.id
    # Only the two forks started and seeded a session.
    assert len(adapters[created:]) == 2

    # Reusing the key with another approval subject (or omitting it) is a conflict.
    for wrong_subject in ("person:2", None):
        with pytest.raises(DomainError) as conflict:
            await service.fork_conversation(
                "owner",
                source_id,
                harness_id,
                approval_subject=wrong_subject,
                idempotency_key="k",
            )
        assert conflict.value.code is ErrorCode.IDEMPOTENCY_CONFLICT

    # Fork and import namespaces are disjoint even for crafted keys containing NUL.
    from tests.unit.application.test_transcript_import import _sample_document

    imported = await service.import_transcript(
        "owner",
        harness_id,
        _sample_document(),
        idempotency_key=f"{source_id}\0k",
    )
    assert imported.detail.conversation.id != first.detail.conversation.id

    # The same key forks another conversation anew.
    elsewhere = await service.create_conversation("owner", harness_id)
    elsewhere_id = elsewhere.detail.conversation.id
    third = await service.fork_conversation("owner", elsewhere_id, harness_id, idempotency_key="k")
    assert third.detail.conversation.id != first.detail.conversation.id

    with pytest.raises(DomainError) as blank:
        await service.fork_conversation("owner", source_id, harness_id, idempotency_key="  ")
    assert blank.value.code is ErrorCode.INVALID_STATE

    persistence.states.pop(source_id)
    again = await service.fork_conversation(
        "owner", source_id, harness_id, approval_subject="person:1", idempotency_key="k"
    )
    assert again.detail.conversation.id == first.detail.conversation.id
    with pytest.raises(DomainError) as missing:
        await service.fork_conversation("owner", source_id, harness_id, idempotency_key="new")
    assert missing.value.code is ErrorCode.NOT_FOUND
    assert service._seeder._locks == {}
    await service.stop()


@pytest.mark.asyncio
async def test_fork_of_anothers_conversation_is_not_found(tmp_path: Path) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    _harness_id, source_id = await _source(service, persistence, tmp_path)
    theirs = await service.create_harness(
        "other", name="b", configuration=_config(HarnessKind.GROK, tmp_path)
    )

    with pytest.raises(DomainError) as exc:
        await service.fork_conversation("other", source_id, theirs.id)

    assert exc.value.code is ErrorCode.NOT_FOUND
    assert set(persistence.states) == {source_id}
    await service.stop()


def test_a_copied_handoff_keeps_content_and_order_under_new_ids() -> None:
    first, second = uuid4(), uuid4()

    def message(turn: UUID, role: MessageRole, text: str, turn_order: int, order: int):
        return HandoffMessage(
            id=uuid4(),
            turn_id=turn,
            role=role,
            text=text,
            turn_order_index=turn_order,
            order_index=order,
        )

    source = HandoffDocument(
        entries=(
            # Given out of order, with the gaps a conversation's own order has.
            message(second, MessageRole.ASSISTANT, "second answer", 9, 44),
            message(first, MessageRole.USER, "first prompt", 4, 10),
            message(first, MessageRole.SYSTEM, "a note no transcript carries", 4, 11),
            HandoffTool(
                id=uuid4(),
                turn_id=first,
                tool_name="shell",
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=4,
                order_index=12,
            ),
            message(first, MessageRole.ASSISTANT, "first answer", 4, 17),
            message(second, MessageRole.USER, "second prompt", 9, 40),
        )
    )

    copy = copied_handoff(source)

    assert [
        (entry.turn_order_index, entry.order_index, getattr(entry, "text", entry.entry_kind))
        for entry in copy.entries
    ] == [
        (1, 1, "first prompt"),
        (1, 2, "tool"),
        (1, 3, "first answer"),
        (2, 4, "second prompt"),
        (2, 5, "second answer"),
    ]
    assert len({entry.turn_id for entry in copy.entries}) == 2
    assert not {entry.turn_id for entry in copy.entries} & {first, second}
    assert not {entry.id for entry in copy.entries} & {entry.id for entry in source.entries}
    assert copied_handoff(HandoffDocument()).entries == ()


@pytest.mark.asyncio
async def test_fork_records_last_copied_source_turn_id_skipping_empty_and_system_only_turns(
    tmp_path: Path,
) -> None:
    service, persistence, _publisher, _adapters = _service(tmp_path)
    harness = await service.create_harness(
        "owner", name="a", configuration=_config(HarnessKind.GROK, tmp_path)
    )
    source_id = (await service.create_conversation("owner", harness.id)).detail.conversation.id
    first = _turn(persistence, source_id, "build the thing", "done")
    # Ended turn with only a system message (dropped by copied_handoff).
    system_only = uuid4()
    sys_msg = uuid4()
    persistence.turns[source_id][system_only] = Turn(
        id=system_only,
        conversation_id=source_id,
        status=TurnStatus.COMPLETED,
        user_message_id=None,
        created_at=_now(),
        completed_at=_now(),
    )
    persistence.turn_order[source_id].append(system_only)
    order = persistence.item_order_index.setdefault(source_id, {})
    persistence.messages.setdefault(source_id, {})[sys_msg] = Message(
        id=sys_msg,
        turn_id=system_only,
        role=MessageRole.SYSTEM,
        text="internal note",
        created_at=_now(),
    )
    order[sys_msg] = len(order) + 1
    # Ended turn with no retained messages or tools at all.
    empty_turn = uuid4()
    persistence.turns[source_id][empty_turn] = Turn(
        id=empty_turn,
        conversation_id=source_id,
        status=TurnStatus.COMPLETED,
        user_message_id=None,
        created_at=_now(),
        completed_at=_now(),
    )
    persistence.turn_order[source_id].append(empty_turn)

    whole = await service.fork_conversation(
        "owner", source_id, harness.id, idempotency_key="skip-empty"
    )
    assert whole.detail.fork_through_turn_id is None
    assert whole.detail.fork_last_copied_turn_id == first

    # Replaying uses only get_conversation_snapshot (single read, never get_snapshot).
    replay = await service.fork_conversation(
        "owner", source_id, harness.id, idempotency_key="skip-empty"
    )
    assert replay.detail.conversation.id == whole.detail.conversation.id
    assert replay.detail.fork_last_copied_turn_id == first
    assert replay.detail.fork_through_turn_id is None

    # A fork whose source has no surviving non-system entries records None.
    empty_source_id = (
        await service.create_conversation("owner", harness.id)
    ).detail.conversation.id
    empty_fork = await service.fork_conversation("owner", empty_source_id, harness.id)
    assert empty_fork.detail.fork_last_copied_turn_id is None
    assert empty_fork.detail.fork_through_turn_id is None
    await service.stop()


class _FollowingAdapter(_ImportAdapter):
    def __init__(self, kind: HarnessKind, *, seed_reply: SeedReply = "completed") -> None:
        super().__init__(kind, seed_reply=seed_reply)
        self.subscribed = asyncio.Event()
        self.sessions: list[HarnessSession] = []

    async def events(self, session: HarnessSession) -> AsyncIterator[HarnessEvent]:
        self.sessions.append(session)
        if len(self.sessions) == 1:
            async for event in super().events(session):
                yield event
            return
        self.subscribed.set()
        await asyncio.Future[None]()


@pytest.mark.asyncio
async def test_a_fork_follows_its_session_before_its_first_prompt(tmp_path: Path) -> None:
    service, persistence, _publisher, adapters = _service(tmp_path, adapter_type=_FollowingAdapter)
    try:
        harness_id, source_id = await _source(service, persistence, tmp_path)
        snapshot = await service.fork_conversation("owner", source_id, harness_id)

        adapter = adapters[-1]
        assert isinstance(adapter, _FollowingAdapter)
        await asyncio.wait_for(adapter.subscribed.wait(), timeout=1)
        seed, follow = adapter.sessions
        assert seed == follow
        assert follow.conversation_id == snapshot.detail.conversation.id
    finally:
        await service.stop()
