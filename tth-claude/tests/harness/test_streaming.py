"""Partial messages: text and thinking stream as deltas, and complete once.

The CLI sends every content block twice with partial messages on: as stream
events while the model writes it, then complete in an ``assistant`` message.
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from tth_types.adapter import TurnRequest
from tth_types.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    AssistantMessageStartedPayload,
    HarnessEvent,
    ReasoningCompletedPayload,
    ReasoningDeltaPayload,
    ToolRequestedPayload,
    TurnInterruptedPayload,
)
from tth_types.stream_contract import streamed_items

from tests.harness.helpers import scripted_session, turn_events
from tests.native_stream import (
    assistant,
    block_start,
    block_stop,
    feed,
    finish,
    message_start,
    stream,
    text_block,
    text_delta,
    thinking_block,
    thinking_delta,
    turn,
)
from tth_claude.harness.normalizer import ClaudeNormalizer, _stable_uuid
from tth_claude.harness.schemas import ClaudeResultMessage


def _texts(events: list[HarnessEvent]) -> list[str]:
    return [e.text for e in events if isinstance(e, AssistantMessageDeltaPayload)]


def _thoughts(events: list[HarnessEvent]) -> list[str]:
    return [e.text for e in events if isinstance(e, ReasoningDeltaPayload)]


def _message(events: list[HarnessEvent]) -> AssistantMessageCompletedPayload:
    (completed,) = [e for e in events if isinstance(e, AssistantMessageCompletedPayload)]
    return completed


def _reasoning(events: list[HarnessEvent]) -> ReasoningCompletedPayload:
    (completed,) = [e for e in events if isinstance(e, ReasoningCompletedPayload)]
    return completed


def test_text_streams_under_the_id_its_complete_message_would_have_had() -> None:
    n = ClaudeNormalizer()
    n.set_session("sess-1")
    turn_id, message_id = uuid4(), _stable_uuid("msg:msg_1")
    n.begin_turn(turn_id)
    started = feed(n, message_start("msg_1"), block_start(0, "text"), text_delta(0, "Hel"))
    assert started == [
        AssistantMessageStartedPayload(turn_id=turn_id, message_id=message_id),
        AssistantMessageDeltaPayload(
            turn_id=turn_id, message_id=message_id, sequence=1, text="Hel"
        ),
    ]
    more = feed(n, text_delta(0, "lo"), block_stop(0))
    assert _texts(more) == ["lo"]
    # The complete message repeats what streamed: nothing is published again.
    assert feed(n, assistant("msg_1", text_block("Hello"))) == []
    completed = _message(finish(n))
    assert (completed.message_id, completed.text) == (message_id, "Hello")
    assert completed.model == "claude"


@pytest.mark.parametrize("complete_before_stop", [True, False])
def test_a_block_completes_once_whichever_way_its_stop_and_message_are_ordered(
    complete_before_stop: bool,
) -> None:
    n = turn()
    events = feed(n, message_start("msg_1"), block_start(0, "text"), text_delta(0, "Hello"))
    closing = [assistant("msg_1", text_block("Hello")), block_stop(0)]
    events += feed(n, *(closing if complete_before_stop else reversed(closing)))
    events += finish(n)
    assert _texts(events) == ["Hello"]
    assert _message(events).text == "Hello"


def test_several_blocks_of_one_message_stream_into_one_message_and_one_reasoning() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "thinking"),
        thinking_delta(0, "weigh "),
        thinking_delta(0, "it"),
        block_stop(0),
        assistant("msg_1", thinking_block("weigh it")),
        block_start(1, "text"),
        text_delta(1, "First. "),
        assistant("msg_1", text_block("First. ")),
        block_stop(1),
        block_start(2, "tool_use"),
        block_stop(2),
        assistant("msg_1", {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}),
        block_start(3, "text"),
        text_delta(3, "Sec"),
        text_delta(3, "ond."),
        block_stop(3),
        assistant("msg_1", text_block("Second.")),
    )
    events += finish(n)
    assert _thoughts(events) == ["weigh ", "it"]
    assert _texts(events) == ["First. ", "Sec", "ond."]
    assert sum(isinstance(e, ToolRequestedPayload) for e in events) == 1
    assert _reasoning(events).text == "weigh it"
    assert _message(events).text == "First. Second."
    assert len(streamed_items(events, "message")) == 1


def test_adjacent_text_blocks_with_messages_of_their_own_complete_one_by_one() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "One. "),
        block_stop(0),
        block_start(1, "text"),
        text_delta(1, "Two."),
        block_stop(1),
        # Both messages come after both blocks ended.
        assistant("msg_1", text_block("One. ")),
        assistant("msg_1", text_block("Two.")),
    )
    assert _texts(events) == ["One. ", "Two."]
    assert _message(finish(n)).text == "One. Two."


def test_a_block_s_message_after_the_next_block_started_leaves_that_block_streaming() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "One. "),
        block_stop(0),
        block_start(1, "text"),
        # The first block's message tells only the first block.
        assistant("msg_1", text_block("One. ")),
        text_delta(1, "Tw"),
        text_delta(1, "o."),
        block_stop(1),
        assistant("msg_1", text_block("Two.")),
    )
    assert _texts(events) == ["One. ", "Tw", "o."]
    assert _message(finish(n)).text == "One. Two."


def test_adjacent_text_blocks_sent_joined_as_one_block_are_published_once() -> None:
    """CLI 2.1.316 joins a run of adjacent text blocks when it cites web searches."""
    n = turn(redaction=("SECRETKEY",))
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Cited: SECR"),
        block_stop(0),
        block_start(1, "text"),
        text_delta(1, "ETKEY is "),
        block_stop(1),
        block_start(2, "text"),
        text_delta(2, "public."),
        block_stop(2),
        assistant("msg_1", text_block("Cited: SECRETKEY is public.")),
    )
    events += finish(n)
    (message,) = streamed_items(events, "message")
    # The secret ran from one block into the next and is redacted all the same.
    assert message.appended == message.completed == "Cited: [REDACTED] is public."
    assert len(message.deltas) > 1


def test_text_before_and_after_a_tool_use_stays_one_message() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Looking. "),
        assistant("msg_1", text_block("Looking. ")),
        block_stop(0),
        block_start(1, "tool_use"),
        assistant("msg_1", {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}),
        block_stop(1),
        {
            "type": "user",
            "session_id": "sess-1",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]},
        },
        # The next request's blocks count from zero again.
        message_start("msg_2"),
        block_start(0, "text"),
        text_delta(0, "Fou"),
        text_delta(0, "nd."),
        assistant("msg_2", text_block("Found.")),
        block_stop(0),
    )
    events += finish(n)
    assert _texts(events) == ["Looking. ", "Fou", "nd."]
    (message,) = streamed_items(events, "message")
    assert message.item_id == _stable_uuid("msg:msg_1")
    assert message.completed == message.appended == "Looking. Found."


def test_an_interrupted_stream_completes_as_far_as_it_streamed() -> None:
    n = turn(redaction=("SECRETKEY",))
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "thinking"),
        thinking_delta(0, "half a tho"),
        block_start(1, "text"),
        text_delta(1, "Half an ans"),
    )
    # The redactor still holds each block's last characters back.
    assert "".join(_texts(events)) != "Half an ans"
    closing = finish(n, interrupted=True)
    assert _reasoning(events + closing).text == "half a tho"
    assert _message(events + closing).text == "Half an ans"
    assert "".join(_texts(events + closing)) == "Half an ans"
    assert isinstance(closing[-1], TurnInterruptedPayload)


def test_a_stream_that_lost_its_tail_gets_it_from_the_complete_message() -> None:
    n = turn()
    events = feed(n, message_start("msg_1"), block_start(0, "text"), text_delta(0, "Hel"))
    events += feed(n, assistant("msg_1", text_block("Hello")))
    assert _texts(events) == ["Hel", "lo"]
    assert _message(events + finish(n)).text == "Hello"


def test_the_complete_text_wins_over_a_stream_that_told_it_differently() -> None:
    n = turn()
    streamed = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Helo"),
        block_start(1, "thinking"),
        thinking_delta(1, "hmn"),
    )
    assert (_texts(streamed), _thoughts(streamed)) == (["Helo"], ["hmn"])
    final = feed(n, assistant("msg_1", text_block("Hello"), thinking_block("hmm")))
    # Deltas cannot take text back, so none is added: the completions carry it.
    assert _texts(final) == [] and _thoughts(final) == []
    closing = finish(n)
    assert _message(closing).text == "Hello"
    assert _reasoning(closing).text == "hmm"


def test_a_block_that_stopped_takes_no_more_text_from_its_stream() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Hel"),
        block_stop(0),
        text_delta(0, "ignored"),
    )
    # Its complete text goes on from what streamed: the rest is published.
    events += feed(n, assistant("msg_1", text_block("Hello")))
    assert _texts(events) == ["Hel", "lo"]
    assert _message(finish(n)).text == "Hello"


def test_a_request_answered_again_leaves_its_unfinished_blocks_out() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Kept. "),
        assistant("msg_1", text_block("Kept. ")),
        block_start(1, "text"),
        text_delta(1, "Lost to an err"),
        # The request failed mid-stream and the CLI sends it again.
        message_start("msg_2"),
        block_start(0, "text"),
        text_delta(0, "Whole."),
        assistant("msg_2", text_block("Whole.")),
    )
    completed = _message(events + finish(n))
    assert completed.text == "Kept. Whole."
    assert completed.message_id == _stable_uuid("msg:msg_1")


def test_an_unstreamed_answer_to_a_failed_stream_replaces_what_streamed() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "thinking"),
        thinking_delta(0, "half a tho"),
        block_start(1, "text"),
        text_delta(1, "Half an ans"),
        # The CLI asks again without streaming: a message no stream event told.
        assistant("msg_2", thinking_block("a thought"), text_block("An answer.")),
    )
    assert _texts(events) == ["Half an ans", "An answer."]
    closing = finish(n)
    assert _reasoning(closing).text == "a thought"
    assert _message(closing).text == "An answer."


def test_a_subagent_s_messages_are_published_whole_and_leave_the_stream_alone() -> None:
    n = turn()
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "text"),
        text_delta(0, "Main "),
        # Its stream events are not read; its complete message is.
        message_start("sub_1", parent="task-1"),
        block_start(0, "text", parent="task-1"),
        text_delta(0, "sub", parent="task-1"),
        assistant("sub_1", text_block("[sub] "), parent="task-1"),
        text_delta(0, "thread."),
        assistant("msg_1", text_block("Main thread.")),
    )
    assert _texts(events) == ["Main ", "[sub] ", "thread."]
    # The completion keeps each block's text whole, in the order the blocks started.
    assert _message(finish(n)).text == "Main thread.[sub] "


def test_a_stream_joined_halfway_waits_for_its_complete_message() -> None:
    n = turn()
    # No message or block start arrived in this turn.
    assert feed(n, text_delta(0, "lo"), block_stop(0)) == []
    assert feed(n, message_start("msg_1"), text_delta(4, "lo")) == []
    events = feed(n, assistant("msg_1", text_block("Hello")))
    assert _texts(events) == ["Hello"]
    assert _message(finish(n)).text == "Hello"


def test_stream_events_outside_a_turn_or_during_a_resume_are_not_published() -> None:
    idle = ClaudeNormalizer()
    idle.set_session("sess-1")
    frames = (message_start("msg_1"), block_start(0, "text"), text_delta(0, "Hello"))
    assert feed(idle, *frames) == []
    resuming = ClaudeNormalizer()
    resuming.set_session("sess-1", resync=True)
    resuming.begin_turn(uuid4())
    assert feed(resuming, *frames) == []


def test_the_next_turn_starts_from_no_stream() -> None:
    n = turn()
    feed(n, message_start("msg_1"), block_start(0, "text"), text_delta(0, "one"))
    assert _message(finish(n)).text == "one"
    n.begin_turn(uuid4())
    # A delta for the last turn's block has no block in this one.
    assert feed(n, text_delta(0, " more")) == []
    events = feed(n, assistant("msg_9", text_block("two")))
    assert _message(events + finish(n)).text == "two"


def test_a_secret_split_across_deltas_is_redacted_as_in_a_whole_block() -> None:
    n = turn(redaction=("SECRETKEY",))
    events = feed(
        n,
        message_start("msg_1"),
        block_start(0, "thinking"),
        thinking_delta(0, "it reads SEC"),
        thinking_delta(0, "RETKEY there"),
        block_stop(0),
        block_start(1, "text"),
        text_delta(1, "the key SECR"),
        text_delta(1, "ETK"),
        text_delta(1, "EY is set"),
        assistant("msg_1", thinking_block("it reads SECRETKEY there")),
        assistant("msg_1", text_block("the key SECRETKEY is set")),
    )
    events += finish(n)
    assert all("SECRETKEY" not in getattr(e, "text", "") for e in events)
    assert "".join(_thoughts(events)) == _reasoning(events).text == "it reads [REDACTED] there"
    assert "".join(_texts(events)) == _message(events).text == "the key [REDACTED] is set"


def test_a_block_that_starts_with_text_streams_it() -> None:
    n = turn()
    started = stream(
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": "He"},
        }
    )
    events = feed(n, message_start("msg_1"), started, text_delta(0, "llo"))
    assert _texts(events) == ["He", "llo"]
    assert feed(n, assistant("msg_1", text_block("Hello"))) == []


def test_a_steered_turn_s_next_native_turn_streams_a_message_of_its_own() -> None:
    n = turn()
    first = feed(n, message_start("msg_1"), block_start(0, "text"), text_delta(0, "one"))
    first += n.continue_after(ClaudeResultMessage(subtype="success", session_id="sess-1"))
    second = feed(n, message_start("msg_2"), block_start(0, "text"), text_delta(0, "two"))
    second += finish(n)
    assert _message(first).text == "one"
    assert _message(second).text == "two"
    assert _message(first).message_id != _message(second).message_id


@pytest.mark.asyncio
async def test_the_adapter_asks_for_partial_messages_and_streams_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    assert getattr(client.options, "include_partial_messages", None) is True
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.started("hi")
    for frame in (
        message_start("m1"),
        block_start(0, "text"),
        text_delta(0, "po"),
        text_delta(0, "ng"),
        block_stop(0),
    ):
        client.feed.put_nowait({**frame, "session_id": client.session_id})
    client.say("m1", "pong")
    client.result()
    client.completed("hi")
    events = await turn_events(adapter, session)
    deltas = [e.text for e in events if isinstance(e, AssistantMessageDeltaPayload)]
    assert deltas == ["po", "ng"]
    completed = [e for e in events if isinstance(e, AssistantMessageCompletedPayload)]
    assert [e.text for e in completed] == ["pong"]
    await adapter.close(session)
