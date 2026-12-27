"""A turn in flight survives a proxy crash by reattaching to its split session.

Enable with ``TALKTOHARNESSES_PROXY_RESTART=1`` (Docker required, no provider
login: the split runs its echo adapter). The proxy container is SIGKILLed
while two delayed echo turns are in flight, each in its own sandbox scope, and
a new container takes its place, the way a recreate does: a new worker id that
must wait out the dead one's lease. During the outage the victim's split
container is restarted, so its session is gone; the survivor's split keeps its
detached session. After the restart the survivor's turn must finish where the
committed events left off, and the victim's must settle as lost.

A second gate stops the proxy gracefully (SIGTERM, so its shutdown runs) with a
turn in flight and starts the same container again: the shutdown must leave the
turn running on its split, and the restarted proxy must reattach to it. A third
restarts the scope's gateway under a turn, so the proxy's event stream drops,
and a fourth freezes the proxy past its leases: in both the same proxy must
pick the turn up again from the frames it had read or committed.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from tests.live.external_proxy import ContainerProxy
from tests.live.helpers import (
    TERMINAL_TYPES,
    assistant_text,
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
    SessionResumedPayload,
    SessionStartedPayload,
    TurnOutcomeUnknownPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_PROXY_RESTART") != "1",
    reason="set TALKTOHARNESSES_PROXY_RESTART=1 (needs Docker; uses the echo split)",
)

# Long enough that both turns are still in flight when the proxy dies.
_DELAY_SECONDS = 10
_PROMPT = f"[echo-delay={_DELAY_SECONDS}] restart probe"


@dataclass
class _InFlight:
    conversation_id: UUID
    scope: str
    native_session_id: str
    turn_id: UUID
    command_id: UUID
    # The last event sequence seen before the crash.
    sequence: int = 0


async def _until(
    items: AsyncIterator[ConversationStreamItem],
    predicate: Callable[[ConversationEvent], bool],
    *,
    timeout: float = 60.0,
) -> list[ConversationEvent]:
    collected: list[ConversationEvent] = []

    async def run() -> None:
        async for item in items:
            if not isinstance(item, ConversationEvent):
                continue
            collected.append(item)
            if predicate(item):
                return
        raise AssertionError(f"stream ended early: {[e.type for e in collected]}")

    await asyncio.wait_for(run(), timeout=timeout)
    return collected


async def _open_conversation(
    proxy: ContainerProxy, client: AsyncTalkToHarnessesClient
) -> _InFlight:
    """A conversation in a new scope, with one completed turn and a delayed one in flight."""
    before = set(proxy.scopes())
    configuration = await scoped_configuration(
        client,
        HarnessConfiguration(
            kind=HarnessKind.CLAUDE, working_directory=str(proxy.layout.workspace)
        ),
    )
    harness = await client.create_harness(
        name=f"restart-{uuid4().hex[:6]}", configuration=configuration
    )
    await probe_until_ready(client, harness.id)
    (scope,) = set(proxy.scopes()) - before
    snapshot = await client.create_conversation(harness.id, title="restart-gate")
    conversation_id = snapshot.detail.conversation.id
    items = client.stream_conversation_events(conversation_id)
    try:
        warmup = await client.submit_turn(
            conversation_id, prompt="warm up", idempotency_key=f"warm-{uuid4().hex}"
        )
        warm = await _until(
            items,
            lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == warmup.turn.id,
        )
        native = next(
            e.payload.native_session_id
            for e in warm
            if isinstance(e.payload, SessionStartedPayload)
        )
        assert native is not None
        submitted = await client.submit_turn(
            conversation_id, prompt=_PROMPT, idempotency_key=f"probe-{uuid4().hex}"
        )
        window = await _until(
            items,
            lambda e: (
                isinstance(e.payload, AssistantMessageDeltaPayload)
                and event_turn_id(e) == submitted.turn.id
            ),
        )
    finally:
        await close_stream(items)
    return _InFlight(
        conversation_id=conversation_id,
        scope=scope,
        native_session_id=native,
        turn_id=submitted.turn.id,
        command_id=submitted.command.id,
        sequence=window[-1].sequence,
    )


def _restart_container(name: str) -> None:
    import docker

    client = docker.from_env()
    try:
        client.containers.get(name).restart(timeout=5)
    finally:
        client.close()


async def test_crashed_proxy_reattaches_live_split_sessions(
    container_proxy: ContainerProxy,
) -> None:
    proxy = container_proxy
    await proxy.start()
    async with proxy.client() as client:
        survivor = await _open_conversation(proxy, client)
        victim = await _open_conversation(proxy, client)

    async def committed() -> None:
        while not all(
            proxy.mid_turn_committed(f.conversation_id, f.command_id) for f in (survivor, victim)
        ):
            await asyncio.sleep(0.1)

    await asyncio.wait_for(committed(), timeout=_DELAY_SECONDS / 2)
    await proxy.kill()
    # The victim's split loses its detached session with the container.
    await asyncio.to_thread(_restart_container, victim.scope)
    await proxy.replace()

    async with proxy.client() as client:
        items = client.stream_conversation_events(
            survivor.conversation_id, after_sequence=survivor.sequence
        )
        try:
            window = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == survivor.turn_id,
                timeout=120,
            )
        finally:
            await close_stream(items)
        assert window[0].sequence == survivor.sequence + 1
        assert window[-1].type == "turn_completed", proxy.logs()[-4000:]
        completed = [
            e.payload.text
            for e in window
            if isinstance(e.payload, AssistantMessageCompletedPayload)
        ]
        assert completed == ["echo: restart probe"]
        assert assistant_text(window).endswith("restart probe")
        unexpected = [
            e.type
            for e in window
            if e.type.startswith("session_") or e.type in {"turn_outcome_unknown", "turn_failed"}
        ]
        assert not unexpected, unexpected
        assert ("reattach", "session_reattached", "success") in proxy.recovery_attempts(
            survivor.conversation_id
        )

        items = client.stream_conversation_events(
            victim.conversation_id, after_sequence=victim.sequence
        )
        try:
            lost = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == victim.turn_id,
                timeout=120,
            )
            assert lost[-1].type == "turn_outcome_unknown", proxy.logs()[-4000:]
            assert isinstance(lost[-1].payload, TurnOutcomeUnknownPayload)
            assert lost[-1].payload.message == "turn_lost_on_restart"
            assert any(
                reason == "turn_lost_on_restart"
                for _, reason, _ in proxy.recovery_attempts(victim.conversation_id)
            )
            assert (
                f"conversation {victim.conversation_id}: reattach to its split session given up"
                in proxy.logs()
            )

            # The next turns: the survivor's runtime is live, the victim resumes natively.
            follow_up = await client.submit_turn(
                victim.conversation_id, prompt="after", idempotency_key=f"after-{uuid4().hex}"
            )
            resumed = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == follow_up.turn.id,
                timeout=120,
            )
        finally:
            await close_stream(items)
        assert resumed[-1].type == "turn_completed"
        assert [
            e.payload.native_session_id
            for e in resumed
            if isinstance(e.payload, SessionResumedPayload)
        ] == [victim.native_session_id]

        snapshot = await client.get_conversation(survivor.conversation_id)
        items = client.stream_conversation_events(
            survivor.conversation_id, after_sequence=snapshot.sequence
        )
        try:
            follow_up = await client.submit_turn(
                survivor.conversation_id, prompt="after", idempotency_key=f"after-{uuid4().hex}"
            )
            after = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == follow_up.turn.id,
                timeout=120,
            )
        finally:
            await close_stream(items)
        assert after[-1].type == "turn_completed"
        # The reattached runtime runs it: no session is started or resumed.
        assert not [e.type for e in after if e.type.startswith("session_")]


async def test_stopped_proxy_reattaches_live_split_sessions(
    container_proxy: ContainerProxy,
) -> None:
    """A restart of the proxy does not end the turns its sandboxes are running.

    Before 2026-11-12 the proxy's shutdown interrupted every turn and closed
    its split session, so a restart lost every turn in flight.
    """
    proxy = container_proxy
    await proxy.start()
    async with proxy.client() as client:
        flight = await _open_conversation(proxy, client)

    async def committed() -> None:
        while not proxy.mid_turn_committed(flight.conversation_id, flight.command_id):
            await asyncio.sleep(0.1)

    await asyncio.wait_for(committed(), timeout=_DELAY_SECONDS / 2)
    await proxy.stop()
    assert "leaving its turn running on the split" in proxy.logs(), proxy.logs()[-4000:]
    await proxy.restart()

    async with proxy.client() as client:
        items = client.stream_conversation_events(
            flight.conversation_id, after_sequence=flight.sequence
        )
        try:
            window = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == flight.turn_id,
                timeout=120,
            )
        finally:
            await close_stream(items)
    assert window[-1].type == "turn_completed", proxy.logs()[-4000:]
    completed = [
        e.payload.text for e in window if isinstance(e.payload, AssistantMessageCompletedPayload)
    ]
    assert completed == ["echo: restart probe"]
    # The shutdown neither closed the session nor settled the turn, and the
    # restarted proxy reattached instead of resuming.
    unexpected = [
        e.type
        for e in window
        if e.type.startswith("session_")
        or e.type in {"process_exited", "turn_outcome_unknown", "turn_failed", "turn_interrupted"}
    ]
    assert not unexpected, unexpected
    assert ("reattach", "session_reattached", "success") in proxy.recovery_attempts(
        flight.conversation_id
    )


async def _in_flight(proxy: ContainerProxy) -> _InFlight:
    """One conversation whose delayed turn has committed its first frames."""
    async with proxy.client() as client:
        flight = await _open_conversation(proxy, client)

    async def committed() -> None:
        while not proxy.mid_turn_committed(flight.conversation_id, flight.command_id):
            await asyncio.sleep(0.1)

    await asyncio.wait_for(committed(), timeout=_DELAY_SECONDS / 2)
    return flight


async def _completes_untouched(proxy: ContainerProxy, flight: _InFlight) -> None:
    """The turn completes with its whole reply and no sign of having been lost."""
    async with proxy.client() as client:
        items = client.stream_conversation_events(
            flight.conversation_id, after_sequence=flight.sequence
        )
        try:
            window = await _until(
                items,
                lambda e: e.type in TERMINAL_TYPES and event_turn_id(e) == flight.turn_id,
                timeout=120,
            )
        finally:
            await close_stream(items)
    assert window[-1].type == "turn_completed", proxy.logs()[-4000:]
    completed = [
        e.payload.text for e in window if isinstance(e.payload, AssistantMessageCompletedPayload)
    ]
    assert completed == ["echo: restart probe"]
    # The delta after the interruption arrives once: nothing lost or repeated.
    deltas = [e.payload.text for e in window if isinstance(e.payload, AssistantMessageDeltaPayload)]
    assert deltas == ["restart probe"]
    unexpected = [
        e.type
        for e in window
        if e.type.startswith("session_")
        or e.type in {"process_exited", "turn_outcome_unknown", "turn_failed", "turn_interrupted"}
    ]
    assert not unexpected, unexpected


async def test_a_dropped_event_stream_is_reopened_mid_turn(
    container_proxy: ContainerProxy,
) -> None:
    """A gateway restart drops the proxy's stream; the split keeps the session.

    Until 2026-11-12 the proxy read the end of the stream as the end of the
    session, closed it and settled the turn as lost.
    """
    proxy = container_proxy
    await proxy.start()
    flight = await _in_flight(proxy)

    await asyncio.to_thread(_restart_container, f"{flight.scope}-gateway")

    await _completes_untouched(proxy, flight)
    assert "split event stream dropped" in proxy.logs()
    # The same process carried on: no recovery was involved.
    assert proxy.recovery_attempts(flight.conversation_id) == []


async def test_a_proxy_frozen_past_its_leases_reattaches_to_its_turn(
    container_proxy: ContainerProxy,
) -> None:
    """A host that sleeps past the worker lease keeps its turns.

    Until 2026-11-12 the worker closed its runtimes when it found its lease
    gone, which deleted the split sessions.
    """
    proxy = container_proxy
    await proxy.start()
    flight = await _in_flight(proxy)

    # Past the 30 s worker and conversation leases.
    await proxy.freeze(35)

    await _completes_untouched(proxy, flight)
    assert ("reattach", "session_reattached", "success") in proxy.recovery_attempts(
        flight.conversation_id
    )
