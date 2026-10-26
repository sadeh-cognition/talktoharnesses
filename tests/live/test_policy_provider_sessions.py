"""Provider credential-proxy create/resume gate, enabled independently of tool tests."""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
from tests.live.external_proxy import ProxyEnvironment, provider_environment
from tests.live.helpers import (
    CURSOR_GATE_MODEL,
    TERMINAL_TYPES,
    LiveHttp,
    LiveStream,
    assistant_text,
    resolve_interaction,
    scoped_configuration,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.events import (
    ConversationEvent,
    SessionResumedPayload,
    SessionStartedPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_POLICY_PROVIDERS") != "1",
    reason="set TALKTOHARNESSES_POLICY_PROVIDERS=1 (uses host provider logins through gateway)",
)


# The models the kinds' own gates run on where the provider's default does not
# work for a plain login. OpenCode's free default is rate limited; set
# TALKTOHARNESSES_OPENCODE_MODEL.
_GATE_MODELS = {HarnessKind.CURSOR: CURSOR_GATE_MODEL}


@pytest.fixture(params=list(HarnessKind), ids=lambda kind: kind.value)
def provider_scope(request: pytest.FixtureRequest) -> HarnessKind:
    return HarnessKind(request.param)


@pytest.fixture
def proxy_environment(provider_scope: HarnessKind) -> ProxyEnvironment:
    # Without the API keys a kind could fall back to, which the container never
    # gets, the mounted login file is what the session proves.
    return provider_environment(provider_scope)


async def test_provider_start_and_resume_with_proxied_credentials(
    provider_scope: HarnessKind,
    live_http: LiveHttp,
) -> None:
    client = live_http.client
    async with asyncio.timeout(150):
        configuration = await scoped_configuration(
            client,
            HarnessConfiguration(
                kind=provider_scope,
                working_directory=str(live_http.workspace),
                model=os.environ.get(
                    f"TALKTOHARNESSES_{provider_scope.name}_MODEL",
                    _GATE_MODELS.get(provider_scope),
                ),
            ),
        )
        harness = await client.create_harness(
            name="policy compatibility", configuration=configuration
        )
        await client.probe_harness(harness.id, timeout=90)
        snapshot = await client.create_conversation(harness.id)
        conversation_id = snapshot.detail.conversation.id
        sequence = snapshot.sequence

        async def resolve(event: ConversationEvent) -> None:
            await resolve_interaction(client, conversation_id, event)

        started: str | None = None
        for attempt in range(2):
            async with LiveStream.for_conversation(
                client, conversation_id, resolve, after_sequence=sequence
            ) as stream:
                reply = "SANDBOX_FIRST" if attempt == 0 else "SANDBOX_RESUMED"
                submitted = await client.submit_turn(
                    conversation_id,
                    prompt=f"Reply with exactly {reply}. Do not run tools or edit files.",
                    idempotency_key=str(uuid4()),
                )
                turn_id = submitted.turn.id
                # The whole window: session_closed belongs to no turn.
                events = await stream.wait_until(
                    lambda event, turn_id=turn_id: (
                        event.type in TERMINAL_TYPES and event_turn_id(event) == turn_id
                    ),
                    timeout=90,
                )
                assert events[-1].type == "turn_completed", events[-1].model_dump_json()[:1500]
                assert reply in assistant_text(events), (
                    f"attempt {attempt}: {assistant_text(events)!r}"
                )
                sequence = events[-1].sequence
            # The second turn proves a resume: the close ended the first session,
            # and the turn resumed that native session rather than starting one.
            payloads = [event.payload for event in events]
            if attempt == 0:
                started = next(
                    (p.native_session_id for p in payloads if isinstance(p, SessionStartedPayload)),
                    None,
                )
                assert started, f"the first turn started no session: {[e.type for e in events]}"
            else:
                assert any(event.type == "session_closed" for event in events), (
                    f"close_runtime did not close the session: {[e.type for e in events]}"
                )
                resumed = [
                    p.native_session_id for p in payloads if isinstance(p, SessionResumedPayload)
                ]
                assert resumed and set(resumed) == {started}, (
                    f"resumed {resumed}, not the first session {started}"
                )
            if attempt == 0:
                await client.close_runtime(conversation_id)
        detail = await client.get_conversation(conversation_id)
        assert detail.detail.sandbox_policy == configuration.sandbox_policy
