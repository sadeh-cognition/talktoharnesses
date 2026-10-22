"""Proxy ↔ tth-opencode split integration through the Docker sandbox path.

The proxy spawns the tth-opencode sandbox on demand — building the image
locally when absent — and the containerized split boots the process-spawning
echo adapter (no SDK or credentials) via the forwarded
``TTH_SPLIT_ADAPTER_FACTORY``, proving process adoption through a sandboxed
split.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from tests.live.external_proxy import (
    ContainerProxy,
    ProxyEnvironment,
    ProxyLayout,
    echo_environment,
)
from tests.live.helpers import (
    TERMINAL_TYPES,
    LiveHttp,
    probe_until_ready,
    scoped_configuration,
)

from talktoharnesses.domain.enums import HarnessKind, ProcessStatus
from talktoharnesses.domain.events import ConversationEvent, event_turn_id
from talktoharnesses.domain.models import HarnessConfiguration

# Opt-in like every live gate. Requires Docker.
pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_SPLIT_INTEGRATION") != "1",
    reason="set TALKTOHARNESSES_SPLIT_INTEGRATION=1",
)


@pytest.fixture
def proxy_environment(proxy_layout: ProxyLayout) -> ProxyEnvironment:
    return echo_environment(proxy_layout, HarnessKind.OPENCODE)


async def test_process_bound_journey_through_sandboxed_split(
    live_http: LiveHttp, container_proxy: ContainerProxy
) -> None:
    client = live_http.client

    harness = await client.create_harness(
        name="split-opencode",
        configuration=await scoped_configuration(
            client,
            HarnessConfiguration(
                kind=HarnessKind.OPENCODE,
                working_directory=str(live_http.workspace),
            ),
        ),
    )
    probe = await probe_until_ready(client, harness.id)
    assert probe.capabilities.version == "0.0.0+echo"

    snapshot = await client.create_conversation(harness.id, title="split-opencode-gate")
    conversation_id = snapshot.detail.conversation.id

    items = client.stream_conversation_events(conversation_id)
    created = await client.submit_turn(
        conversation_id,
        prompt="hello process",
        idempotency_key=f"split-{uuid4().hex}",
    )
    turn_id = created.turn.id

    collected: list[ConversationEvent] = []

    async def _drain() -> None:
        async for item in items:
            if not isinstance(item, ConversationEvent):
                continue
            collected.append(item)
            if item.type in TERMINAL_TYPES and event_turn_id(item) == turn_id:
                return
        raise AssertionError("stream ended before the turn terminated")

    await asyncio.wait_for(_drain(), timeout=60.0)

    terminal = [event for event in collected if event.type in TERMINAL_TYPES]
    assert terminal[-1].type == "turn_completed"
    messages = [event for event in collected if event.type == "assistant_message_completed"]
    assert messages and getattr(messages[-1].payload, "text", "") == "echo: hello process"

    # The proxy adopted the split-supervised process: the pid from the split's
    # spawn is recorded on the conversation's running process.
    processes = container_proxy.query(
        "SELECT pid FROM talktoharnesses_process WHERE conversation_id = ? AND status = ?",
        conversation_id.hex,
        ProcessStatus.RUNNING.value,
    )
    assert len(processes) == 1, processes
    assert processes[0][0] is not None
