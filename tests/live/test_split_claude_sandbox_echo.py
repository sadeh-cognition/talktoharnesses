"""Proxy ↔ tth-claude split integration through the Docker sandbox path.

The proxy spawns the tth-claude sandbox on demand — building the image locally
when absent — and the containerized split boots the echo adapter (no SDK or
credentials) via the forwarded ``TTH_SPLIT_ADAPTER_FACTORY``. This is the
end-to-end gate for on-demand sandbox provisioning.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from tests.live.external_proxy import (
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

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.events import ConversationEvent, event_turn_id
from talktoharnesses.domain.models import HarnessConfiguration

# Opt-in like every live gate. Requires Docker.
pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_SPLIT_INTEGRATION") != "1",
    reason="set TALKTOHARNESSES_SPLIT_INTEGRATION=1",
)


@pytest.fixture
def proxy_environment(proxy_layout: ProxyLayout) -> ProxyEnvironment:
    return echo_environment(proxy_layout, HarnessKind.CLAUDE)


async def test_proxy_journey_through_sandboxed_split(live_http: LiveHttp) -> None:
    client = live_http.client

    harness = await client.create_harness(
        name="split-claude",
        configuration=await scoped_configuration(
            client,
            HarnessConfiguration(
                kind=HarnessKind.CLAUDE,
                working_directory=str(live_http.workspace),
            ),
        ),
    )
    probe = await probe_until_ready(client, harness.id)
    assert probe.capabilities.version == "0.0.0+echo"
    assert probe.capabilities.supports_resume is True

    snapshot = await client.create_conversation(harness.id, title="split-gate")
    conversation_id = snapshot.detail.conversation.id

    items = client.stream_conversation_events(conversation_id)
    created = await client.submit_turn(
        conversation_id,
        prompt="hello split",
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
    assert messages, "no assistant message arrived through the split"
    text = getattr(messages[-1].payload, "text", "")
    assert text == "echo: hello split"
