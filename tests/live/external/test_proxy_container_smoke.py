"""The proxy image serves a sandboxed split and survives a crash.

Enable with ``TALKTOHARNESSES_PROXY_CONTAINER=1`` (local Docker socket, no
provider login: the split runs its echo adapter). The proxy image comes from
``TALKTOHARNESSES_PROXY_IMAGE`` or is built from this tree. The gate proves
what only the container shows: the entrypoint's token setup, host-path
translation for the sandboxes it creates beside itself, reaching gateways over
``TTH_GATEWAY_NETWORK``, and recovering an in-flight turn after a crash
restarts it under the same worker id (PID 1, same hostname).
"""

from __future__ import annotations

import asyncio
import os
import stat
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from tests.live.external_proxy import ContainerProxy
from tests.live.helpers import (
    TERMINAL_TYPES,
    close_stream,
    probe_until_ready,
    scoped_configuration,
)

from talktoharnesses.client import AsyncTalkToHarnessesClient, ConversationStreamItem
from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.events import (
    AssistantMessageCompletedPayload,
    AssistantMessageDeltaPayload,
    ConversationEvent,
    event_turn_id,
)
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_PROXY_CONTAINER") != "1",
    reason="set TALKTOHARNESSES_PROXY_CONTAINER=1 (needs a local Docker socket)",
)


async def _until(
    items: AsyncIterator[ConversationStreamItem],
    turn_id: UUID,
    *,
    delta: bool = False,
    timeout: float = 120.0,
) -> list[ConversationEvent]:
    collected: list[ConversationEvent] = []

    async def run() -> None:
        async for item in items:
            if not isinstance(item, ConversationEvent):
                continue
            collected.append(item)
            if event_turn_id(item) != turn_id:
                continue
            if delta and isinstance(item.payload, AssistantMessageDeltaPayload):
                return
            if item.type in TERMINAL_TYPES:
                return
        raise AssertionError(f"stream ended early: {[e.type for e in collected]}")

    await asyncio.wait_for(run(), timeout=timeout)
    return collected


def _completed_text(events: list[ConversationEvent]) -> list[str]:
    return [
        e.payload.text for e in events if isinstance(e.payload, AssistantMessageCompletedPayload)
    ]


def _container(name: str) -> Any:
    import docker

    client = docker.from_env()
    try:
        container = client.containers.get(name)
        container.reload()
        return container
    finally:
        client.close()


async def _turn(
    client: AsyncTalkToHarnessesClient, conversation_id: UUID, prompt: str
) -> list[ConversationEvent]:
    snapshot = await client.get_conversation(conversation_id)
    items = client.stream_conversation_events(conversation_id, after_sequence=snapshot.sequence)
    try:
        submitted = await client.submit_turn(
            conversation_id, prompt=prompt, idempotency_key=f"turn-{uuid4().hex}"
        )
        return await _until(items, submitted.turn.id)
    finally:
        await close_stream(items)


async def test_containerized_proxy_serves_and_recovers(container_proxy: ContainerProxy) -> None:
    proxy = container_proxy
    marker = proxy.layout.workspace / "marker.txt"
    marker.write_text(f"marker-{uuid4().hex}", encoding="utf-8")
    await proxy.start()

    # The entrypoint issued a token the host user can read, and nobody else.
    token_stat = proxy.layout.token_file.stat()
    assert stat.S_IMODE(token_stat.st_mode) == 0o600
    assert token_stat.st_uid == os.getuid()

    async with proxy.client() as client:
        assert (await client.health())["status"] == "ok"
        configuration = await scoped_configuration(
            client,
            HarnessConfiguration(
                kind=HarnessKind.CLAUDE, working_directory=str(proxy.layout.workspace)
            ),
        )
        harness = await client.create_harness(name="container-smoke", configuration=configuration)
        probe = await probe_until_ready(client, harness.id)
        assert probe.capabilities.version == "0.0.0+echo"
        snapshot = await client.create_conversation(harness.id, title="container-smoke")
        conversation_id = snapshot.detail.conversation.id

        events = await _turn(client, conversation_id, "hello container")
        assert events[-1].type == "turn_completed", proxy.logs()[-4000:]
        assert _completed_text(events) == ["echo: hello container"]

    (scope,) = proxy.scopes()
    sandbox = await asyncio.to_thread(_container, scope)
    gateway = await asyncio.to_thread(_container, scope + "-gateway")

    # Host paths: the daemon mounted the real workspace, not the proxy's view.
    exit_code, output = await asyncio.to_thread(
        sandbox.exec_run, ["cat", str(marker)], user="agent"
    )
    assert exit_code == 0 and output.decode() == marker.read_text(), output
    for container in (sandbox, gateway):
        sources = [
            mount["Source"] for mount in container.attrs["Mounts"] if mount["Type"] == "bind"
        ]
        assert not [s for s in sources if s.startswith("/var/lib/tth")], sources
    # The proxy reaches the gateway by name over the shared network.
    assert proxy.network in gateway.attrs["NetworkSettings"]["Networks"]
    published = gateway.attrs["NetworkSettings"]["Ports"] or {}
    assert not [bindings for bindings in published.values() if bindings], published

    # A crash mid-turn: Docker restarts the same container, so the proxy comes
    # back under the dead process's worker id and must still recover the turn.
    async with proxy.client() as client:
        snapshot = await client.get_conversation(conversation_id)
        items = client.stream_conversation_events(conversation_id, after_sequence=snapshot.sequence)
        try:
            submitted = await client.submit_turn(
                conversation_id,
                prompt="[echo-delay=10] container restart",
                idempotency_key=f"restart-{uuid4().hex}",
            )
            seen = await _until(items, submitted.turn.id, delta=True)
        finally:
            await close_stream(items)

    async def committed() -> None:
        while not proxy.mid_turn_committed(conversation_id, submitted.command.id):
            await asyncio.sleep(0.1)

    await asyncio.wait_for(committed(), timeout=5)
    await proxy.kill()
    await proxy.restart()

    async with proxy.client() as client:
        items = client.stream_conversation_events(conversation_id, after_sequence=seen[-1].sequence)
        try:
            window = await _until(items, submitted.turn.id)
        finally:
            await close_stream(items)
        assert window[-1].type == "turn_completed", proxy.logs()[-4000:]
        assert _completed_text(window) == ["echo: container restart"]
        assert ("reattach", "session_reattached", "success") in proxy.recovery_attempts(
            conversation_id
        )

        # A graceful stop and start keeps the issued token valid.
        await proxy.stop()
        await proxy.restart()
    async with proxy.client() as client:
        events = await _turn(client, conversation_id, "after restart")
        assert events[-1].type == "turn_completed"
