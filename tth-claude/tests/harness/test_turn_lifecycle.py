"""TurnLifecycle on its own: a real normalizer and recording callbacks, no adapter."""

from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import pytest
from tth_types.enums import ErrorCode
from tth_types.errors import DomainError
from tth_types.events import HarnessEvent

from tth_claude.harness.lifecycle import TurnLifecycle
from tth_claude.harness.normalizer import ClaudeNormalizer
from tth_claude.harness.schemas import (
    ClaudeAssistantMessage,
    ClaudeCommandLifecycle,
    ClaudeResultMessage,
    ClaudeSystemMessage,
    ClaudeTextBlock,
)

_SESSION = "session-1"
_TERMINAL = {"turn_completed", "turn_interrupted", "turn_failed"}


class Recorder:
    """The adapter's side of the callbacks: what was published, retired and stopped."""

    def __init__(self) -> None:
        self.events: list[HarnessEvent] = []
        self.retired: list[DomainError] = []
        self.stops = 0

    def emit(self, events: list[HarnessEvent]) -> None:
        self.events.extend(events)

    def retire(self, error: DomainError) -> None:
        self.retired.append(error)

    def stop(self) -> asyncio.Task[None]:
        self.stops += 1
        return asyncio.get_running_loop().create_task(asyncio.sleep(0))

    def terminals(self) -> list[tuple[str, UUID | None]]:
        return [
            (event.type, getattr(event, "turn_id", None))
            for event in self.events
            if event.type in _TERMINAL
        ]


def _lifecycle() -> tuple[TurnLifecycle, Recorder]:
    normalizer = ClaudeNormalizer()
    normalizer.set_session(_SESSION)
    recorder = Recorder()
    return TurnLifecycle(normalizer, recorder.emit, recorder.retire, recorder.stop), recorder


def _report(command: str, state: str) -> ClaudeCommandLifecycle:
    return ClaudeCommandLifecycle(command_uuid=command, state=state)


def _result(
    *answered: str, is_error: bool = False, origin: dict[str, str] | None = None
) -> ClaudeResultMessage:
    """The result of a native turn that took in the messages ``answered``."""
    return ClaudeResultMessage(
        subtype="error_during_execution" if is_error else "success",
        session_id=_SESSION,
        is_error=is_error,
        origin=origin,
        user_message_uuids=list(answered) or None,
    )


def _say(message_id: str, text: str) -> ClaudeAssistantMessage:
    return ClaudeAssistantMessage(
        content=[ClaudeTextBlock(text=text)], message_id=message_id, session_id=_SESSION
    )


async def _steered_turn_with_held_result(lifecycle: TurnLifecycle, recorder: Recorder) -> UUID:
    """A turn whose prompt ended in a result while its steer still runs."""
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    lifecycle.add("steer")
    await lifecycle.on_native(_say("m1", "story"))
    await lifecycle.on_native(_result("prompt"))
    await lifecycle.on_native(_report("prompt", "completed"))
    # The result is held: the steer may still run as the turn's next native turn.
    assert recorder.terminals() == []
    return turn_id


@pytest.mark.asyncio
async def test_a_held_result_continues_when_the_turn_runs_another_native_turn() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = await _steered_turn_with_held_result(lifecycle, recorder)
    # A system message neither continues nor ends the held result.
    published = len(recorder.events)
    await lifecycle.on_native(ClaudeSystemMessage(subtype="init"))
    assert len(recorder.events) == published
    await lifecycle.on_native(_report("steer", "started"))
    await lifecycle.on_native(_say("m2", "and more"))
    assert recorder.terminals() == []
    # Its result answers the turn's last message: no report of its end is awaited.
    await lifecycle.on_native(_result("steer"))
    assert recorder.terminals() == [("turn_completed", turn_id)]
    await lifecycle.on_native(_report("steer", "completed"))
    assert recorder.terminals() == [("turn_completed", turn_id)]
    texts = [
        getattr(event, "text", None)
        for event in recorder.events
        if event.type == "assistant_message_completed"
    ]
    assert texts == ["story", "and more"]
    assert recorder.stops == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["completed", "cancelled", "discarded", "refused"])
async def test_a_held_result_ends_the_turn_when_its_last_message_ends(state: str) -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = await _steered_turn_with_held_result(lifecycle, recorder)
    # The steer ends without a native turn of its own.
    await lifecycle.on_native(_report("steer", state))
    assert recorder.terminals() == [("turn_completed", turn_id)]
    # Nothing is left to drain.
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)
    assert recorder.stops == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ends",
    [
        [("prompt", "discarded")],
        [("prompt", "refused")],
        # CLI 2.1.358 reports a prompt withdrawn before it starts so.
        [("prompt", "cancelled")],
        [("prompt", "refused"), ("steer", "cancelled")],
        [("steer", "cancelled"), ("prompt", "refused")],
    ],
)
async def test_a_turn_whose_messages_are_all_dropped_fails(
    ends: list[tuple[str, str]],
) -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    for command, _ in ends:
        lifecycle.add(command)
    for command, state in ends:
        assert recorder.terminals() == []
        await lifecycle.on_native(_report(command, state))
    assert recorder.terminals() == [("turn_failed", turn_id)]
    assert not lifecycle.active and recorder.stops == 0
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)


@pytest.mark.asyncio
async def test_a_steer_that_never_runs_leaves_the_running_turn_to_its_result() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    lifecycle.add("steer")
    await lifecycle.on_native(_report("steer", "refused"))
    assert recorder.terminals() == []
    await lifecycle.on_native(_result("prompt"))
    assert recorder.terminals() == [("turn_completed", turn_id)]


_NOTIFICATION = {"kind": "task-notification"}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, _NOTIFICATION])
async def test_a_message_completed_mid_turn_waits_for_the_result_that_names_it(
    origin: dict[str, str] | None,
) -> None:
    """The CLI reports a message it handed over mid-turn completed just before
    that native turn's result, whoever started the native turn."""
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    await lifecycle.on_native(_say("m1", "answer"))
    await lifecycle.on_native(_report("prompt", "completed"))
    assert recorder.terminals() == []
    await lifecycle.on_native(_result("prompt", origin=origin))
    assert recorder.terminals() == [("turn_completed", turn_id)]
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)


@pytest.mark.asyncio
async def test_an_injected_result_that_answers_the_prompt_is_held_for_the_steer() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    lifecycle.add("steer")
    # One that answers none of the turn's messages ends nothing and is not held.
    await lifecycle.on_native(_result(origin=_NOTIFICATION))
    await lifecycle.on_native(_report("prompt", "started"))
    await lifecycle.on_native(_report("prompt", "completed"))
    await lifecycle.on_native(_result("prompt", origin=_NOTIFICATION))
    assert recorder.terminals() == []
    await lifecycle.on_native(_report("steer", "refused"))
    assert recorder.terminals() == [("turn_completed", turn_id)]


@pytest.mark.asyncio
async def test_a_result_settles_a_completed_message_its_list_leaves_out() -> None:
    """A result lists at most 64 of the messages its native turn took in."""
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    lifecycle.add("steer")
    await lifecycle.on_native(_report("steer", "completed"))
    await lifecycle.on_native(_result("prompt"))
    assert recorder.terminals() == [("turn_completed", turn_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["interrupted", "error", "stream failure"])
async def test_a_message_completed_before_its_turn_ends_is_no_leftover(ending: str) -> None:
    """The CLI never reports it again, so the next turn must not wait for it. An
    interrupted or error result may name none of the messages it took in."""
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    lifecycle.add("steer")
    await lifecycle.on_native(_report("steer", "started"))
    await lifecycle.on_native(_report("steer", "completed"))
    if ending == "stream failure":
        lifecycle.fail("provider_error", "stream failed", stop=True)
    else:
        if ending == "interrupted":
            lifecycle.interrupt()
        await lifecycle.on_native(_result(is_error=True))
    terminal = "turn_interrupted" if ending == "interrupted" else "turn_failed"
    assert recorder.terminals() == [(terminal, turn_id)]
    # The prompt's own end is still to come, and is all the drain waits for.
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(lifecycle.await_drain(), timeout=0.01)
    await lifecycle.on_native(_report("prompt", "cancelled"))
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)


@pytest.mark.asyncio
async def test_an_injected_error_result_that_names_nothing_ends_an_answered_turn() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    await lifecycle.on_native(_report("prompt", "completed"))
    await lifecycle.on_native(_result(is_error=True, origin=_NOTIFICATION))
    assert recorder.terminals() == [("turn_failed", turn_id)]
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [None, _NOTIFICATION])
async def test_an_error_result_that_names_its_message_alone_ends_the_turn(
    origin: dict[str, str] | None,
) -> None:
    """Some error results carry ``user_message_uuid`` and no list."""
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    result = _result(is_error=True, origin=origin)
    await lifecycle.on_native(result.model_copy(update={"user_message_uuid": "prompt"}))
    assert recorder.terminals() == [("turn_failed", turn_id)]
    # The result answered the prompt: no report of its end is awaited.
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_error", [False, True])
@pytest.mark.parametrize("origin", [None, _NOTIFICATION])
async def test_an_earlier_turns_late_result_leaves_the_next_turn_alone(
    is_error: bool, origin: dict[str, str] | None
) -> None:
    lifecycle, recorder = _lifecycle()
    failed, following = uuid4(), uuid4()
    assert lifecycle.begin(failed, "old")
    await lifecycle.on_native(_report("old", "started"))
    await lifecycle.on_native(_report("old", "completed"))
    lifecycle.fail("provider_error", "stream failed", stop=True)
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)
    assert lifecycle.begin(following, "new")
    published = len(recorder.events)
    await lifecycle.on_native(_result("old", is_error=is_error, origin=origin))
    assert len(recorder.events) == published
    await lifecycle.on_native(_report("new", "started"))
    await lifecycle.on_native(_result("new"))
    assert recorder.terminals() == [("turn_failed", failed), ("turn_completed", following)]


@pytest.mark.asyncio
async def test_a_steer_that_was_never_sent_ends_a_turn_with_no_other_message() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    lifecycle.add("steer")
    await lifecycle.on_native(_report("prompt", "refused"))
    assert recorder.terminals() == []
    lifecycle.unsent("steer")
    assert recorder.terminals() == [("turn_failed", turn_id)]


@pytest.mark.asyncio
async def test_a_steer_that_was_never_sent_leaves_an_answered_turn_to_its_result() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    lifecycle.add("steer")
    await lifecycle.on_native(_report("prompt", "completed"))
    lifecycle.unsent("steer")
    assert recorder.terminals() == []
    await lifecycle.on_native(_result("prompt"))
    assert recorder.terminals() == [("turn_completed", turn_id)]


@pytest.mark.asyncio
async def test_an_interrupt_ends_the_turn_on_its_held_result() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = await _steered_turn_with_held_result(lifecycle, recorder)
    lifecycle.interrupt()
    assert recorder.terminals() == [("turn_interrupted", turn_id)]


@pytest.mark.asyncio
async def test_leftover_messages_of_one_native_turn_share_one_stop() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    await lifecycle.on_native(_report("prompt", "started"))
    lifecycle.add("s1")
    lifecycle.add("s2")
    lifecycle.interrupt()
    await lifecycle.on_native(_result("prompt", is_error=True))
    assert recorder.terminals() == [("turn_interrupted", turn_id)]
    await lifecycle.on_native(_report("prompt", "cancelled"))
    # Ending after a result, the turn stopped nothing: no native turn runs.
    assert recorder.stops == 0
    # The CLI runs both leftovers as one native turn: it is stopped once.
    await lifecycle.on_native(_report("s1", "started"))
    await lifecycle.on_native(_report("s2", "started"))
    assert recorder.stops == 1
    # Its output belongs to no turn.
    published = len(recorder.events)
    await lifecycle.on_native(_say("stray", "stray"))
    assert len(recorder.events) == published
    await lifecycle.on_native(_result(is_error=True))
    await lifecycle.on_native(_report("s1", "cancelled"))
    await lifecycle.on_native(_report("s2", "cancelled"))
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)
    assert recorder.terminals() == [("turn_interrupted", turn_id)]


@pytest.mark.asyncio
async def test_a_drain_deadline_raises_a_protocol_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tth_claude.harness.lifecycle._LEFTOVER_TIMEOUT", 0.01)
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    assert lifecycle.begin(turn_id, "prompt")
    lifecycle.add("steer")
    await lifecycle.on_native(_report("prompt", "started"))
    # A failed stream: whatever the CLI still runs for the turn is stopped and drained.
    lifecycle.fail("provider_error", "stream failed", stop=True)
    assert recorder.terminals() == [("turn_failed", turn_id)]
    assert recorder.stops == 1
    with pytest.raises(DomainError) as failure:
        await lifecycle.await_drain()
    assert failure.value.code is ErrorCode.PROTOCOL_ERROR


@pytest.mark.asyncio
async def test_an_interrupt_before_a_turn_ends_it_until_cleared() -> None:
    lifecycle, recorder = _lifecycle()
    # No turn is active, yet the interrupt is kept for the next one.
    lifecycle.interrupt()
    interrupted = uuid4()
    assert not lifecycle.begin(interrupted, "prompt")
    assert recorder.terminals() == [("turn_interrupted", interrupted)]
    # A new submission clears it.
    lifecycle.clear_interrupt()
    assert lifecycle.begin(uuid4(), "next")
    assert recorder.terminals() == [("turn_interrupted", interrupted)]


@pytest.mark.asyncio
async def test_a_cancelled_approval_ends_the_turn_interrupted() -> None:
    lifecycle, recorder = _lifecycle()
    turn_id = uuid4()
    # With no turn active there is nothing for the CLI to stop.
    lifecycle.mark_interrupted(turn_id)
    assert lifecycle.begin(turn_id, "prompt")
    assert lifecycle.active and lifecycle.turn_id == turn_id
    lifecycle.mark_interrupted(turn_id)
    # The CLI stops the turn and reports an error result for it.
    await lifecycle.on_native(_result(is_error=True))
    assert recorder.terminals() == [("turn_interrupted", turn_id)]
    assert not lifecycle.active


@pytest.mark.asyncio
async def test_a_cancelled_approval_of_an_ended_turn_leaves_the_next_one_unmarked() -> None:
    lifecycle, recorder = _lifecycle()
    ended = uuid4()
    assert lifecycle.begin(ended, "prompt")
    lifecycle.fail("provider_error", "stream failed", stop=True)
    lifecycle.clear_interrupt()
    following = uuid4()
    assert lifecycle.begin(following, "next")
    # The ended turn's approval is answered only now.
    lifecycle.mark_interrupted(ended)
    await lifecycle.on_native(_result("next"))
    assert recorder.terminals() == [("turn_failed", ended), ("turn_completed", following)]


@pytest.mark.asyncio
async def test_a_rejected_prompt_ends_its_turn_silently() -> None:
    lifecycle, recorder = _lifecycle()
    assert lifecycle.begin(uuid4(), "prompt")
    lifecycle.unsent("prompt")
    # The caller receives the send error; nothing is published or stopped.
    lifecycle.reject_prompt("prompt")
    assert recorder.events == [] and recorder.stops == 0
    await asyncio.wait_for(lifecycle.await_drain(), timeout=0.1)
    assert lifecycle.begin(uuid4(), "next")
