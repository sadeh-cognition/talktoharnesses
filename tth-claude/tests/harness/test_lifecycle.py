from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from claude_agent_sdk import ResultError
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision
from tth_types.errors import DomainError
from tth_types.events import (
    TurnFailedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import InteractionAnswer

from tests.claude_transport import ScriptedClaudeClient, option_get
from tests.harness.helpers import (
    events_until_text,
    events_until_type,
    scripted_session,
    texts,
    turn_events,
    until,
)
from tth_claude.harness.adapter import ClaudeAdapter


@pytest.mark.asyncio
@pytest.mark.parametrize("cancelled", [False, True])
async def test_completed_prompt_send_cleanup_cannot_end_the_next_turn(
    monkeypatch: pytest.MonkeyPatch, cancelled: bool
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    release = asyncio.Event()
    query = client.query

    async def delayed_query(
        prompt: str | AsyncIterator[dict[str, object]], session_id: str = "default"
    ) -> None:
        await query(prompt, session_id)
        if client.prompts[-1] == "first":
            await release.wait()
            raise ConnectionError("late send failure")

    monkeypatch.setattr(client, "query", delayed_query)
    first = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="first"))
    )
    await until(lambda: client.prompts == ["first"])
    client.started("first")
    client.result()
    client.completed("first")
    assert getattr((await turn_events(adapter, session))[-1], "type", None) == "turn_completed"
    next_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=next_id, prompt="next"))
    if cancelled:
        first.cancel()
    else:
        release.set()
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError):
        await first
    assert adapter._lifecycle.active
    assert client.interrupts == 0
    client.started("next")
    client.say("new", "safe reply")
    client.result()
    client.completed("next")
    events = await turn_events(adapter, session)
    assert texts(events) == ["safe reply"]
    assert getattr(events[-1], "type", None) == "turn_completed"
    assert getattr(events[-1], "turn_id", None) == next_id
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["result", "held_deadline", "held_continue", "frame"])
async def test_fatal_protocol_errors_retire_all_session_work(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    monkeypatch.setattr("tth_claude.harness.lifecycle._LIFECYCLE_TIMEOUT", 0.02)
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    reader = adapter._reader_task
    stream = adapter.events(session)
    stop_started = asyncio.Event()
    stop_cancelled = asyncio.Event()

    async def blocked_interrupt() -> None:
        stop_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stop_cancelled.set()

    monkeypatch.setattr(client, "interrupt", blocked_interrupt)
    stop = adapter._start_interrupt()
    await stop_started.wait()
    interaction_id = uuid4()
    answer = asyncio.get_running_loop().create_future()
    adapter._pending_interactions[interaction_id] = answer
    if fault == "frame":
        client.feed.put_nowait({"type": "assistant", "message": {"content": [7]}})
    else:
        if fault.startswith("held"):
            client.started("hi")
        client.feed.put_nowait(
            {"type": "result", "subtype": "success", "session_id": "wrong-session"}
        )
        if fault == "held_continue":
            client.say("next-native", "more")
    events = await turn_events(adapter, session)
    terminal = events[-1]
    assert isinstance(terminal, TurnFailedPayload) and terminal.turn_id == turn_id
    assert terminal.error_code == (
        "unsupported_native_event" if fault == "frame" else "protocol_error"
    )
    assert adapter._closed
    with pytest.raises(DomainError, match="closed"):
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="refused"))
    # The public close operation also waits for retirement already in progress.
    await adapter.close(session)
    assert client.disconnected and adapter._client is None
    assert reader is not None and reader.done()
    assert stop.done() and stop_cancelled.is_set() and not adapter._interrupt_tasks
    assert answer.done() and not adapter._pending_interactions
    # No held result's deadline outlives the session to publish after its end.
    await asyncio.sleep(0.05)
    assert not [event async for event in stream]
    assert adapter._event_q.empty()


@pytest.mark.asyncio
async def test_a_steer_goes_to_the_cli_as_a_user_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    # The turn follows the CLI's lifecycle reports, which need no echoes.
    assert not option_get(client.options, "extra_args")
    hooks = cast(dict[str, object], option_get(client.options, "hooks") or {})
    assert "PostToolUse" not in hooks
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.queued("hi")
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    assert client.prompts == ["hi", "more"]
    # Each goes with its own uuid; the steer as written, so the CLI neither
    # runs a leading "/" nor expands "@path" in it, while the prompt keeps both.
    assert len({m["uuid"] for m in client.streamed}) == 2
    assert [m.get("client_composed") for m in client.streamed] == [None, True]
    # Handed over after a tool result (the floor CLI's order): one native turn.
    client.queued("more")
    client.started("more")
    client.say("m1", "did both")
    client.completed("more")
    client.result()
    client.completed("hi")
    events = await turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert types.count("turn_completed") == 1
    # Once the turn ended, a steer is refused and the orchestrator queues it.
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="late")) is False
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_steer_the_cli_runs_as_its_next_native_turn_stays_in_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    client.queued("more")
    # No tool result came to carry the steer: the CLI ends the native turn and
    # runs the steer as its next one.
    client.say("m1", "story")
    client.result(usage={"input_tokens": 10, "output_tokens": 3})
    client.completed("hi")
    client.started("more")
    client.system("init")
    client.replay("more")
    client.say("m2", "and more")
    client.result(cost=0.25, usage={"input_tokens": 12, "output_tokens": 2})
    client.completed("more")
    events = await turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert texts(events) == ["story", "and more"]
    assert types.count("turn_completed") == 1
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (22, 5)
    assert [
        getattr(e, "cost", None) for e in events if getattr(e, "type", None) == "cost_updated"
    ] == ["0.25"]
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_slow_steer_turn_is_awaited_without_a_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once the CLI reports the steer started, its native turn may take its time."""
    monkeypatch.setattr("tth_claude.harness.lifecycle._LIFECYCLE_TIMEOUT", 0.05)
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    client.queued("more")
    client.say("m1", "story")
    client.result()
    client.completed("hi")
    client.started("more")
    client.system("init")
    client.system("api_retry")
    await asyncio.sleep(0.2)  # a slow first block, or API retries
    client.say("m2", "and more")
    client.result()
    client.completed("more")
    events = await turn_events(adapter, session)
    assert texts(events) == ["story", "and more"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_steer_sent_while_the_cli_runs_another_stays_in_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    client.say("m1", "story")
    client.result()
    client.completed("hi")
    client.started("s1")
    await events_until_text(adapter, session, "story")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s2")) is True
    client.queued("s2")
    client.say("m2", "on s1")
    client.result()
    client.completed("s1")
    client.started("s2")
    client.say("m3", "on s2")
    client.result()
    client.completed("s2")
    events = await turn_events(adapter, session)
    assert texts(events) == ["on s1", "on s2"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["hi", "s1", "s2"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_identical_steers_are_told_apart_by_their_uuids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="please fix the tests"))
    client.started("please fix the tests")
    for prompt in ("fix", "yes", "yes"):
        assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt=prompt)) is True
    # The prompt's text contains a steer's; only uuids say which is which.
    client.replay("please fix the tests")
    client.started("fix")
    client.started("yes", 0)
    client.say("m1", "first")
    client.completed("fix")
    client.completed("yes", 0)
    client.result()
    client.completed("please fix the tests")
    # One "yes" is still queued in the CLI, which runs it as its next native turn.
    client.started("yes", 1)
    client.say("m2", "second")
    client.result()
    client.completed("yes", 1)
    events = await turn_events(adapter, session)
    assert texts(events) == ["first", "second"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["please fix the tests", "fix", "yes", "yes"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_cli_that_never_reports_the_steer_ended_ends_the_turn_on_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.lifecycle._LIFECYCLE_TIMEOUT", 0.05)
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    client.say("m1", "story")
    client.result()
    client.completed("hi")
    # The steer never starts: the turn ends on the result it has, nothing resent.
    events = await turn_events(adapter, session)
    assert getattr(events[-1], "type", None) == "turn_completed"
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_interrupt_between_native_turns_ends_the_turn_with_its_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    client.queued("s1")
    client.say("m1", "story")
    client.result(cost=0.42, usage={"input_tokens": 10, "output_tokens": 3})
    client.completed("hi")
    await events_until_text(adapter, session, "story")
    # The reader takes whatever is queued without yielding: once the feed is
    # empty, the result is held and only s1 is left running.
    await until(client.feed.empty)
    # The turn waits for the native turn the CLI runs for s1; the user interrupts.
    await adapter.interrupt(session)
    events = await turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert types[-1] == "turn_interrupted"
    assert [
        getattr(e, "cost", None) for e in events if types[events.index(e)] == "cost_updated"
    ] == ["0.42"]
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (10, 3)
    # s1 is left over: its native turn is stopped as it starts, nothing resent.
    client.started("s1")
    await until(lambda: client.interrupts == 2)
    assert client.prompts == ["hi", "s1"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_refused_submit_keeps_the_running_turns_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    client.say("m1", "story")
    await events_until_type(adapter, session, "assistant_message_started")
    await adapter.interrupt(session)
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="again"))
    assert exc.value.code is ErrorCode.INVALID_STATE
    # The refusal kept the interrupt: the running turn's error result ends it
    # as interrupted, not failed.
    client.result(interrupted=True)
    client.cancelled("hi")
    events = await turn_events(adapter, session)
    assert [getattr(e, "type", None) for e in events][-1] == "turn_interrupted"
    assert client.prompts == ["hi"]
    await adapter.close(session)


async def _interrupted_with_a_leftover_steer(
    adapter: ClaudeAdapter, session: HarnessSession, client: ScriptedClaudeClient
) -> None:
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    client.queued("more")
    await adapter.interrupt(session)
    client.result(interrupted=True)
    client.cancelled("hi")
    events = await turn_events(adapter, session)
    assert [getattr(e, "type", None) for e in events][-1] == "turn_interrupted"


@pytest.mark.asyncio
async def test_a_steer_left_by_an_interrupt_runs_in_no_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    # Only the user's interrupt so far: after a result no native turn runs.
    assert client.interrupts == 1
    # The CLI still runs the queued steer; that native turn is no turn's.
    client.started("more")
    await until(lambda: client.interrupts == 2)
    client.replay("more")
    client.say("stray", "stray reply")
    next_turn = uuid4()
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=next_turn, prompt="next"))
    )
    await asyncio.sleep(0.05)
    # The new turn waits for the leftover to end, so nothing of it lands there.
    assert not submit.done()
    client.result(interrupted=True)
    client.cancelled("more")
    await asyncio.wait_for(submit, timeout=2.0)
    client.started("next")
    client.say("m2", "next reply")
    client.result()
    client.completed("next")
    events = await turn_events(adapter, session)
    assert texts(events) == ["next reply"]
    assert all(getattr(e, "turn_id", next_turn) == next_turn for e in events)
    # The user's interrupt, then one as the leftover's native turn started.
    assert client.interrupts == 2
    await adapter.close(session)


@pytest.mark.asyncio
async def test_steers_left_by_an_interrupt_share_one_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s2")) is True
    await adapter.interrupt(session)
    client.result(interrupted=True)
    client.cancelled("hi")
    events = await turn_events(adapter, session)
    assert [getattr(e, "type", None) for e in events][-1] == "turn_interrupted"
    # The CLI runs both leftovers as one native turn.
    client.started("s1")
    client.started("s2")
    client.say("stray", "stray")
    client.result(interrupted=True)
    client.cancelled("s1")
    client.cancelled("s2")
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
    # The user's, then one for the native turn both leftovers started.
    assert client.interrupts == 2
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_steer_the_cli_refuses_is_not_awaited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    client.query_error = ConnectionError("cli gone")
    with pytest.raises(ConnectionError):
        await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more"))
    # The caller re-queues it; the turn ends when its prompt does.
    client.say("m1", "done")
    client.result()
    client.completed("hi")
    events = await turn_events(adapter, session)
    assert getattr(events[-1], "type", None) == "turn_completed"
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_permission_request_outside_a_turn_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, _client = await scripted_session(monkeypatch)
    from claude_agent_sdk import PermissionResultDeny

    # A leftover steer's native turn runs in no turn: its tools never run.
    result = await adapter._can_use_tool("Bash", {"command": "ls"}, None)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(result, PermissionResultDeny)
    assert result.interrupt is True
    yolo = await adapter._can_use_tool_yolo("Bash", {"command": "ls"}, None)  # pyright: ignore[reportPrivateUsage]
    assert isinstance(yolo, PermissionResultDeny)
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_failed_sdk_stream_fails_the_turn_and_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.fail(TimeoutError("sdk read timed out"))
    events = await turn_events(adapter, session)
    assert isinstance(events[-1], TurnFailedPayload)
    assert client.prompts == ["hi"]
    # Even before any lifecycle report, the failed command stays owned.
    await until(lambda: client.interrupts == 1)
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="again"))
    )
    await asyncio.sleep(0.05)
    assert not submit.done() and client.prompts == ["hi"]
    client.started("hi")
    client.say("late", "old reply")
    client.result(interrupted=True)
    client.cancelled("hi")
    await asyncio.wait_for(submit, 2.0)
    client.started("again")
    client.say("m1", "back")
    client.result()
    events = await turn_events(adapter, session)
    assert texts(events) == ["back"]
    await adapter.close(session)


def _result_error(result: str, status: object) -> ResultError:
    data = {"subtype": "success", "is_error": True, "result": result, "api_error_status": status}
    return ResultError(result, data=data, exit_code=1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        # The CLI's last error result, raised by the SDK as the CLI exits on it.
        (_result_error("API Error: 529 Overloaded", 529), "provider_overloaded"),
        (_result_error("API Error: Repeated 529 Overloaded errors", None), "provider_overloaded"),
        (
            _result_error("There's an issue with the selected model (claude-x).", 404),
            "model_unavailable",
        ),
        (_result_error("API Error: 400 bad request", 400), "provider_error"),
        # Any other exception's text is the adapter's own, not the provider's.
        (ConnectionError("The server is overloaded"), "provider_error"),
    ],
)
async def test_a_failed_sdk_stream_names_what_the_provider_turned_away(
    failure: Exception, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))

    client.fail(failure)
    events = await turn_events(adapter, session)

    failed = events[-1]
    assert isinstance(failed, TurnFailedPayload)
    assert (failed.error_code, failed.message) == (expected, str(failure))
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_submit_waiting_for_a_drain_is_refused_when_the_session_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_types.errors import DomainError

    adapter, session, client = await scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
    )
    await asyncio.sleep(0.05)
    assert not submit.done()
    await adapter.close(session)
    with pytest.raises(DomainError):
        await asyncio.wait_for(submit, timeout=2.0)
    assert client.prompts == ["hi", "more"]


@pytest.mark.asyncio
async def test_an_interrupt_while_a_submit_waits_for_a_drain_interrupts_the_new_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    next_turn = uuid4()
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=next_turn, prompt="next"))
    )
    await asyncio.sleep(0.05)
    await adapter.interrupt(session)
    # The leftover native turn ends; the new turn never reaches the CLI.
    client.started("more")
    client.result(interrupted=True)
    client.cancelled("more")
    await asyncio.wait_for(submit, timeout=2.0)
    events = await turn_events(adapter, session)
    assert [(getattr(e, "type", None), getattr(e, "turn_id", None)) for e in events][-1] == (
        "turn_interrupted",
        next_turn,
    )
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_drain_deadline_retires_the_session_before_late_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.lifecycle._LEFTOVER_TIMEOUT", 0.05)
    adapter, session, client = await scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    # A deadline cannot admit another turn onto this unsafe native session.
    with pytest.raises(DomainError, match="leftover"):
        await asyncio.wait_for(
            adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next")), timeout=2.0
        )
    assert client.disconnected
    client.started("more")
    client.say("late", "wrong turn")
    client.result(interrupted=True)
    client.completed("more")
    with pytest.raises(DomainError, match="closed"):
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="later"))
    assert client.prompts == ["hi", "more"]
    assert adapter._reader_task is None
    assert not adapter._lifecycle.active
    while not adapter._event_q.empty():
        assert adapter._event_q.get_nowait() is None
    await adapter.close(session)


@pytest.mark.asyncio
async def test_close_settles_a_blocked_background_interrupt_before_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    stopping = asyncio.Event()
    cancelled = asyncio.Event()
    disconnected = asyncio.Event()

    async def interrupt() -> None:
        stopping.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def disconnect() -> None:
        assert cancelled.is_set()
        disconnected.set()

    monkeypatch.setattr(client, "interrupt", interrupt)
    monkeypatch.setattr(client, "disconnect", disconnect)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.started("hi")
    client.fail(ConnectionError("stream failed"))
    await asyncio.wait_for(stopping.wait(), 2.0)
    await turn_events(adapter, session)
    tasks = tuple(adapter._interrupt_tasks)
    assert tasks and any(not task.done() for task in tasks)
    await adapter.close(session)
    assert cancelled.is_set() and disconnected.is_set()
    assert all(task.done() for task in tasks)
    assert not adapter._interrupt_tasks


@pytest.mark.asyncio
async def test_close_during_a_public_interrupt_answers_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Its caller was never cancelled, so close must not raise CancelledError there."""
    adapter, session, client = await scripted_session(monkeypatch)
    entered = asyncio.Event()

    async def interrupt() -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "interrupt", interrupt)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    stopping = asyncio.create_task(adapter.interrupt(session))
    await asyncio.wait_for(entered.wait(), 2.0)
    await adapter.close(session)
    await asyncio.wait_for(stopping, 2.0)
    assert client.disconnected
    assert not adapter._interrupt_tasks


@pytest.mark.asyncio
async def test_a_cancelled_interrupt_caller_is_still_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    entered = asyncio.Event()

    async def interrupt() -> None:
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(client, "interrupt", interrupt)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    stopping = asyncio.create_task(adapter.interrupt(session))
    await asyncio.wait_for(entered.wait(), 2.0)
    stopping.cancel()
    with pytest.raises(asyncio.CancelledError):
        await stopping
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_delayed_stop_settles_before_the_next_prompt_is_admitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    stopping = asyncio.Event()
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def interrupt() -> None:
        stopping.set()
        await release.wait()
        assert client.prompts == ["hi"]
        stopped.set()

    monkeypatch.setattr(client, "interrupt", interrupt)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.started("hi")
    client.fail(ConnectionError("stream failed"))
    await asyncio.wait_for(stopping.wait(), 2.0)
    await turn_events(adapter, session)
    client.result(interrupted=True)
    client.cancelled("hi")
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
    )
    await asyncio.sleep(0.05)
    assert not submit.done() and client.prompts == ["hi"]
    release.set()
    await asyncio.wait_for(submit, 2.0)
    assert stopped.is_set() and client.prompts == ["hi", "next"]
    client.started("next")
    client.say("m2", "safe")
    client.result()
    assert texts(await turn_events(adapter, session)) == ["safe"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_rejected_prompt_clears_membership_and_held_timer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    client.query_error = ConnectionError("not sent")
    with pytest.raises(ConnectionError):
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    assert not adapter._lifecycle.active
    assert client.interrupts == 0
    client.query_error = None
    # Nothing was left to drain: the next prompt goes out at once.
    await asyncio.wait_for(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next")), timeout=1.0
    )
    assert client.prompts == ["next"]
    client.started("next")
    client.result()
    client.completed("next")
    assert getattr((await turn_events(adapter, session))[-1], "type", None) == "turn_completed"
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("steer", [False, True])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_an_uncertain_send_stays_owned_until_native_completion(
    monkeypatch: pytest.MonkeyPatch, steer: bool, cancelled: bool
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    if steer:
        await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
        client.started("hi")
    client.query_error_after_send = (
        asyncio.CancelledError() if cancelled else ConnectionError("possibly sent")
    )
    with pytest.raises(asyncio.CancelledError if cancelled else ConnectionError):
        if steer:
            await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="uncertain"))
        else:
            await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="uncertain"))
    client.query_error_after_send = None
    if steer:
        client.result(interrupted=True)
        client.completed("hi")
        await turn_events(adapter, session)
    else:
        await until(lambda: client.interrupts == 1)
    submit = asyncio.create_task(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
    )
    await asyncio.sleep(0.05)
    assert not submit.done() and "next" not in client.prompts
    client.started("uncertain")
    client.say("late", "old reply")
    client.result(interrupted=True)
    client.cancelled("uncertain")
    await asyncio.wait_for(submit, 2.0)
    client.started("next")
    client.say("new", "safe reply")
    client.result()
    client.completed("next")
    assert texts(await turn_events(adapter, session)) == ["safe reply"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_stale_cancel_after_a_stream_failure_leaves_the_next_turn_uninterrupted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    failed = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=failed, prompt="hi"))
    client.started("hi")
    approval = asyncio.create_task(
        adapter._can_use_tool("Bash", {"command": "ls"}, SimpleNamespace(tool_use_id="tool-1"))
    )
    request = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(request, HarnessInteractionRequest)
    # The stream fails with the approval still pending: nothing resolves it.
    client.fail(ConnectionError("stream failed"))
    assert getattr((await turn_events(adapter, session))[-1], "type", None) == "turn_failed"
    client.result(interrupted=True)
    client.cancelled("hi")
    following = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=following, prompt="next"))
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=request.payload.interaction_id, decision=ApprovalDecision.CANCEL
        ),
    )
    await asyncio.wait_for(approval, timeout=1.0)
    client.started("next")
    client.say("m2", "safe")
    client.result()
    client.completed("next")
    events = await turn_events(adapter, session)
    assert texts(events) == ["safe"]
    assert (getattr(events[-1], "type", None), getattr(events[-1], "turn_id", None)) == (
        "turn_completed",
        following,
    )
    await adapter.close(session)


_NOTIFICATION = {"kind": "task-notification"}


@pytest.mark.asyncio
async def test_a_native_turn_the_cli_injects_before_the_prompt_ends_no_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resumed after its process died, the CLI notifies of the background tasks
    it left unfinished in a native turn of its own, at times before it reports
    the turn's prompt queued; that native turn's result ended the turn
    (Agentbahn runs 36 and 269)."""
    adapter, session, client = await scripted_session(monkeypatch)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.system("task_notification")
    client.system("init")
    client.result(usage={"input_tokens": 0, "output_tokens": 0}, origin=_NOTIFICATION)
    client.queued("hi")
    client.started("hi")
    client.say("m1", "pong")
    client.result(usage={"input_tokens": 5, "output_tokens": 2})
    client.completed("hi")
    events = await turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert texts(events) == ["pong"]
    assert types.count("turn_completed") == 1
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (5, 2)
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_injected_native_turn_during_a_turn_stays_in_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.queued("hi")
    client.say("m1", "noted")
    client.result(usage={"input_tokens": 4, "output_tokens": 1}, origin=_NOTIFICATION)
    client.started("hi")
    client.say("m2", "pong")
    client.result(usage={"input_tokens": 6, "output_tokens": 2})
    client.completed("hi")
    events = await turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert texts(events) == ["noted", "pong"]
    assert types.count("turn_completed") == 1
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (10, 3)
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_prompt_answered_in_an_injected_native_turn_ends_on_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The frames CLI 2.1.358 sends when it hands the prompt over after a tool
    result of a native turn a notification started."""
    adapter, session, client = await scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.queued("hi")
    client.started("hi")
    client.say("m1", "answers both")
    client.completed("hi")
    client.result(usage={"input_tokens": 4, "output_tokens": 1}, origin=_NOTIFICATION)
    events = await turn_events(adapter, session)
    assert texts(events) == ["answers both"]
    assert (getattr(events[-1], "type", None), getattr(events[-1], "turn_id", None)) == (
        "turn_completed",
        turn_id,
    )
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (4, 1)
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_injected_native_turn_between_turns_belongs_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await scripted_session(monkeypatch)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.queued("hi")
    client.started("hi")
    client.say("m1", "pong")
    client.result()
    client.completed("hi")
    await turn_events(adapter, session)
    client.say("m2", "late notice")
    client.result(origin=_NOTIFICATION)
    await until(client.feed.empty)
    await asyncio.sleep(0.01)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="again"))
    client.queued("again")
    client.started("again")
    client.say("m3", "pong again")
    client.result()
    client.completed("again")
    events = await turn_events(adapter, session)
    assert texts(events) == ["pong again"]
    await adapter.close(session)
