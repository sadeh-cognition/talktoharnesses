from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import UUID, uuid4

import pytest
from tth_types.adapter import (
    HarnessSession,
    StartSessionRequest,
)
from tth_types.enums import HarnessKind
from tth_types.harness import HarnessConfiguration

from tests.claude_transport import ScriptedClaudeClient, fake_client_adapter
from tests.releases import compatible_probe, launch_snapshot
from tth_claude.harness.adapter import ClaudeAdapter


def harness_config() -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/tmp",
        effort="medium",
    )


def begin_turn(adapter: ClaudeAdapter) -> UUID:
    """Begin a turn through its owner, as ``submit`` does before sending the prompt."""
    turn_id = uuid4()
    assert adapter._lifecycle.begin(turn_id, str(uuid4()))  # pyright: ignore[reportPrivateUsage]
    return turn_id


async def scripted_session(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClaudeAdapter, HarnessSession, ScriptedClaudeClient]:
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", compatible_probe)
    clients: list[ScriptedClaudeClient] = []

    def factory(options: object) -> ScriptedClaudeClient:
        client = ScriptedClaudeClient(options=options)
        clients.append(client)
        return client

    adapter = fake_client_adapter(factory)
    await adapter.probe(harness_config())
    session = await adapter.start(
        StartSessionRequest(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            configuration=harness_config(),
            launch=launch_snapshot(),
        )
    )
    return adapter, session, clients[0]


async def turn_events(adapter: ClaudeAdapter, session: HarnessSession) -> list[object]:
    async def _drain() -> list[object]:
        out: list[object] = []
        async for item in adapter.events(session):
            out.append(item)
            if getattr(item, "type", None) in {"turn_completed", "turn_interrupted", "turn_failed"}:
                return out
        return out

    return await asyncio.wait_for(_drain(), timeout=2.0)


async def events_until_text(adapter: ClaudeAdapter, session: HarnessSession, text: str) -> None:
    """Read the turn's events until the message ``text`` completes."""

    async def _read() -> None:
        async for item in adapter.events(session):
            if getattr(item, "type", None) == "assistant_message_completed" and (
                getattr(item, "text", None) == text
            ):
                return

    await asyncio.wait_for(_read(), timeout=2.0)


async def events_until_type(adapter: ClaudeAdapter, session: HarnessSession, kind: str) -> None:
    """Read the turn's events until one of type ``kind``."""

    async def _read() -> None:
        async for item in adapter.events(session):
            if getattr(item, "type", None) == kind:
                return

    await asyncio.wait_for(_read(), timeout=2.0)


async def until(predicate: Callable[[], bool]) -> None:
    for _ in range(200):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


def texts(events: list[object]) -> list[str]:
    return [
        str(getattr(e, "text", ""))
        for e in events
        if getattr(e, "type", None) == "assistant_message_completed"
    ]
