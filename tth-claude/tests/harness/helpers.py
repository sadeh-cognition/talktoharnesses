from __future__ import annotations

import asyncio
from collections.abc import Callable
from uuid import uuid4

import pytest
from tth_types.adapter import (
    HarnessSession,
    StartSessionRequest,
)
from tth_types.enums import HarnessKind
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    LaunchSnapshot,
)

from tests.claude_transport import ScriptedClaudeClient
from tth_claude.harness.adapter import ClaudeAdapter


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


async def _scripted_session(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[ClaudeAdapter, HarnessSession, ScriptedClaudeClient]:
    monkeypatch.setattr("tth_claude.harness.adapter.probe_claude", _claude_release_probe)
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
