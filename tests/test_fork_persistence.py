"""What a fork reads of its source and how a conversation that began with
copied turns is titled, against the Django persistence."""

from __future__ import annotations

from uuid import uuid4

import pytest
from tests.phase8_fixtures import NOW, PROMPT, commit_turn, idle_state

from talktoharnesses.application.handoff import HandoffDocument, HandoffMessage
from talktoharnesses.django.models import ConversationAggregate, TurnRecord
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import DomainError, ErrorCode, MessageRole, TurnStatus
from talktoharnesses.domain.events import TranscriptImportedPayload
from talktoharnesses.domain.transitions import append_events
from talktoharnesses.domain.turn_summaries import TurnSummaryQuery


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_copied_turns_title_a_conversation_until_its_own_first_prompt() -> None:
    persistence = DjangoPersistence()
    turn_id = uuid4()
    copied = HandoffDocument(
        entries=(
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_id,
                role=MessageRole.USER,
                text="the source asked this first",
                turn_order_index=1,
                order_index=1,
            ),
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_id,
                role=MessageRole.ASSISTANT,
                text="and was answered",
                turn_order_index=1,
                order_index=2,
            ),
        )
    )
    state, events = append_events(
        idle_state(),
        NOW,
        [
            TranscriptImportedPayload(
                turn_count=1, message_count=2, tool_count=0, turn_ids=(turn_id,)
            )
        ],
    )

    await persistence.commit_transcript_import(state, copied, events)

    # Until it has a prompt of its own, it is titled as its source was.
    cid = state.conversation.id
    loaded = await persistence.get_snapshot(cid, "owner")
    assert loaded.conversation.title_derived == "the source asked this first"
    shell = await ConversationAggregate.objects.aget(conversation_id=cid)
    assert shell.title == "the source asked this first"
    # The projections carry the one order the copied rows were written in,
    # and mark the copied turn so snapshot-only readers know it is copied.
    snapshot = await persistence.get_conversation_snapshot(cid, "owner")
    assert [turn.copied for turn in snapshot.detail.turns] == [True]
    assert sorted(message.order_index for message in snapshot.detail.messages) == [1, 2]
    page = await persistence.page_messages(cid, "owner")
    assert sorted(message.order_index for message in page.items) == [1, 2]
    # A copied turn is the conversation's history, and no run of its own:
    # its turn summaries and its usage count leave it out.
    assert await TurnRecord.objects.filter(conversation_id=cid, copied=True).acount() == 1
    query = TurnSummaryQuery(conversation_ids=(cid,))
    assert (await persistence.query_turn_summaries("owner", query)).items == ()
    (usage,) = await persistence.conversation_usage("owner", [cid])
    assert (usage.turns, usage.first_turn_at) == (0, None)

    await commit_turn(persistence, loaded, prompt=PROMPT, key="own-1", now=NOW, assistant_text="ok")

    loaded = await persistence.get_snapshot(cid, "owner")
    assert loaded.conversation.title_derived == "one two three four five six seven eight"
    after_own = await persistence.get_conversation_snapshot(cid, "owner")
    assert [turn.copied for turn in after_own.detail.turns] == [True, False]
    shell = await ConversationAggregate.objects.aget(conversation_id=cid)
    assert shell.title == "one two three four five six seven eight"
    (own,) = (await persistence.query_turn_summaries("owner", query)).items
    assert own.prompt == PROMPT
    (usage,) = await persistence.conversation_usage("owner", [cid])
    assert usage.turns == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_fork_reads_the_turns_that_ended_and_no_other() -> None:
    persistence = DjangoPersistence()
    state = idle_state()
    await persistence.save_snapshot(state)
    cid = state.conversation.id
    state = await commit_turn(
        persistence, state, prompt="first prompt", key="t1", now=NOW, assistant_text="first answer"
    )
    await commit_turn(
        persistence, state, prompt="second prompt", key="t2", now=NOW, assistant_text="second"
    )
    first, second = [
        turn.turn_id
        async for turn in TurnRecord.objects.filter(conversation_id=cid).order_by("order_index")
    ]

    both = await persistence.read_retained_handoff(cid, owner_id="owner", ended_only=True)
    assert [entry.text for entry in both.entries if isinstance(entry, HandoffMessage)] == [
        "first prompt",
        "first answer",
        "second prompt",
        "second",
    ]

    # A turn that has not ended is left out, with everything it has so far.
    await TurnRecord.objects.filter(turn_id=second).aupdate(status=TurnStatus.RUNNING.value)
    ended = await persistence.read_retained_handoff(cid, owner_id="owner", ended_only=True)
    assert {entry.turn_id for entry in ended.entries} == {first}
    # The export still reads every retained row.
    exported, _title = await persistence.read_retained_export(cid, "owner")
    assert {entry.turn_id for entry in exported.entries} == {first, second}

    with pytest.raises(DomainError) as foreign:
        await persistence.read_retained_handoff(cid, owner_id="someone-else", ended_only=True)
    assert foreign.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as missing:
        await persistence.read_retained_handoff(uuid4(), owner_id="owner", ended_only=True)
    assert missing.value.code is ErrorCode.NOT_FOUND
