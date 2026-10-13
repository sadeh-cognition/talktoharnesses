"""A conversation switches from the sandboxed tth-claude split to tth-opencode.

Both splits boot their echo adapters (no SDK or credentials) in their own
on-demand sandboxes, each through its kind's ``TTH_SPLIT_ADAPTER_FACTORY_<KIND>``.
The switch seeds the OpenCode session with the conversation's handoff in a
different sandbox scope and image; the conversation keeps its id and its event
sequence. Provider gates prove a real model takes the seed (same-kind switch).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest
from tests.live.helpers import (
    TERMINAL_TYPES,
    InteractionResolver,
    LiveHttp,
    LiveStream,
    assistant_text,
    close_stream,
    isolated_sandbox_environment,
    probe_until_ready,
    scoped_configuration,
)

from talktoharnesses.domain.enums import HarnessKind
from talktoharnesses.domain.events import (
    HarnessSwitchedPayload,
    HarnessSwitchFailedPayload,
    event_turn_id,
)
from talktoharnesses.domain.models import HarnessConfiguration

pytestmark = pytest.mark.skipif(
    os.environ.get("TALKTOHARNESSES_SPLIT_INTEGRATION") != "1",
    reason="set TALKTOHARNESSES_SPLIT_INTEGRATION=1",
)


@pytest.fixture(autouse=True)
def echo_sandboxes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[None]:
    # Synthetic credential files: the echo adapters need none, but sandbox
    # creation seeds whatever auth file is configured for the kind.
    claude_auth = tmp_path_factory.mktemp("claude-echo-auth") / ".credentials.json"
    claude_auth.write_text('{"access_token":"test-only"}', encoding="utf-8")
    opencode_auth = tmp_path_factory.mktemp("opencode-echo-auth") / "auth.json"
    opencode_auth.write_text('{"opencode":{"type":"api","key":"test-only"}}', encoding="utf-8")
    monkeypatch.setenv("TTH_SANDBOX_CLAUDE_AUTH_FILE", str(claude_auth))
    monkeypatch.setenv("TTH_SANDBOX_OPENCODE_AUTH_FILE", str(opencode_auth))
    for kind, factory in (
        (HarnessKind.CLAUDE, "tth_claude.testing:echo_adapter_factory"),
        (HarnessKind.OPENCODE, "tth_opencode.testing:spawn_echo_adapter_factory"),
    ):
        upper = kind.value.upper()
        monkeypatch.setenv(f"TTH_SANDBOX_ENV_{upper}", "TTH_SPLIT_ADAPTER_FACTORY")
        monkeypatch.setenv(f"TTH_SPLIT_ADAPTER_FACTORY_{upper}", factory)
    with (
        isolated_sandbox_environment(
            monkeypatch,
            tmp_path_factory,
            kind=HarnessKind.CLAUDE,
            auth_environment_variable="TTH_SANDBOX_CLAUDE_AUTH_FILE",
            default_auth_path=Path(".claude/.credentials.json"),
            credential_environment_variable="ANTHROPIC_API_KEY",
        ),
        isolated_sandbox_environment(
            monkeypatch,
            tmp_path_factory,
            kind=HarnessKind.OPENCODE,
            auth_environment_variable="TTH_SANDBOX_OPENCODE_AUTH_FILE",
            default_auth_path=Path(".local/share/opencode/auth.json"),
        ),
    ):
        yield


async def test_switch_moves_a_conversation_between_sandboxed_kinds(live_http: LiveHttp) -> None:
    client = live_http.client
    harnesses = {}
    for kind in (HarnessKind.CLAUDE, HarnessKind.OPENCODE):
        harness = await client.create_harness(
            name=f"switch-{kind.value}",
            configuration=await scoped_configuration(
                client,
                HarnessConfiguration(kind=kind, working_directory=str(live_http.workspace)),
            ),
        )
        probe = await probe_until_ready(client, harness.id)
        assert probe.capabilities.version == "0.0.0+echo"
        harnesses[kind] = harness

    snapshot = await client.create_conversation(harnesses[HarnessKind.CLAUDE].id, title="switch")
    conversation_id = snapshot.detail.conversation.id
    items = client.stream_conversation_events(conversation_id)
    stream = LiveStream(items, InteractionResolver(client, conversation_id))
    try:
        before = await client.submit_turn(
            conversation_id, prompt="before switch", idempotency_key=f"switch-{uuid4().hex}"
        )
        first = await stream.collect_turn(before.turn.id, timeout=60.0)
        assert "echo: before switch" in assistant_text(first)

        await client.switch_harness(
            conversation_id,
            harness_id=harnesses[HarnessKind.OPENCODE].id,
            idempotency_key=f"switch-{uuid4().hex}",
        )
        window = await stream.wait_until(
            lambda event: isinstance(
                event.payload, HarnessSwitchedPayload | HarnessSwitchFailedPayload
            ),
            timeout=300.0,
        )
        outcome = window[-1].payload
        assert isinstance(outcome, HarnessSwitchedPayload), f"the switch failed: {outcome}"
        assert outcome.configuration.kind is HarnessKind.OPENCODE

        after = await client.submit_turn(
            conversation_id, prompt="after switch", idempotency_key=f"switch-{uuid4().hex}"
        )
        second = await stream.wait_until(
            lambda event: event.type in TERMINAL_TYPES and event_turn_id(event) == after.turn.id,
            timeout=120.0,
        )
    finally:
        await close_stream(items)
    assert second[-1].type == "turn_completed", second[-1].model_dump_json()[:1500]
    assert "echo: after switch" in assistant_text(second)
    sequences = [event.sequence for event in [*first, *window, *second]]
    assert sequences == sorted(sequences) and len(set(sequences)) == len(sequences)
