"""Claude adapter unit tests with a fake SDK client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    SystemMessage,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)
from claude_agent_sdk._internal.message_parser import parse_message
from tth_types.adapter import (
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import HarnessKind, ToolOutcome
from tth_types.events import (
    ToolCompletedPayload,
    ToolStartedPayload,
    TurnFailedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
    LaunchSnapshot,
)

from tth_claude.harness.adapter import ClaudeAdapter
from tth_claude.harness.normalizer import ClaudeNormalizer


def _option_get(options: object, key: str) -> object | None:
    getter = getattr(options, "get", None)
    if callable(getter):
        value = getter(key)
        return value if value is not None else None
    return getattr(options, key, None)


@dataclass
class FakeClaudeClient:
    """Streams the CLI's messages for a session; answers each user message itself.

    Each message the adapter sends gets the CLI's lifecycle reports around a
    reply (``responses``, else "pong"). Canned ``responses`` end the stream
    after them, as a CLI that exits would.
    """

    options: object
    session_id: str = ""
    prompts: list[str] = field(default_factory=list[str])
    interrupted: bool = False
    disconnected: bool = False
    responses: list[dict[str, object]] | None = None
    models: list[str | None] = field(default_factory=list[str | None])
    # The user messages the adapter sent, and an error a send raises.
    streamed: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    query_error: BaseException | None = None
    feed: asyncio.Queue[dict[str, object] | None] = field(
        default_factory=asyncio.Queue[dict[str, object] | None]
    )
    auto_reply: bool = True

    def __post_init__(self) -> None:
        resume = _option_get(self.options, "resume")
        session_id = _option_get(self.options, "session_id")
        if isinstance(session_id, str) and session_id:
            self.session_id = session_id
        elif isinstance(resume, str) and resume:
            self.session_id = resume
        elif not self.session_id:
            self.session_id = f"claude-{uuid4()}"

    async def connect(self, prompt: object | None = None) -> None:
        del prompt

    async def disconnect(self) -> None:
        self.disconnected = True

    async def query(
        self, prompt: str | AsyncIterator[dict[str, object]], session_id: str = "default"
    ) -> None:
        del session_id
        assert not isinstance(prompt, str), "the adapter sends user messages with a uuid"
        async for message in prompt:
            self.streamed.append(message)
            inner = cast(dict[str, object], message["message"])
            self.prompts.append(cast(str, inner["content"]))
            if self.query_error is not None:
                raise self.query_error
            if self.auto_reply:
                self._reply(str(message["uuid"]))

    def _reply(self, command: str) -> None:
        self.lifecycle(command, "queued")
        self.lifecycle(command, "started")
        if self.responses is not None:
            for response in self.responses:
                self.feed.put_nowait(response)
            self.feed.put_nowait(None)
            return
        self.feed.put_nowait(
            {
                "type": "assistant",
                "content": [{"type": "text", "text": "pong"}],
                "model": "claude",
                "session_id": self.session_id,
            }
        )
        self.feed.put_nowait(
            {
                "type": "result",
                "subtype": "success",
                "session_id": self.session_id,
                "is_error": False,
                "stop_reason": "end_turn",
            }
        )
        self.lifecycle(command, "completed")

    def lifecycle(self, command: str, state: str) -> None:
        self.feed.put_nowait({"type": "command_lifecycle", "command_uuid": command, "state": state})

    def receive_messages(self) -> AsyncIterator[dict[str, object]]:
        async def _gen() -> AsyncIterator[dict[str, object]]:
            while True:
                message = await self.feed.get()
                if message is None:
                    return
                error = message.get("raise")
                if isinstance(error, BaseException):
                    raise error
                yield message

        return _gen()

    async def interrupt(self) -> None:
        self.interrupted = True

    async def set_model(self, model: str | None = None) -> None:
        self.models.append(model)


def _config() -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/tmp",
        effort="medium",
    )


def _launch() -> LaunchSnapshot:
    return LaunchSnapshot(
        harness_version="0.2.176+cli-2.1.316",
        working_directory="/tmp",
        adapter_version="2026.8.1",
        capabilities=HarnessCapabilities(kind=HarnessKind.CLAUDE, version="0.2.176+cli-2.1.316"),
    )


@dataclass
class ScriptedClaudeClient(FakeClaudeClient):
    """Streams only what a test feeds it, the way the CLI streams a session."""

    auto_reply: bool = False
    interrupts: int = 0

    async def interrupt(self) -> None:
        self.interrupted = True
        self.interrupts += 1

    def command(self, text: str, nth: int = 0) -> str:
        """The uuid the adapter sent the ``nth`` user message ``text`` with."""
        sent = [
            str(m["uuid"])
            for m in self.streamed
            if cast(dict[str, object], m["message"])["content"] == text
        ]
        return sent[nth]

    def queued(self, text: str, nth: int = 0) -> None:
        self.lifecycle(self.command(text, nth), "queued")

    def started(self, text: str, nth: int = 0) -> None:
        self.lifecycle(self.command(text, nth), "started")

    def completed(self, text: str, nth: int = 0) -> None:
        self.lifecycle(self.command(text, nth), "completed")

    def cancelled(self, text: str, nth: int = 0) -> None:
        self.lifecycle(self.command(text, nth), "cancelled")

    def fail(self, error: BaseException) -> None:
        """The SDK stream raises ``error`` where the next message would come."""
        self.feed.put_nowait({"raise": error})

    def system(self, subtype: str = "status") -> None:
        self.feed.put_nowait({"type": "system", "subtype": subtype, "data": {}})

    def say(self, message_id: str, text: str) -> None:
        self.feed.put_nowait(
            {
                "type": "assistant",
                "content": [{"type": "text", "text": text}],
                "model": "claude",
                "session_id": self.session_id,
                "message_id": message_id,
            }
        )

    def replay(self, text: str) -> None:
        """The CLI's echo of a user message it hands to the model."""
        self.feed.put_nowait({"type": "user", "content": text, "session_id": self.session_id})

    def result(
        self,
        *,
        interrupted: bool = False,
        cost: float | None = None,
        usage: dict[str, int] | None = None,
    ) -> None:
        self.feed.put_nowait(
            {
                "type": "result",
                "subtype": "error_during_execution" if interrupted else "success",
                "session_id": self.session_id,
                "is_error": interrupted,
                "stop_reason": "tool_use" if interrupted else "end_turn",
                "total_cost_usd": cost,
                "usage": usage,
            }
        )


async def _scripted_session(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClaudeAdapter, HarnessSession, ScriptedClaudeClient]:
    async def fake_probe(config: HarnessConfiguration):
        from tth_claude.harness.compatibility import match_release

        release = match_release(
            sdk_version="0.2.176",
            cli_version="2.1.316",
            cli_source="bundled",
            platform="linux",
        )
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", fake_probe)
    clients: list[ScriptedClaudeClient] = []

    def factory(options: object) -> ScriptedClaudeClient:
        client = ScriptedClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    return adapter, session, clients[0]


async def _turn_events(adapter: ClaudeAdapter, session: HarnessSession) -> list[object]:
    async def _drain() -> list[object]:
        out: list[object] = []
        async for item in adapter.events(session):
            out.append(item)
            if getattr(item, "type", None) in {"turn_completed", "turn_interrupted", "turn_failed"}:
                return out
        return out

    return await asyncio.wait_for(_drain(), timeout=2.0)


async def _events_until_text(adapter: ClaudeAdapter, session: HarnessSession, text: str) -> None:
    """Read the turn's events until the message ``text`` completes."""

    async def _read() -> None:
        async for item in adapter.events(session):
            if getattr(item, "type", None) == "assistant_message_completed" and (
                getattr(item, "text", None) == text
            ):
                return

    await asyncio.wait_for(_read(), timeout=2.0)


async def _events_until_type(adapter: ClaudeAdapter, session: HarnessSession, kind: str) -> None:
    """Read the turn's events until one of type ``kind``."""

    async def _read() -> None:
        async for item in adapter.events(session):
            if getattr(item, "type", None) == kind:
                return

    await asyncio.wait_for(_read(), timeout=2.0)


async def _until(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def _texts(events: list[object]) -> list[str]:
    return [
        str(getattr(e, "text", ""))
        for e in events
        if getattr(e, "type", None) == "assistant_message_completed"
    ]


@pytest.mark.asyncio
async def test_a_steer_goes_to_the_cli_as_a_user_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    # The turn follows the CLI's lifecycle reports, which need no echoes.
    assert not _option_get(client.options, "extra_args")
    hooks = cast(dict[str, object], _option_get(client.options, "hooks") or {})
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
    # Handed over after a tool result (CLI 2.1.316's order): one native turn.
    client.queued("more")
    client.started("more")
    client.say("m1", "did both")
    client.completed("more")
    client.result()
    client.completed("hi")
    events = await _turn_events(adapter, session)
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
    adapter, session, client = await _scripted_session(monkeypatch)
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
    events = await _turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert _texts(events) == ["story", "and more"]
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
    monkeypatch.setattr("tth_claude.harness.adapter._LIFECYCLE_TIMEOUT", 0.05)
    adapter, session, client = await _scripted_session(monkeypatch)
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
    events = await _turn_events(adapter, session)
    assert _texts(events) == ["story", "and more"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_steer_sent_while_the_cli_runs_another_stays_in_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    client.say("m1", "story")
    client.result()
    client.completed("hi")
    client.started("s1")
    await _events_until_text(adapter, session, "story")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s2")) is True
    client.queued("s2")
    client.say("m2", "on s1")
    client.result()
    client.completed("s1")
    client.started("s2")
    client.say("m3", "on s2")
    client.result()
    client.completed("s2")
    events = await _turn_events(adapter, session)
    assert _texts(events) == ["on s1", "on s2"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["hi", "s1", "s2"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_identical_steers_are_told_apart_by_their_uuids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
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
    events = await _turn_events(adapter, session)
    assert _texts(events) == ["first", "second"]
    assert [getattr(e, "type", None) for e in events].count("turn_completed") == 1
    assert client.prompts == ["please fix the tests", "fix", "yes", "yes"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_cli_that_never_reports_the_steer_ended_ends_the_turn_on_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.adapter._LIFECYCLE_TIMEOUT", 0.05)
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="more")) is True
    client.say("m1", "story")
    client.result()
    client.completed("hi")
    # The steer never starts: the turn ends on the result it has, nothing resent.
    events = await _turn_events(adapter, session)
    assert getattr(events[-1], "type", None) == "turn_completed"
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_cli_that_reports_no_lifecycle_ends_each_turn_on_its_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    client.say("m1", "pong")
    client.result()
    events = await _turn_events(adapter, session)
    assert getattr(events[-1], "type", None) == "turn_completed"
    await adapter.close(session)


@pytest.mark.asyncio
async def test_an_interrupt_between_native_turns_ends_the_turn_with_its_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    client.queued("s1")
    client.say("m1", "story")
    client.result(cost=0.42, usage={"input_tokens": 10, "output_tokens": 3})
    client.completed("hi")
    await _events_until_text(adapter, session, "story")
    await _until(
        lambda: adapter._held is not None and not adapter._turn_commands - {client.command("s1")}
    )  # pyright: ignore[reportPrivateUsage]
    # The turn waits for the native turn the CLI runs for s1; the user interrupts.
    await adapter.interrupt(session)
    events = await _turn_events(adapter, session)
    types = [getattr(e, "type", None) for e in events]
    assert types[-1] == "turn_interrupted"
    assert [
        getattr(e, "cost", None) for e in events if types[events.index(e)] == "cost_updated"
    ] == ["0.42"]
    usage = [e for e in events if isinstance(e, UsageUpdatedPayload)][-1]
    assert (usage.input_tokens, usage.output_tokens) == (10, 3)
    # s1 is left over: its native turn is stopped as it starts, nothing resent.
    client.started("s1")
    await _until(lambda: client.interrupts == 2)
    assert client.prompts == ["hi", "s1"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_refused_submit_keeps_the_running_turns_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    client.say("m1", "story")
    await _events_until_type(adapter, session, "assistant_message_started")
    await adapter.interrupt(session)
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    with pytest.raises(DomainError) as exc:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="again"))
    assert exc.value.code is ErrorCode.INVALID_STATE
    assert adapter._interrupted.is_set()  # pyright: ignore[reportPrivateUsage]
    client.result(interrupted=True)
    client.cancelled("hi")
    events = await _turn_events(adapter, session)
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
    events = await _turn_events(adapter, session)
    assert [getattr(e, "type", None) for e in events][-1] == "turn_interrupted"


@pytest.mark.asyncio
async def test_a_steer_left_by_an_interrupt_runs_in_no_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    # Only the user's interrupt so far: after a result no native turn runs.
    assert client.interrupts == 1
    # The CLI still runs the queued steer; that native turn is no turn's.
    client.started("more")
    await _until(lambda: client.interrupts == 2)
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
    events = await _turn_events(adapter, session)
    assert _texts(events) == ["next reply"]
    assert all(getattr(e, "turn_id", next_turn) == next_turn for e in events)
    # The user's interrupt, then one as the leftover's native turn started.
    assert client.interrupts == 2
    await adapter.close(session)


@pytest.mark.asyncio
async def test_steers_left_by_an_interrupt_share_one_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.started("hi")
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s1")) is True
    assert await adapter.steer(session, SteerRequest(turn_id=turn_id, prompt="s2")) is True
    await adapter.interrupt(session)
    client.result(interrupted=True)
    client.cancelled("hi")
    events = await _turn_events(adapter, session)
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
    adapter, session, client = await _scripted_session(monkeypatch)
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
    events = await _turn_events(adapter, session)
    assert getattr(events[-1], "type", None) == "turn_completed"
    await adapter.close(session)


@pytest.mark.asyncio
async def test_the_sdk_clients_raw_stream_keeps_the_lifecycle_reports() -> None:
    """The SDK client's parser drops ``command_lifecycle``; the adapter reads around it.

    The frames are CLI 2.1.316's, as a probe of it streamed them.
    """
    from claude_agent_sdk import ClaudeSDKClient, ResultMessage
    from claude_agent_sdk import UserMessage as SdkUserMessage

    command = str(uuid4())
    frames: list[dict[str, object]] = [
        {"type": "command_lifecycle", "command_uuid": command, "state": "started", "uuid": "u1"},
        {"type": "system", "subtype": "init", "session_id": "s1", "uuid": "u2"},
        {
            "type": "user",
            "message": {"role": "user", "content": "hi"},
            "uuid": command,
            "isReplay": True,
            "session_id": "s1",
            "parent_tool_use_id": None,
        },
        {"type": "some_future_frame", "uuid": "u3"},
        {
            "type": "result",
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 1,
            "session_id": "s1",
            "uuid": "u4",
        },
        {"type": "command_lifecycle", "command_uuid": command, "state": "completed", "uuid": "u5"},
    ]

    class _Query:
        async def receive_messages(self) -> AsyncIterator[dict[str, object]]:
            for frame in frames:
                yield frame

    client = ClaudeSDKClient.__new__(ClaudeSDKClient)
    client._query = cast(object, _Query())  # pyright: ignore[reportAttributeAccessIssue, reportPrivateUsage]
    adapter = ClaudeAdapter()
    adapter._client = client  # pyright: ignore[reportPrivateUsage]
    out = [m async for m in adapter._native_messages()]  # pyright: ignore[reportPrivateUsage]
    assert [type(m).__name__ for m in out] == [
        "dict",
        "SystemMessage",
        "UserMessage",
        "ResultMessage",
        "dict",
    ]
    assert cast(dict[str, object], out[0])["state"] == "started"
    assert isinstance(out[2], SdkUserMessage) and out[2].uuid == command
    assert isinstance(out[3], ResultMessage)


def test_a_conversation_reset_fails_the_session_plainly() -> None:
    from claude_agent_sdk import ConversationResetMessage
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    reset = ConversationResetMessage(new_conversation_id="c2", uuid="u1", session_id="s1")
    with pytest.raises(DomainError) as exc:
        ClaudeAdapter()._coerce_message(reset)  # pyright: ignore[reportPrivateUsage]
    assert exc.value.code is ErrorCode.PROTOCOL_ERROR
    assert "reset" in exc.value.message


@pytest.mark.asyncio
async def test_a_permission_request_outside_a_turn_is_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, _client = await _scripted_session(monkeypatch)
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
    adapter, session, client = await _scripted_session(monkeypatch)
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))
    client.fail(TimeoutError("sdk read timed out"))
    events = await _turn_events(adapter, session)
    assert isinstance(events[-1], TurnFailedPayload)
    assert client.prompts == ["hi"]
    # The reader reads on: the next turn streams.
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="again"))
    client.say("m1", "back")
    client.result()
    events = await _turn_events(adapter, session)
    assert _texts(events) == ["back"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_submit_waiting_for_a_drain_is_refused_when_the_session_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tth_types.errors import DomainError

    adapter, session, client = await _scripted_session(monkeypatch)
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
    adapter, session, client = await _scripted_session(monkeypatch)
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
    events = await _turn_events(adapter, session)
    assert [(getattr(e, "type", None), getattr(e, "turn_id", None)) for e in events][-1] == (
        "turn_interrupted",
        next_turn,
    )
    assert client.prompts == ["hi", "more"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_a_drain_the_cli_never_reports_ends_after_a_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.adapter._LEFTOVER_TIMEOUT", 0.05)
    adapter, session, client = await _scripted_session(monkeypatch)
    await _interrupted_with_a_leftover_steer(adapter, session, client)
    # The CLI never reports the leftover: the next turn starts after the bound.
    await asyncio.wait_for(
        adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next")), timeout=2.0
    )
    assert client.prompts == ["hi", "more", "next"]
    await adapter.close(session)


@pytest.mark.asyncio
async def test_turn_model_override_switches_and_restores_the_configured_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", _claude_release_probe)
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = _config().model_copy(update={"model": "sonnet"})
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(config)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=_launch(),
        )
    )

    async def turn(model: str | None) -> None:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi", model=model))
        async for item in adapter.events(session):
            if getattr(item, "type", None) == "turn_completed":
                return

    await asyncio.wait_for(turn("opus"), timeout=2.0)
    await asyncio.wait_for(turn("opus"), timeout=2.0)
    await asyncio.wait_for(turn(None), timeout=2.0)
    await asyncio.wait_for(turn(None), timeout=2.0)

    assert clients[0].models == ["opus", "sonnet"]
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("responses", "error_code"),
    [
        ([], "protocol_error"),
        ([{"type": "future_message"}], "unsupported_native_event"),
    ],
)
async def test_response_protocol_error_fails_turn_and_ends_stream(
    responses: list[dict[str, object]],
    error_code: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_probe(config: HarnessConfiguration):
        from tth_claude.harness.compatibility import match_release

        release = match_release(
            sdk_version="0.2.176",
            cli_version="2.1.316",
            cli_source="bundled",
            platform="linux",
        )
        return release.to_harness_capabilities(), release

    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", fake_probe)

    def factory(options: object) -> FakeClaudeClient:
        return FakeClaudeClient(options=options, responses=responses)

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    turn_id = uuid4()
    await adapter.submit(session, TurnRequest(turn_id=turn_id, prompt="hi"))

    async def _drain() -> list[object]:
        return [item async for item in adapter.events(session)]

    events = await asyncio.wait_for(_drain(), timeout=2.0)
    failed = next(event for event in events if isinstance(event, TurnFailedPayload))
    assert failed.turn_id == turn_id
    assert failed.error_code == error_code
    await adapter.close(session)


@pytest.mark.parametrize("is_error", [False, True])
def test_sdk_user_tool_result_completes_started_tool_with_utf8_tail(is_error: bool) -> None:
    adapter = ClaudeAdapter()
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)
    start = adapter._coerce_message(
        AssistantMessage(
            content=[ToolUseBlock(id="tool-1", name="shell", input={})], model="claude"
        )
    )
    assert start is not None
    started = next(
        event for event in normalizer.on_message(start) if isinstance(event, ToolStartedPayload)
    )
    result = adapter._coerce_message(
        UserMessage(
            content=[
                ToolResultBlock(
                    tool_use_id="tool-1",
                    content="old-output" * 300 + "é" * 1024,
                    is_error=is_error,
                )
            ],
        )
    )
    assert result is not None
    events = normalizer.on_message(result)
    completed = next(event for event in events if isinstance(event, ToolCompletedPayload))
    assert completed.tool_id == started.tool_id
    assert completed.turn_id == turn_id
    assert completed.tool_name == "shell"
    assert completed.outcome is (ToolOutcome.FAILURE if is_error else ToolOutcome.SUCCESS)
    assert len(completed.output_tail.encode("utf-8")) <= 2048
    assert completed.output_tail == "é" * 1024


@pytest.mark.asyncio
async def test_can_use_tool_and_answer_interaction() -> None:
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import ApprovalDecision, ErrorCode
    from tth_types.errors import DomainError
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._closed = False
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())

    task = asyncio.create_task(
        adapter._can_use_tool(
            "Bash",
            {"command": "ls"},
            SimpleNamespace(tool_use_id="tool-9"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    interaction_id = event.payload.interaction_id
    await adapter.answer_interaction(
        session,
        InteractionAnswer(interaction_id=interaction_id, decision=ApprovalDecision.ALLOW_ONCE),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    if isinstance(result, dict):
        assert result.get("behavior") == "allow"
    else:
        assert type(result).__name__ == "PermissionResultAllow"

    with pytest.raises(DomainError) as exc:
        await adapter.answer_interaction(
            session,
            InteractionAnswer(interaction_id=uuid4(), decision=ApprovalDecision.DENY),
        )
    assert exc.value.code is ErrorCode.INVALID_STATE


@pytest.mark.asyncio
async def test_close_cancels_pending_and_disconnect_branches() -> None:
    from tth_types.adapter import HarnessSession
    from tth_types.enums import ApprovalDecision
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._closed = False
    interaction_id = uuid4()
    future: asyncio.Future[InteractionAnswer] = asyncio.get_running_loop().create_future()
    adapter._pending_interactions[interaction_id] = future

    async def disconnect() -> None:
        return None

    adapter._client = SimpleNamespace(disconnect=disconnect)  # type: ignore[assignment]
    await adapter.close(session)
    assert future.done()
    assert future.result().decision is ApprovalDecision.CANCEL
    assert future.result().interaction_id == interaction_id
    await adapter.close(session)

    # __aexit__ close path
    adapter2 = ClaudeAdapter()
    adapter2._session = session
    adapter2._closed = False
    exited: list[object] = []

    async def aexit(*_a: object) -> None:
        exited.append(True)

    adapter2._client = SimpleNamespace(__aexit__=aexit)  # type: ignore[assignment]
    await adapter2.close(session)
    assert exited


def test_coerce_message_branches() -> None:
    from tth_types.enums import ErrorCode
    from tth_types.errors import DomainError

    adapter = ClaudeAdapter()

    assert adapter._coerce_message({"type": "assistant", "content": []}) == {
        "type": "assistant",
        "content": [],
    }

    class _Dump:
        def model_dump(self) -> dict[str, object]:
            return {"type": "result", "subtype": "success"}

    coerced = adapter._coerce_message(_Dump())
    assert coerced is not None
    assert coerced["type"] == "result"

    class TextBlock:
        text = "hi"

    class ToolUseBlock:
        id = "t1"
        name = "Bash"
        input = {"x": 1}

    class ThinkingBlock:
        thinking = "hmm"

    class ToolResultBlock:
        tool_use_id = "t1"
        content = "ok"
        is_error = False

    class AssistantMessage:
        content = [TextBlock(), ThinkingBlock(), ToolUseBlock(), ToolResultBlock()]
        model = "claude"
        session_id = "s1"
        message_id = "m1"

    coerced = adapter._coerce_message(AssistantMessage())
    assert coerced is not None
    assert coerced["type"] == "assistant"
    assert coerced["content"][0] == {"type": "text", "text": "hi"}
    assert coerced["content"][2]["type"] == "tool_use"

    class ResultMessage:
        subtype = "success"
        session_id = "s1"
        is_error = False
        duration_ms = 10
        duration_api_ms = 5
        num_turns = 1
        stop_reason = "end_turn"
        total_cost_usd = 0.1
        usage: None = None
        model_usage = {"claude": {"inputTokens": 3, "outputTokens": 1}}
        result = "done"
        errors: None = None

    result_msg = adapter._coerce_message(ResultMessage())
    assert result_msg is not None
    assert result_msg["type"] == "result"
    assert result_msg["total_cost_usd"] == 0.1
    assert result_msg["model_usage"] == {"claude": {"inputTokens": 3, "outputTokens": 1}}

    system_msg = adapter._coerce_message(SystemMessage(subtype="init", data={"a": 1}))
    assert system_msg is not None
    assert system_msg["subtype"] == "init"

    class RateLimitEvent:
        pass

    assert adapter._coerce_message(RateLimitEvent()) is None

    class Unknown:
        pass

    with pytest.raises(DomainError) as exc:
        adapter._coerce_message(Unknown())
    assert exc.value.code is ErrorCode.UNSUPPORTED_NATIVE_EVENT


@pytest.mark.parametrize("subtype", ["task_started", "task_progress", "task_notification"])
def test_sdk_task_messages_preserve_active_turn(subtype: str) -> None:
    raw = {
        "type": "system",
        "subtype": subtype,
        "task_id": "task-1",
        "description": "Inspect the project",
        "uuid": str(uuid4()),
        "session_id": "session-1",
        "tool_use_id": "tool-1",
        "usage": {"total_tokens": 20, "tool_uses": 1, "duration_ms": 100},
        "status": "completed",
        "output_file": "/tmp/task-1.output",
        "summary": "Inspection complete",
    }
    message = parse_message(raw)
    adapter = ClaudeAdapter()
    normalizer = ClaudeNormalizer()
    normalizer.set_session("session-1")
    turn_id = uuid4()
    normalizer.begin_turn(turn_id)

    coerced = adapter._coerce_message(message)
    assert coerced is not None
    assert coerced == {"type": "system", "subtype": subtype, "data": raw}
    assert normalizer.on_message(coerced) == []
    events = normalizer.on_message(
        {"type": "result", "subtype": "success", "session_id": "session-1"}
    )
    assert any(event.type == "turn_completed" and event.turn_id == turn_id for event in events)


async def _claude_release_probe(config: HarnessConfiguration):
    del config
    from tth_claude.harness.compatibility import match_release

    release = match_release(
        sdk_version="0.2.176",
        cli_version="2.1.316",
        cli_source="bundled",
        platform="linux",
    )
    return release.to_harness_capabilities(), release


@pytest.mark.asyncio
async def test_yolo_keeps_structured_question_callback_on_create_and_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    yolo = HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/tmp", yolo=True)
    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(yolo)
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "permission_mode") == "bypassPermissions"
    assert _option_get(clients[0].options, "can_use_tool") is not None
    yolo_hooks = _option_get(clients[0].options, "hooks")
    assert isinstance(yolo_hooks, dict)
    # Yolo's tools never reach can_use_tool: the hook sees every one of them,
    # so it can deny those of a native turn that runs in no turn.
    assert [matcher.matcher for matcher in yolo_hooks["PreToolUse"]] == [None]
    hook = yolo_hooks["PreToolUse"][0].hooks[0]
    write = {"tool_name": "Write", "tool_input": {"file_path": "/tmp/a", "content": "x"}}
    outside = await hook(write, "tool-1", None)
    assert outside["hookSpecificOutput"]["permissionDecision"] == "deny"
    adapter._normalizer.begin_turn(uuid4())  # pyright: ignore[reportPrivateUsage]
    inside = await hook(write, "tool-2", None)
    assert inside == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    await adapter.close(session)

    resume_adapter = ClaudeAdapter(client_factory=factory)
    await resume_adapter.probe(yolo)
    resumed = await resume_adapter.resume(
        ResumeSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=yolo,
            native_session_id="claude-resume",
            launch=_launch(),
        )
    )
    assert _option_get(clients[1].options, "permission_mode") == "bypassPermissions"
    assert _option_get(clients[1].options, "can_use_tool") is not None
    await resume_adapter.close(resumed)


@pytest.mark.asyncio
async def test_yolo_routes_ask_user_question_and_auto_allows_other_tools() -> None:
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import InteractionKind
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())

    allowed = await adapter._can_use_tool_yolo(
        "Bash",
        {"command": "ls"},
        SimpleNamespace(tool_use_id="tool-1"),
    )
    allowed_input = (
        cast(dict[str, object], allowed).get("updatedInput")
        if isinstance(allowed, dict)
        else getattr(allowed, "updated_input", None)
    )
    assert allowed_input == {"command": "ls"}

    tool_input = {
        "questions": [
            {
                "question": "Pick a color",
                "header": "Color",
                "options": [{"label": "Blue", "description": "Use blue"}],
                "multiSelect": False,
            }
        ]
    }
    task = asyncio.create_task(
        adapter._can_use_tool_yolo(
            "AskUserQuestion",
            tool_input,
            SimpleNamespace(tool_use_id="tool-2"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    assert event.payload.kind is InteractionKind.STRUCTURED_QUESTION
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=event.payload.interaction_id,
            answers={"question-1": ["Blue"]},
        ),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    updated_input = (
        cast(dict[str, object], result).get("updatedInput")
        if isinstance(result, dict)
        else getattr(result, "updated_input", None)
    )
    assert updated_input == {
        **tool_input,
        "answers": {"Pick a color": "Blue"},
    }


@pytest.mark.asyncio
async def test_default_publishes_ask_user_question_as_a_structured_question() -> None:
    """Without yolo, AskUserQuestion still carries its answers, not an approval."""
    from tth_types.adapter import HarnessInteractionRequest, HarnessSession
    from tth_types.enums import InteractionKind
    from tth_types.harness import InteractionAnswer

    adapter = ClaudeAdapter()
    session = HarnessSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
        native_session_id="claude-1",
    )
    adapter._session = session
    adapter._normalizer.set_session("claude-1")
    adapter._normalizer.begin_turn(uuid4())
    tool_input = {
        "questions": [
            {
                "question": "Pick a color",
                "header": "Color",
                "options": [
                    {"label": "Red", "description": "Use red"},
                    {"label": "Blue", "description": "Use blue"},
                ],
                "multiSelect": False,
            }
        ]
    }

    task = asyncio.create_task(
        adapter._can_use_tool(
            "AskUserQuestion",
            tool_input,
            SimpleNamespace(tool_use_id="tool-1"),
        )
    )
    event = await asyncio.wait_for(adapter._event_q.get(), timeout=1.0)
    assert isinstance(event, HarnessInteractionRequest)
    assert event.payload.kind is InteractionKind.STRUCTURED_QUESTION
    await adapter.answer_interaction(
        session,
        InteractionAnswer(
            interaction_id=event.payload.interaction_id,
            answers={"question-1": ["Red"]},
        ),
    )
    result = await asyncio.wait_for(task, timeout=1.0)
    updated_input = (
        cast(dict[str, object], result).get("updatedInput")
        if isinstance(result, dict)
        else getattr(result, "updated_input", None)
    )
    assert updated_input == {**tool_input, "answers": {"Pick a color": "Red"}}


@pytest.mark.asyncio
async def test_default_keeps_broker_permission_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = ClaudeAdapter(client_factory=factory)
    await adapter.probe(_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=_config(),
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "permission_mode") == "default"
    assert _option_get(clients[0].options, "can_use_tool") is not None
    await adapter.close(session)


@pytest.mark.asyncio
@pytest.mark.parametrize("yolo", [False, True])
async def test_start_passes_configured_mcp_servers_to_sdk_options(
    monkeypatch: pytest.MonkeyPatch, yolo: bool
) -> None:
    monkeypatch.setattr(
        "tth_claude.harness.adapter.probe_claude",
        _claude_release_probe,
    )
    clients: list[FakeClaudeClient] = []

    def factory(options: object) -> FakeClaudeClient:
        client = FakeClaudeClient(options=options)
        clients.append(client)
        return client

    config = HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/tmp",
        yolo=yolo,
        mcp_servers=(
            HarnessMcpServer(
                name="memory",
                url="http://host.docker.internal:8001/mcp/projects/7/memory",
                headers=(HarnessMcpHeader(name="Authorization", value="Bearer tok"),),
            ),
        ),
    )
    adapter = ClaudeAdapter(client_factory=factory)
    capabilities = await adapter.probe(config)
    assert capabilities.supports_mcp_servers is True
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=config,
            launch=_launch(),
        )
    )
    assert _option_get(clients[0].options, "mcp_servers") == {
        "memory": {
            "type": "http",
            "url": "http://host.docker.internal:8001/mcp/projects/7/memory",
            "headers": {"Authorization": "Bearer tok"},
        }
    }
    await adapter.close(session)
