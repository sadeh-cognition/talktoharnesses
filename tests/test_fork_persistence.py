"""What a fork reads of its source and how a conversation that began with
copied turns is titled, against the Django persistence."""

from __future__ import annotations

from uuid import uuid4

import pytest
from tests.phase8_fixtures import NOW, PROMPT, commit_turn, idle_state

from talktoharnesses.application.handoff import HandoffDocument, HandoffMessage, HandoffTool
from talktoharnesses.django.models import (
    ConversationAggregate,
    MessageRecord,
    PlanRecord,
    ToolRecord,
    TurnRecord,
)
from talktoharnesses.django.persistence import DjangoPersistence
from talktoharnesses.domain import DomainError, ErrorCode, MessageRole, ToolOutcome, TurnStatus
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageStartedPayload,
    PlanCreatedPayload,
    PlanUpdatedPayload,
    ToolCompletedPayload,
    ToolRequestedPayload,
    TranscriptImportedPayload,
)
from talktoharnesses.domain.models import PlanItem
from talktoharnesses.domain.transitions import (
    append_events,
    complete_turn,
    start_turn,
    submit_turn,
)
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
        [TranscriptImportedPayload(turn_count=1, message_count=2, tool_count=0)],
    )

    await persistence.commit_transcript_import(state, copied, events)

    # Until it has a prompt of its own, it is titled as its source was.
    cid = state.conversation.id
    loaded = await persistence.get_snapshot(cid, "owner")
    assert loaded.conversation.title_derived == "the source asked this first"
    shell = await ConversationAggregate.objects.aget(conversation_id=cid)
    assert shell.title == "the source asked this first"
    # Snapshot rows already arrive in canonical conversation order without re-sorting,
    # and mark the copied turn so snapshot-only readers know it is copied.
    snapshot = await persistence.get_conversation_snapshot(cid, "owner")
    assert [turn.copied for turn in snapshot.detail.turns] == [True]
    assert [
        (message.order_index, message.role, message.text) for message in snapshot.detail.messages
    ] == [
        (1, MessageRole.USER, "the source asked this first"),
        (2, MessageRole.ASSISTANT, "and was answered"),
    ]
    page = await persistence.page_messages(cid, "owner")
    assert [message.order_index for message in page.items] == [2, 1]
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
    # Up to a turn: that one and those before it.
    early = await persistence.read_retained_handoff(
        cid, owner_id="owner", ended_only=True, through_turn_id=first
    )
    assert {entry.turn_id for entry in early.entries} == {first}
    with pytest.raises(DomainError) as unknown:
        await persistence.read_retained_handoff(cid, ended_only=True, through_turn_id=uuid4())
    assert unknown.value.code is ErrorCode.NOT_FOUND

    # A turn that has not ended is left out, with everything it has so far.
    await TurnRecord.objects.filter(turn_id=second).aupdate(status=TurnStatus.RUNNING.value)
    ended = await persistence.read_retained_handoff(cid, owner_id="owner", ended_only=True)
    assert {entry.turn_id for entry in ended.entries} == {first}
    with pytest.raises(DomainError) as unfinished:
        await persistence.read_retained_handoff(cid, ended_only=True, through_turn_id=second)
    assert unfinished.value.code is ErrorCode.INVALID_STATE
    # Without ended_only, through_turn_id does not enforce fork's ended-turn rule.
    through_running = await persistence.read_retained_handoff(
        cid, owner_id="owner", ended_only=False, through_turn_id=second
    )
    assert {entry.turn_id for entry in through_running.entries} == {first, second}
    # The export still reads every retained row.
    exported, _title = await persistence.read_retained_export(cid, "owner")
    assert {entry.turn_id for entry in exported.entries} == {first, second}

    with pytest.raises(DomainError) as foreign:
        await persistence.read_retained_handoff(cid, owner_id="someone-else", ended_only=True)
    assert foreign.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(DomainError) as missing:
        await persistence.read_retained_handoff(uuid4(), owner_id="owner", ended_only=True)
    assert missing.value.code is ErrorCode.NOT_FOUND


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_multi_turn_fork_and_subsequent_live_turn_keep_conversation_wide_order() -> None:
    """Multi-turn copied history and later live turns stay strictly ordered across
    snapshots and tool pagination."""
    persistence = DjangoPersistence()
    turn_one, turn_two = uuid4(), uuid4()
    copied = HandoffDocument(
        entries=(
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_one,
                role=MessageRole.USER,
                text="first prompt",
                turn_order_index=1,
                order_index=1,
            ),
            HandoffTool(
                id=uuid4(),
                turn_id=turn_one,
                tool_name="tool-1a",
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=1,
                order_index=2,
            ),
            HandoffTool(
                id=uuid4(),
                turn_id=turn_one,
                tool_name="tool-1b",
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=1,
                order_index=3,
            ),
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_one,
                role=MessageRole.ASSISTANT,
                text="first answer",
                turn_order_index=1,
                order_index=4,
            ),
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_two,
                role=MessageRole.USER,
                text="second prompt",
                turn_order_index=2,
                order_index=5,
            ),
            HandoffTool(
                id=uuid4(),
                turn_id=turn_two,
                tool_name="tool-2",
                outcome=ToolOutcome.SUCCESS,
                turn_order_index=2,
                order_index=6,
            ),
            HandoffMessage(
                id=uuid4(),
                turn_id=turn_two,
                role=MessageRole.ASSISTANT,
                text="second answer",
                turn_order_index=2,
                order_index=7,
            ),
        )
    )
    state, events = append_events(
        idle_state(),
        NOW,
        [TranscriptImportedPayload(turn_count=2, message_count=4, tool_count=3)],
    )
    await persistence.commit_transcript_import(state, copied, events)

    cid = state.conversation.id
    snapshot = await persistence.get_conversation_snapshot(cid, "owner")
    assert [m.text for m in snapshot.detail.messages] == [
        "first prompt",
        "first answer",
        "second prompt",
        "second answer",
    ]
    assert [t.tool_name for t in snapshot.detail.tools] == ["tool-1a", "tool-1b", "tool-2"]
    paged_before = await persistence.page_tools(cid, "owner")
    assert [t.tool_name for t in paged_before.items] == ["tool-2", "tool-1b", "tool-1a"]
    # Message pagination walks copied history strictly newest-first by order_index
    # across page boundaries even when all copied messages share one created_at.
    msg_page_1 = await persistence.page_messages(cid, "owner", limit=2)
    assert [m.text for m in msg_page_1.items] == ["second answer", "second prompt"]
    assert msg_page_1.next_cursor is not None
    msg_page_2 = await persistence.page_messages(
        cid, "owner", cursor=msg_page_1.next_cursor, limit=2
    )
    assert [m.text for m in msg_page_2.items] == ["first answer", "first prompt"]
    assert msg_page_2.next_cursor is None

    # Now run the fork's own turn with a plan, a tool, and an assistant message
    # while event sequences stay <= copied max 7: every new item must receive a
    # strictly increasing order_index with no collision after the plan, and
    # updating the plan preserves its original order_index.
    loaded = await persistence.get_snapshot(cid, "owner")
    queued = submit_turn(loaded, prompt="live prompt", idempotency_key="own-1", now=NOW)
    assert queued.command is not None
    await persistence.accept_command(queued.command)
    running = start_turn(queued.state, now=NOW)
    assert running.state.active_turn is not None
    live_turn_id = running.state.active_turn.id
    plan_id, tool_id, msg_id = uuid4(), uuid4(), uuid4()
    current, streamed = append_events(
        running.state,
        NOW,
        [
            PlanCreatedPayload(
                turn_id=live_turn_id,
                plan_id=plan_id,
                items=(PlanItem(id="1", title="step one"),),
            ),
            PlanUpdatedPayload(
                turn_id=live_turn_id,
                plan_id=plan_id,
                items=(PlanItem(id="1", title="step one", status="done"),),
            ),
            ToolRequestedPayload(
                turn_id=live_turn_id,
                tool_id=tool_id,
                tool_name="bash",
                arguments={"cmd": "ls"},
            ),
            ToolCompletedPayload(
                turn_id=live_turn_id,
                tool_id=tool_id,
                tool_name="bash",
                outcome=ToolOutcome.SUCCESS,
                exit_status=0,
                output_tail="listing",
            ),
            AssistantMessageStartedPayload(turn_id=live_turn_id, message_id=msg_id),
            AssistantMessageCompletedPayload(
                turn_id=live_turn_id, message_id=msg_id, text="live answer"
            ),
        ],
    )
    completed = complete_turn(current, now=NOW, has_assistant_message=True)
    await persistence.commit_turn_batch(
        cid,
        loaded.conversation.version,
        completed.state,
        (*queued.events, *running.events, *streamed, *completed.events),
        (completed.state.commands[queued.command.id],),
    )

    after = await persistence.get_conversation_snapshot(cid, "owner")
    assert [m.text for m in after.detail.messages] == [
        "first prompt",
        "first answer",
        "second prompt",
        "second answer",
        "live prompt",
        "live answer",
    ]
    assert [t.tool_name for t in after.detail.tools] == ["tool-1a", "tool-1b", "tool-2", "bash"]
    live_prompt_order = (
        await MessageRecord.objects.filter(turn_id=live_turn_id, role=MessageRole.USER.value)
        .values_list("order_index", flat=True)
        .afirst()
    )
    plan_order = (
        await PlanRecord.objects.filter(plan_id=plan_id)
        .values_list("order_index", flat=True)
        .afirst()
    )
    tool_order = (
        await ToolRecord.objects.filter(tool_id=tool_id)
        .values_list("order_index", flat=True)
        .afirst()
    )
    live_answer_order = (
        await MessageRecord.objects.filter(message_id=msg_id)
        .values_list("order_index", flat=True)
        .afirst()
    )
    assert [live_prompt_order, plan_order, tool_order, live_answer_order] == [8, 9, 10, 11]

    paged_after = await persistence.page_tools(cid, "owner")
    assert [t.tool_name for t in paged_after.items] == ["bash", "tool-2", "tool-1b", "tool-1a"]
    paged_msgs_after = await persistence.page_messages(cid, "owner", limit=3)
    assert [m.text for m in paged_msgs_after.items] == [
        "live answer",
        "live prompt",
        "second answer",
    ]
