"""Queue-backed native transport shared by lifecycle and adapter contract tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import uuid4

from tth_claude.harness.adapter import ClaudeAdapter


def option_get(options: object, key: str) -> object | None:
    getter = getattr(options, "get", None)
    if callable(getter):
        value = getter(key)
        return value if value is not None else None
    return getattr(options, key, None)


def fake_client_adapter(factory: Callable[[Any], FakeClaudeClient]) -> ClaudeAdapter:
    """An adapter over fake clients, which stream the CLI's frames themselves."""
    return ClaudeAdapter(client_factory=factory, transport_resolver=lambda client: client)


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
    interrupts: int = 0
    disconnected: bool = False
    responses: list[dict[str, object]] | None = None
    models: list[str | None] = field(default_factory=list[str | None])
    # The user messages the adapter sent, and an error a send raises.
    streamed: list[dict[str, object]] = field(default_factory=list[dict[str, object]])
    query_error: BaseException | None = None
    query_error_after_send: BaseException | None = None
    feed: asyncio.Queue[dict[str, object] | None] = field(
        default_factory=asyncio.Queue[dict[str, object] | None]
    )
    auto_reply: bool = True
    # The messages the native turn has taken in, which its result names.
    taken: list[str] = field(default_factory=list[str])

    def __post_init__(self) -> None:
        resume = option_get(self.options, "resume")
        session_id = option_get(self.options, "session_id")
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
        if self.query_error is not None:
            raise self.query_error
        async for message in prompt:
            self.streamed.append(message)
            inner = cast(dict[str, object], message["message"])
            self.prompts.append(cast(str, inner["content"]))
            if self.query_error_after_send is not None:
                raise self.query_error_after_send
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
                "message": {"content": [{"type": "text", "text": "pong"}], "model": "claude"},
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
                **self._answered(),
            }
        )
        self.lifecycle(command, "completed")

    def _answered(self) -> dict[str, object]:
        """What the native turn's result says of its messages; nothing if it took none."""
        taken = list(self.taken)
        self.taken.clear()
        return {"user_message_uuid": taken[-1], "user_message_uuids": taken} if taken else {}

    def lifecycle(self, command: str, state: str) -> None:
        if state == "started":
            self.taken.append(command)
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
        self.interrupts += 1

    async def set_model(self, model: str | None = None) -> None:
        self.models.append(model)


@dataclass
class ScriptedClaudeClient(FakeClaudeClient):
    """Streams only what a test feeds it, the way the CLI streams a session."""

    auto_reply: bool = False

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
        self.feed.put_nowait({"type": "system", "subtype": subtype})

    def say(self, message_id: str, text: str) -> None:
        self.feed.put_nowait(
            {
                "type": "assistant",
                "message": {
                    "content": [{"type": "text", "text": text}],
                    "model": "claude",
                    "id": message_id,
                },
                "session_id": self.session_id,
            }
        )

    def replay(self, text: str) -> None:
        """The CLI's echo of a user message it hands to the model."""
        self.feed.put_nowait(
            {"type": "user", "message": {"content": text}, "session_id": self.session_id}
        )

    def result(
        self,
        *,
        interrupted: bool = False,
        cost: float | None = None,
        usage: dict[str, int] | None = None,
        model_usage: dict[str, dict[str, int | float]] | None = None,
        origin: dict[str, str] | None = None,
    ) -> None:
        frame: dict[str, Any] = {
            "type": "result",
            "subtype": "error_during_execution" if interrupted else "success",
            "session_id": self.session_id,
            "is_error": interrupted,
            "stop_reason": "tool_use" if interrupted else "end_turn",
            "total_cost_usd": cost,
            "usage": usage,
            "origin": origin,
            **self._answered(),
        }
        if model_usage is not None:
            frame["modelUsage"] = model_usage
        self.feed.put_nowait(frame)
