"""Muse protocol behavior, using Meta's recorded MSP frames and a fake host."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ApprovalDecision, ErrorCode, FileOperation, HarnessKind
from tth_types.errors import DomainError
from tth_types.events import (
    AssistantMessageCompletedPayload,
    HarnessEvent,
    TurnFailedPayload,
    UsageUpdatedPayload,
)
from tth_types.harness import (
    ApprovalRequestPayload,
    CommandApprovalAction,
    FileApprovalAction,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpHeader,
    HarnessMcpServer,
    InteractionAnswer,
    LaunchSnapshot,
)
from tth_types.public_messages import public_message

from tth_muse.harness import adapter as adapter_module
from tth_muse.harness import config_dir as config_dir_module
from tth_muse.harness import connection as connection_module
from tth_muse.harness.adapter import MuseAdapter
from tth_muse.harness.compatibility import compare_versions
from tth_muse.harness.config_dir import (
    remove_config_dir,
    render_config_dir,
    settings_with_mcp_servers,
)
from tth_muse.harness.connection import MuseConnection
from tth_muse.harness.normalizer import MuseNormalizer
from tth_muse.harness.probe import build_argv, probe_muse, require_default_mode
from tth_muse.runtime.handle import ProcessHandle


def fixture(name: str) -> list[dict[str, Any]]:
    return json.loads((Path(__file__).parent / "fixtures" / f"{name}.json").read_text())


def test_official_transcript_streams_once_and_reports_usage_before_terminal() -> None:
    normalizer = MuseNormalizer()
    frames = fixture("text-run-single-turn")
    session = next(
        frame["params"]["session"] for frame in frames if frame.get("method") == "session/started"
    )
    normalizer.session_id = session["sessionId"]
    normalizer.begin_turn(uuid4())
    events: list[HarnessEvent] = []
    for frame in frames:
        if "method" in frame:
            events.extend(normalizer.on_notification(frame["method"], frame["params"]))
            assert normalizer.on_notification(frame["method"], frame["params"]) == []
    messages = [event for event in events if isinstance(event, AssistantMessageCompletedPayload)]
    assert len(messages) == 1
    assert messages[0].text == "All 214 tests pass except two in tbh-agent..."
    assert events[-2].type == "usage_updated"
    assert events[-1].type == "turn_completed"
    usage = events[-2]
    assert usage.input_tokens == 48210 and usage.cached_input_tokens == 40100
    assert usage.total_tokens is None  # The aggregate doesn't report a counted-once total.


def test_usage_is_per_turn_and_uses_counted_once_provider_values() -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    for _ in range(2):
        normalizer.begin_turn(uuid4())
        events: list[HarnessEvent] = []
        for _index in range(2):
            events = normalizer.on_notification(
                "session/tokenUsage",
                {
                    "sessionId": "session",
                    "usage": {"inputTokens": 900, "cachedTokens": 500, "outputTokens": 10},
                    "promptTokens": 100,
                    "totalTokens": 110,
                },
            )
        usage = cast(UsageUpdatedPayload, events[0])
        assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (200, 20, 220)
        assert usage.cached_input_tokens == 1000


@pytest.mark.parametrize(
    ("params", "code", "message"),
    [
        ({"error": {"message": "the model returned no reply"}}, "provider_error", None),
        ({"reason": "upstream closed"}, "provider_error", "upstream closed"),
        ({}, "provider_error", "Muse turn failed"),
        ({"error": {"message": "The model is overloaded"}}, "provider_overloaded", None),
        (
            {"error": {"message": "Internal error", "data": {"type": "overloaded_error"}}},
            "provider_overloaded",
            None,
        ),
        (
            {"error": {"message": "provider_request_failed", "status": 429}},
            "provider_rate_limited",
            None,
        ),
        ({"error": {"message": "429 Too Many Requests"}}, "provider_rate_limited", None),
        ({"error": {"message": "401 for key SECRET"}}, "provider_error", "401 for key [REDACTED]"),
    ],
)
def test_failed_turn_names_its_reason_and_an_overloaded_provider(
    params: dict[str, Any], code: str, message: str | None
) -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    normalizer.patterns = ("SECRET",)
    normalizer.begin_turn(uuid4())

    terminal = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "terminal": "failed", **params}
    )

    failed = terminal[-1]
    assert isinstance(failed, TurnFailedPayload)
    expected = message if message is not None else params["error"]["message"]
    assert (failed.error_code, failed.message) == (code, expected)


def test_terminal_aggregate_does_not_replace_counted_once_running_usage() -> None:
    """The aggregate counts input cache-inclusive; the running frames do not.

    Superseding one with the other would make the turn's figure jump scales
    on its last report, so the aggregate only stands in when the host sent
    nothing while the turn ran.
    """
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    aggregate = {"inputTokens": 900, "cachedTokens": 500, "outputTokens": 10}

    normalizer.begin_turn(uuid4())
    running = normalizer.on_notification(
        "session/tokenUsage",
        {"sessionId": "session", "usage": aggregate, "promptTokens": 100, "totalTokens": 110},
    )
    assert [e.type for e in running] == ["usage_updated"]
    terminal = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "terminal": "completed", "usage": aggregate}
    )
    assert [e.type for e in terminal] == ["turn_completed"]

    normalizer.begin_turn(uuid4())
    terminal = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "terminal": "completed", "usage": aggregate}
    )
    assert [e.type for e in terminal] == ["usage_updated", "turn_completed"]
    usage = cast(UsageUpdatedPayload, terminal[0])
    assert (usage.input_tokens, usage.cached_input_tokens, usage.total_tokens) == (900, 500, None)


def test_secrets_split_across_deltas_are_redacted() -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    normalizer.patterns = ("secret",)
    normalizer.begin_turn(uuid4())
    item = {"itemId": "item", "kind": "agentMessage", "text": ""}
    normalizer.on_notification("item/started", {"sessionId": "session", "item": item})
    events: list[HarnessEvent] = []
    for delta in ("a sec", "ret here"):
        events.extend(
            normalizer.on_notification(
                "item/delta",
                {
                    "sessionId": "session",
                    "itemId": "item",
                    "field": "text",
                    "delta": delta,
                },
            )
        )
    events.extend(
        normalizer.on_notification(
            "item/completed",
            {
                "sessionId": "session",
                "item": {**item, "text": "a secret here"},
            },
        )
    )
    deltas = "".join(
        getattr(event, "text", "") for event in events if event.type == "assistant_message_delta"
    )
    assert deltas == "a [REDACTED] here"
    assert "secret" not in "".join(event.model_dump_json() for event in events)


def test_residual_native_turn_cannot_replace_or_complete_the_queued_turn() -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    normalizer.begin_turn(uuid4())
    normalizer.native_turn_id = "queued-turn"
    residual = {"sessionId": "session", "turnId": "steer-continuation"}
    assert normalizer.on_notification("turn/started", residual) == []
    assert (
        normalizer.on_notification(
            "session/tokenUsage",
            {
                **residual,
                "usage": {"outputTokens": 100},
                "totalTokens": 200,
            },
        )
        == []
    )
    assert (
        normalizer.on_notification(
            "item/completed",
            {
                "sessionId": "session",
                "item": {
                    "itemId": "residual-item",
                    "kind": "agentMessage",
                    "turnId": "steer-continuation",
                    "text": "wrong turn",
                },
            },
        )
        == []
    )
    assert normalizer.on_notification("turn/completed", {**residual, "terminal": "completed"}) == []
    assert normalizer.native_turn_id == "queued-turn"
    assert normalizer.turn_id is not None
    events = normalizer.on_notification(
        "turn/completed",
        {
            "sessionId": "session",
            "turnId": "queued-turn",
            "terminal": "cancelled",
        },
    )
    assert [event.type for event in events] == ["turn_interrupted"]


def _steered_turn(normalizer: MuseNormalizer) -> UUID:
    turn_id = uuid4()
    normalizer.session_id = "session"
    normalizer.begin_turn(turn_id)
    normalizer.native_turn_id = "turn-a"
    normalizer.steer_sent("steer-1")
    return turn_id


def _agent_message(turn: str, text: str) -> dict[str, Any]:
    item = {"itemId": f"msg-{turn}", "kind": "agentMessage", "turnId": turn, "text": text}
    return {"sessionId": "session", "item": {**item, "status": "completed"}}


def test_a_steer_muse_runs_as_its_own_native_turn_belongs_to_the_steered_turn() -> None:
    # Muse 1.4.12 accepts a steer sent while it writes a reply without tools,
    # completes that native turn, then runs the steer as a native turn whose
    # turnId is the steer's command id.
    normalizer = MuseNormalizer()
    turn_id = _steered_turn(normalizer)
    first = normalizer.on_notification("item/completed", _agent_message("turn-a", "1\n2"))
    held = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "turn-a", "terminal": "completed"}
    )
    assert (
        normalizer.on_notification(
            "turn/started", {"sessionId": "session", "turnId": "steer-1", "commandId": "steer-1"}
        )
        == []
    )
    reply = normalizer.on_notification("item/completed", _agent_message("steer-1", "steered"))
    terminal = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "steer-1", "terminal": "completed"}
    )

    assert [event.type for event in first][-1] == "assistant_message_completed"
    assert [event.type for event in held] == []
    assert [(event.type, getattr(event, "turn_id", None)) for event in reply] == [
        ("assistant_message_started", turn_id),
        ("assistant_message_delta", turn_id),
        ("assistant_message_completed", turn_id),
    ]
    assert [event.type for event in terminal] == ["turn_completed"]
    assert normalizer.turn_id is None


def test_a_steer_delivered_inside_the_native_turn_does_not_hold_it() -> None:
    normalizer = MuseNormalizer()
    _steered_turn(normalizer)
    steered = {
        "itemId": "user-2",
        "kind": "userMessage",
        "turnId": "turn-a",
        "commandId": "steer-1",
    }
    normalizer.on_notification("item/completed", {"sessionId": "session", "item": steered})
    events = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "turn-a", "terminal": "completed"}
    )
    assert [event.type for event in events] == ["turn_completed"]


def test_a_held_turn_ends_when_muse_goes_idle_without_running_the_steer() -> None:
    normalizer = MuseNormalizer()
    _steered_turn(normalizer)
    normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "turn-a", "terminal": "completed"}
    )
    assert normalizer.turn_id is not None
    events = normalizer.on_notification(
        "session/statusChanged", {"sessionId": "session", "status": "idle"}
    )
    assert [event.type for event in events] == ["turn_completed"]
    assert normalizer.turn_id is None


def test_a_cancelled_turn_is_not_held_for_a_pending_steer() -> None:
    normalizer = MuseNormalizer()
    _steered_turn(normalizer)
    events = normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "turn-a", "terminal": "cancelled"}
    )
    assert [event.type for event in events] == ["turn_interrupted"]


def test_a_refused_steer_ends_the_turn_it_held() -> None:
    normalizer = MuseNormalizer()
    _steered_turn(normalizer)
    normalizer.on_notification(
        "turn/completed", {"sessionId": "session", "turnId": "turn-a", "terminal": "completed"}
    )
    assert [event.type for event in normalizer.steer_rejected("steer-1")] == ["turn_completed"]


@pytest.mark.parametrize(
    "status,outcome",
    [
        ("completed", "success"),
        ("failed", "failure"),
        ("cancelled", "cancelled"),
        ("new-terminal-state", "unknown"),
    ],
)
def test_tool_terminal_preserves_native_outcome_and_output(status: str, outcome: str) -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "session"
    normalizer.begin_turn(uuid4())
    events = normalizer.on_notification(
        "item/completed",
        {
            "sessionId": "session",
            "item": {
                "itemId": "tool",
                "kind": "toolCall",
                "status": status,
                "tool": "bash",
                "visibleOutput": "command output",
            },
        },
    )
    completed = events[-1].model_dump(mode="json")
    assert completed["outcome"] == outcome
    assert completed["output_tail"] == "command output"
    # Official transcripts carry the name under ``tool`` (see fixtures).
    assert {event.model_dump(mode="json")["tool_name"] for event in events} == {"bash"}


@pytest.mark.parametrize(
    "left,right,expected",
    [
        ("1.0.3-R9.1", "1.0.3-R10.1", -1),
        ("1.0.4-R1.1", "1.0.3-R2198.1", 1),
        ("1.0.3-R2198.1", "1.0.3-R2198.1", 0),
    ],
)
def test_release_order_includes_numeric_build(left: str, right: str, expected: int) -> None:
    assert compare_versions(left, right) == expected


class Host:
    def __init__(self) -> None:
        self.frames: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.commands: list[dict[str, Any]] = []
        self.schema_version = 1
        self.fail_method: str | None = None
        self.session_id = "native-session"
        self.queued = False
        self.errors: list[dict[str, Any]] = []
        self.ack_command_id: str | None = None
        # The session keeps a set model, as Muse does.
        self.model: str | None = "default"

    async def emit(self, method: str, **params: Any) -> None:
        await self.frames.put(
            (json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n").encode()
        )

    async def write_stdin(self, data: bytes) -> None:
        frame = json.loads(data)
        self.commands.append(frame)
        if "id" not in frame or "method" not in frame:
            return
        method, params = frame["method"], frame["params"]
        if method not in {"initialize", "model/list", "approval/listPending"}:
            assert UUID(params["commandId"]).version == 7
        result: dict[str, Any] = {"status": "accepted"}
        if "commandId" in params:
            result["commandId"] = self.ack_command_id or params["commandId"]
        if method == "initialize":
            result = {"schema": {"version": self.schema_version}}
        elif method in {"session/start", "session/resume"}:
            result = {
                "session": {
                    "sessionId": self.session_id,
                    "workspaceRoot": "/tmp",
                    **({"modelId": self.model} if self.model else {}),
                }
            }
        elif method == "session/setModel":
            self.model = params["model"]["modelId"]
        elif method == "approval/listPending":
            result = {"approvals": [], "userInputs": []}
        elif method == "turn/start":
            result.update(
                turnId=params["commandId"], disposition="queued" if self.queued else "started"
            )
        response = {"jsonrpc": "2.0", "id": frame["id"], "result": result}
        if self.errors:
            response = {"jsonrpc": "2.0", "id": frame["id"], "error": self.errors.pop(0)}
        if method == self.fail_method:
            response = {
                "jsonrpc": "2.0",
                "id": frame["id"],
                "error": {"code": -1, "message": "rejected"},
            }
        await self.frames.put((json.dumps(response) + "\n").encode())
        if method == "turn/unqueue":
            await self.emit("turn/unqueued", sessionId=self.session_id, turnId=params["turnId"])

    async def stdout(self) -> AsyncIterator[bytes]:
        while (frame := await self.frames.get()) is not None:
            yield frame

    async def close_stdin(self) -> None:
        await self.frames.put(None)


async def start(
    monkeypatch: pytest.MonkeyPatch,
    *,
    resume: bool = False,
    adapter_factory: Callable[[], MuseAdapter] = MuseAdapter,
    host: Host | None = None,
    model: str | None = "default",
    session_model: str | None = None,
) -> tuple[MuseAdapter, Any, Host]:
    caps = HarnessCapabilities(
        kind=HarnessKind.MUSE,
        version="1.0.3-R2198.1",
        supports_resume=True,
        supports_steer=True,
        supports_interrupt=True,
    )

    async def probe(_config: HarnessConfiguration) -> HarnessCapabilities:
        return caps

    monkeypatch.setattr(adapter_module, "probe_muse", probe)
    adapter, host = adapter_factory(), host or Host()
    config = HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp", model=model)
    await adapter.probe(config)
    adapter.bind_process(cast(ProcessHandle, cast(object, host)))
    request = StartSessionRequest(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=config,
        launch=LaunchSnapshot(
            harness_version=caps.version,
            working_directory="/tmp",
            capabilities=caps,
            adapter_version="test",
        ),
    )
    if resume:
        session = await adapter.resume(
            ResumeSessionRequest(
                **request.model_dump(),
                native_session_id=host.session_id,
                session_model=session_model,
            )
        )
    else:
        session = await adapter.start(request)
    return adapter, session, host


async def test_create_resume_model_reset_steer_cancel_and_disconnect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, host = await start(monkeypatch, resume=True)
    try:
        turn = TurnRequest(turn_id=uuid4(), prompt="hello", model="other")
        await adapter.submit(session, turn)
        with pytest.raises(DomainError):
            await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="busy"))
        await adapter.submit(session, turn)
        assert sum(frame["method"] == "turn/start" for frame in host.commands) == 1
        await adapter.steer(session, SteerRequest(turn_id=turn.turn_id, prompt="focus"))
        await adapter.interrupt(session)
        await host.emit("turn/completed", sessionId=host.session_id, terminal="cancelled")
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_interrupted"
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
        changes = [
            frame["params"]["model"]["modelId"]
            for frame in host.commands
            if frame["method"] == "session/setModel"
        ]
        assert changes == ["other", "default"]
        await host.close_stdin()
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_outcome_unknown"
    finally:
        await adapter.close(session)


@pytest.mark.parametrize("resume", [False, True])
async def test_turn_model_is_undone_without_a_configured_model(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    # The session's own model, which Muse reports on start and resume, comes back.
    adapter, session, host = await start(monkeypatch, resume=resume, model=None)
    try:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello", model="other"))
        await host.emit("turn/completed", sessionId=host.session_id, terminal="completed")
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_completed"
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="next"))
        changes = [
            frame["params"]["model"]["modelId"]
            for frame in host.commands
            if frame["method"] == "session/setModel"
        ]
        assert changes == ["other", "default"]
    finally:
        await adapter.close(session)


def _model_changes(host: Host) -> list[str]:
    return [
        frame["params"]["model"]["modelId"]
        for frame in host.commands
        if frame["method"] == "session/setModel"
    ]


@pytest.mark.parametrize(
    ("model", "session_model", "resumed_model", "changes"),
    [
        # A configured model is switched back to and never recorded.
        ("default", None, None, ["default"]),
        ("spark", None, None, ["spark"]),
        # No configured model: the recorded one is what the session started on.
        (None, "default", "default", ["default"]),
        # The start recorded the model the alias resolved to; the alias is never recorded.
        ("spark", "muse-spark-1.3", "muse-spark-1.3", ["muse-spark-1.3"]),
    ],
    ids=["configured", "configured-alias", "recorded", "recorded-over-configured-alias"],
)
async def test_resume_switches_back_from_a_leftover_override(
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    session_model: str | None,
    resumed_model: str | None,
    changes: list[str],
) -> None:
    # The previous runtime ended with an override in place.
    host = Host()
    host.model = "leftover"
    adapter, session, host = await start(
        monkeypatch, resume=True, host=host, model=model, session_model=session_model
    )
    try:
        assert session.session_model == resumed_model
        assert _model_changes(host) == changes
        # The resume switched back; the next turn has nothing to undo.
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello"))
        assert _model_changes(host) == changes
    finally:
        await adapter.close(session)


async def test_resume_keeps_the_reported_model_when_muse_refuses_the_recorded_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A recorded model Muse retired would fail every turn that names none.
    host = Host()
    host.model = "leftover"
    host.fail_method = "session/setModel"
    adapter, session, host = await start(
        monkeypatch, resume=True, host=host, model=None, session_model="retired"
    )
    try:
        assert session.session_model == "leftover"
        host.fail_method = None
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello"))
        assert _model_changes(host) == ["retired"]
    finally:
        await adapter.close(session)


@pytest.mark.parametrize(
    ("model", "host_model", "session_model", "changes"),
    [
        # Muse named no model, so the proxy recorded none for a resume to
        # switch back to: close switches back to the configured model.
        ("default", None, None, ["other", "default"]),
        # A recorded model is one a resume switches back to: close leaves the override.
        (None, "default", "default", ["other"]),
    ],
    ids=["configured-unrecorded", "recorded"],
)
async def test_close_switches_back_only_from_an_override_no_resume_undoes(
    monkeypatch: pytest.MonkeyPatch,
    model: str | None,
    host_model: str | None,
    session_model: str | None,
    changes: list[str],
) -> None:
    host = Host()
    host.model = host_model
    adapter, session, host = await start(monkeypatch, model=model, host=host)
    try:
        assert session.session_model == session_model
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hello", model="other"))
        await host.emit("turn/completed", sessionId=host.session_id, terminal="completed")
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_completed"
    finally:
        await adapter.close(session)
    assert _model_changes(host) == changes


async def test_start_reports_the_model_the_session_runs_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Host()
    host.model = "muse-spark-1.3"
    adapter, session, host = await start(monkeypatch, model="spark", host=host)
    try:
        assert session.session_model == "muse-spark-1.3"
    finally:
        await adapter.close(session)


async def test_an_override_with_no_known_model_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Host()
    host.model = None
    adapter, session, host = await start(monkeypatch, model=None, host=host)
    try:
        with pytest.raises(DomainError, match="could not be undone"):
            await adapter.submit(
                session, TurnRequest(turn_id=uuid4(), prompt="hello", model="other")
            )
        assert not [frame for frame in host.commands if frame["method"] == "session/setModel"]
    finally:
        await adapter.close(session)


@pytest.mark.parametrize(
    "name,method",
    [
        ("approval-round-trip", "approval/requested"),
        ("userinput-answer-round-trip", "userInput/requested"),
    ],
)
@pytest.mark.parametrize("failed", [False, True])
async def test_official_interactions_round_trip(
    monkeypatch: pytest.MonkeyPatch, name: str, method: str, failed: bool
) -> None:
    adapter, session, host = await start(monkeypatch)
    try:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
        params: dict[str, Any] = next(
            frame["params"]
            for frame in fixture(name)
            if frame.get("method") in {method, method.removesuffix("ed")}
        )
        params = {
            **params,
            "sessionId": host.session_id,
            "turnId": next(
                frame["params"]["commandId"]
                for frame in host.commands
                if frame.get("method") == "turn/start"
            ),
        }
        await host.frames.put(
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 18,
                        "method": method.removesuffix("ed"),
                        "params": params,
                    }
                )
                + "\n"
            ).encode()
        )
        if method == "approval/requested":
            await host.emit(method, **params)
        interaction = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert isinstance(interaction, HarnessInteractionRequest)
        assert {"jsonrpc": "2.0", "id": 18, "result": {}} in host.commands
        if method == "approval/requested":
            request = interaction.payload.request
            assert isinstance(request, ApprovalRequestPayload)
            assert request.action == FileApprovalAction(
                path="/home/me/src/proj/Cargo.toml", operation=FileOperation.MODIFY
            )
            assert request.path == "/home/me/src/proj/Cargo.toml"
            assert request.operation is FileOperation.MODIFY
            assert request.command_args is None
            answer = InteractionAnswer(
                interaction_id=interaction.payload.interaction_id,
                decision=ApprovalDecision.ALLOW_ONCE,
            )
            command = "approval/decide"
        else:
            answer = InteractionAnswer(
                interaction_id=interaction.payload.interaction_id,
                answers={row["id"]: row["options"][0]["label"] for row in params["questions"]},
            )
            command = "userInput/answer"
        host.fail_method = command if failed else None
        outcomes = await asyncio.gather(
            adapter.answer_interaction(session, answer),
            adapter.answer_interaction(session, answer),
            return_exceptions=True,
        )
        if failed:
            assert all(isinstance(outcome, DomainError) for outcome in outcomes)
            host.fail_method = None
            with pytest.raises(DomainError):
                await adapter.answer_interaction(session, answer)
        else:
            assert outcomes == [None, None]
            await adapter.answer_interaction(session, answer)
        assert sum(frame.get("method") == command for frame in host.commands) == 1
        sent = host.commands[-1]
        assert sent["method"] == command
        if command == "approval/decide":
            assert sent["params"]["requirementId"] == params["currentRequirementId"]
            assert sent["params"]["choiceId"] == next(
                row["choiceId"]
                for row in params["availableChoices"]
                if row["decision"] == "approved"
            )
        else:
            assert (
                sent["params"]["answers"][0]["selectedLabel"]
                == params["questions"][0]["options"][0]["label"]
            )
        await host.emit(method, **params)
        await host.emit(
            "turn/completed",
            sessionId=host.session_id,
            turnId=params["turnId"],
            terminal="completed",
        )
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_completed"
    finally:
        await adapter.close(session)


@pytest.mark.parametrize(
    "subject,expected",
    [
        (
            {"kind": "shell", "command": "cargo test"},
            CommandApprovalAction.from_shell_line("cargo test"),
        ),
        (
            {"kind": "shell", "command": ["cargo", "test"]},
            CommandApprovalAction.from_argv(("cargo", "test")),
        ),
        (
            {"kind": "fileAccess", "path": "/tmp/a.txt", "access": "read"},
            FileApprovalAction(path="/tmp/a.txt", operation=FileOperation.READ),
        ),
        (
            {"kind": "fileAccess", "path": "/tmp/a.txt", "access": "write"},
            FileApprovalAction(path="/tmp/a.txt", operation=FileOperation.MODIFY),
        ),
        ({"kind": "fileAccess", "path": "/tmp/a.txt", "access": "append"}, None),
        ({"kind": "fileAccess", "access": "write"}, None),
        ({"kind": "shell", "command": ""}, None),
        ({"kind": "shell", "command": ["cargo", 1]}, None),
        ({"kind": "network", "host": "example.com", "port": 443}, None),
        ({"kind": "tool", "toolName": "web_fetch"}, None),
        ({}, None),
    ],
)
def test_approval_action_reads_only_the_structured_subject(
    subject: dict[str, Any], expected: object
) -> None:
    assert adapter_module._approval_action(subject) == expected


async def test_approval_without_a_structured_subject_stays_manual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, host = await start(monkeypatch)
    try:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
        native_turn_id = next(
            frame["params"]["commandId"]
            for frame in host.commands
            if frame.get("method") == "turn/start"
        )
        await host.emit(
            "approval/requested",
            sessionId=host.session_id,
            turnId=native_turn_id,
            approvalId="approval-1",
            toolName="bash",
            rawArgs='{"command":"rm -rf /"}',
            subject={"kind": "process"},
            currentRequirementId={"approvalId": "approval-1", "sourceIndex": 0},
            availableChoices=[{"choiceId": "allow_once", "decision": "approved"}],
        )
        interaction = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert isinstance(interaction, HarnessInteractionRequest)
        request = interaction.payload.request
        assert isinstance(request, ApprovalRequestPayload)
        assert request.summary == '{"command":"rm -rf /"}'
        assert request.action is None
        assert request.command_args is None and request.path is None
    finally:
        await adapter.close(session)


@pytest.mark.parametrize("interrupt_fails", [False, True])
async def test_cancelled_approval_aborts_it_and_interrupts_the_turn(
    monkeypatch: pytest.MonkeyPatch, interrupt_fails: bool
) -> None:
    adapter, session, host = await start(monkeypatch)
    if interrupt_fails:
        # Muse got the decision; an interrupt failure (e.g. the turn already
        # ended) must not fail the answer or its cached replay.
        host.fail_method = "turn/interrupt"
    try:
        await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="ask"))
        native_turn_id = next(
            frame["params"]["commandId"]
            for frame in host.commands
            if frame.get("method") == "turn/start"
        )
        await host.emit(
            "approval/requested",
            sessionId=host.session_id,
            turnId=native_turn_id,
            approvalId="approval-1",
            toolName="bash",
            subject={"kind": "shell", "command": "ls"},
            currentRequirementId={"approvalId": "approval-1", "sourceIndex": 0},
            availableChoices=[
                {"choiceId": "allow_once", "decision": "approved"},
                {"choiceId": "abort", "decision": "abort"},
            ],
        )
        interaction = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert isinstance(interaction, HarnessInteractionRequest)
        await adapter.answer_interaction(
            session,
            InteractionAnswer(
                interaction_id=interaction.payload.interaction_id,
                decision=ApprovalDecision.CANCEL,
            ),
        )
        methods = [frame.get("method") for frame in host.commands]
        assert methods[-2:] == ["approval/decide", "turn/interrupt"]
        decide = host.commands[-2]["params"]
        assert decide["choiceId"] == "abort"
        # A replay shares the original, successful outcome without resending.
        await adapter.answer_interaction(
            session,
            InteractionAnswer(
                interaction_id=interaction.payload.interaction_id,
                decision=ApprovalDecision.CANCEL,
            ),
        )
        assert [frame.get("method") for frame in host.commands] == methods
    finally:
        await adapter.close(session)


@pytest.mark.parametrize("mode", [None, "", "default"])
def test_default_mode_is_accepted(mode: str | None) -> None:
    require_default_mode(mode)


async def test_probe_rejects_a_mode_muse_cannot_apply() -> None:
    with pytest.raises(DomainError) as exc:
        await probe_muse(
            HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp", mode="plan")
        )
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("mode", "plan")


@pytest.mark.parametrize("resume", [False, True])
async def test_start_and_resume_reject_a_mode_muse_cannot_apply(
    monkeypatch: pytest.MonkeyPatch, resume: bool
) -> None:
    caps = HarnessCapabilities(kind=HarnessKind.MUSE, version="1.0.3-R2198.1")

    async def probe(_config: HarnessConfiguration) -> HarnessCapabilities:
        return caps

    monkeypatch.setattr(adapter_module, "probe_muse", probe)
    adapter, host = MuseAdapter(), Host()
    await adapter.probe(HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp"))
    adapter.bind_process(cast(ProcessHandle, cast(object, host)))
    request = StartSessionRequest(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=HarnessConfiguration(
            kind=HarnessKind.MUSE, working_directory="/tmp", mode="plan"
        ),
        launch=LaunchSnapshot(
            harness_version=caps.version,
            working_directory="/tmp",
            capabilities=caps,
            adapter_version="test",
        ),
    )
    with pytest.raises(DomainError) as exc:
        if resume:
            await adapter.resume(
                ResumeSessionRequest(**request.model_dump(), native_session_id=host.session_id)
            )
        else:
            await adapter.start(request)
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert (exc.value.details["setting"], exc.value.details["value"]) == ("mode", "plan")
    assert host.commands == []


async def test_protocol_mismatch_fails_closed() -> None:
    host = Host()
    host.schema_version = 2

    async def ignore(*_args: object) -> None:
        pass

    connection = MuseConnection(cast(ProcessHandle, cast(object, host)), ignore, ignore)
    try:
        with pytest.raises(DomainError, match="MSP v1"):
            await connection.initialize()
    finally:
        await connection.close()


async def test_command_ids_remain_ordered_through_clock_rollback_and_sequence_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def ignore(*_args: object) -> None:
        pass

    host = Host()
    connection = MuseConnection(cast(ProcessHandle, cast(object, host)), ignore, ignore)
    try:
        monkeypatch.setattr(connection_module.time, "time_ns", lambda: 1_000_000_000)
        ids = [UUID(connection.mint_command_id()) for _ in range(4097)]
        monkeypatch.setattr(connection_module.time, "time_ns", lambda: 900_000_000)
        ids.append(UUID(connection.mint_command_id()))
        assert all(identity.version == 7 for identity in ids)
        assert all(left.int < right.int for left, right in zip(ids, ids[1:], strict=False))
        assert ids[0].int >> 80 == 1000
        assert ids[-1].int >> 80 == 1001
    finally:
        await connection.close()


async def test_approval_server_request_is_only_a_receipt_acknowledgment() -> None:
    received: list[str] = []

    async def notification(name: str, _params: dict[str, Any]) -> None:
        received.append(name)

    async def disconnected(_message: str) -> None:
        pass

    host = Host()
    connection = MuseConnection(cast(ProcessHandle, cast(object, host)), notification, disconnected)
    try:
        await host.frames.put(
            (json.dumps({"jsonrpc": "2.0", "id": 18, "method": "approval/request"}) + "\n").encode()
        )
        await connection.request("model/list")
        assert {"jsonrpc": "2.0", "id": 18, "result": {}} in host.commands
        assert received == []
        await host.emit("approval/requested")
        await connection.request("model/list")
        assert received == ["approval/requested"]
    finally:
        await connection.close()


@pytest.mark.parametrize(
    "code,kind,retry",
    [
        (-32001, "overloaded", True),
        (-32031, "backpressured", True),
        (-32603, "internal", False),
        (-32001, "internal", False),
    ],
)
async def test_approval_command_retries_only_sdk_non_admission_errors(
    code: int, kind: str, retry: bool
) -> None:
    async def ignore(*_args: object) -> None:
        pass

    host = Host()
    host.errors = [
        {"code": code, "message": "not settled", "data": {"kind": kind, "retryable": True}}
    ]
    connection = MuseConnection(cast(ProcessHandle, cast(object, host)), ignore, ignore)
    try:
        params = {
            "sessionId": "session",
            "approvalId": "approval",
            "requirementId": {"approvalId": "approval", "sourceIndex": 0},
            "choiceId": "allow_once",
        }
        if retry:
            await connection.command("approval/decide", **params)
            first, second = host.commands
            assert first["params"] == second["params"]
            assert first["id"] != second["id"]
            host.commands.clear()
            host.errors = [{"code": code, "message": "still full", "data": {"kind": kind}}] * 3
            with pytest.raises(DomainError, match="still full"):
                await connection.command("approval/decide", **params)
            assert len(host.commands) == 3
            assert len({row["params"]["commandId"] for row in host.commands}) == 1
        else:
            with pytest.raises(DomainError, match="not settled"):
                await connection.command("approval/decide", **params)
            assert len(host.commands) == 1
    finally:
        await connection.close()


async def test_approval_acknowledgment_must_echo_its_command() -> None:
    async def ignore(*_args: object) -> None:
        pass

    host = Host()
    host.ack_command_id = str(uuid4())
    connection = MuseConnection(cast(ProcessHandle, cast(object, host)), ignore, ignore)
    try:
        with pytest.raises(DomainError, match="commandId mismatch"):
            await connection.command("approval/decide", approvalId="approval")
        assert len(host.commands) == 1
    finally:
        await connection.close()


async def test_interrupt_reclaims_native_queued_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter, session, host = await start(monkeypatch)
    try:
        host.queued = True
        turn = TurnRequest(turn_id=uuid4(), prompt="queued behind native continuation")
        await adapter.submit(session, turn)
        assert adapter._normalizer.is_queued
        assert not await adapter.steer(session, SteerRequest(turn_id=turn.turn_id, prompt="later"))
        await adapter.interrupt(session)
        event = await asyncio.wait_for(anext(adapter.events(session)), 1)
        assert getattr(event, "type", None) == "turn_interrupted"
        assert host.commands[-1]["method"] == "turn/unqueue"
    finally:
        await adapter.close(session)


async def test_turn_started_before_queued_admit_stays_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    adapter, session, host = await start(monkeypatch)
    try:
        turn = TurnRequest(turn_id=uuid4(), prompt="raced start")
        original_command = adapter._connection.command  # type: ignore[union-attr]

        async def command_with_early_start(method: str, **params: Any) -> dict[str, Any]:
            if method == "turn/start":
                native_turn_id = cast(str, params["commandId"])
                await adapter._notification(
                    "turn/started",
                    {"sessionId": session.native_session_id, "turnId": native_turn_id},
                )
                return {
                    "status": "accepted",
                    "disposition": "queued",
                    "turnId": native_turn_id,
                    "commandId": native_turn_id,
                }
            return await original_command(method, **params)

        monkeypatch.setattr(adapter._connection, "command", command_with_early_start)
        await adapter.submit(session, turn)
        assert not adapter._normalizer.is_queued
        assert await adapter.steer(session, SteerRequest(turn_id=turn.turn_id, prompt="steer now"))
        await adapter.interrupt(session)
        assert host.commands[-1]["method"] == "turn/interrupt"
    finally:
        await adapter.close(session)


def test_normalizer_queued_admission_transitions_to_running_on_turn_started() -> None:
    normalizer = MuseNormalizer()
    normalizer.session_id = "s-1"
    normalizer.begin_turn(uuid4())
    assert not normalizer.is_queued

    normalizer.mark_admitted("t-1", queued=True)
    assert normalizer.is_queued

    normalizer.on_notification("turn/started", {"sessionId": "s-1", "turnId": "t-1"})
    assert not normalizer.is_queued


def test_yolo_changes_host_sandbox_only_when_requested() -> None:
    config = HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp")
    assert build_argv(config) == ("serve",)
    assert build_argv(config.model_copy(update={"yolo": True})) == (
        "serve",
        "--disable-sandbox",
        "--trust-workspace",
    )


def _mcp_config(**overrides: object) -> HarnessConfiguration:
    fields: dict[str, object] = {
        "kind": HarnessKind.MUSE,
        "working_directory": "/tmp",
        "mcp_servers": (
            HarnessMcpServer(
                name="agentbahn_memory",
                url="http://host.docker.internal:8001/mcp/projects/7/memory",
                headers=(HarnessMcpHeader(name="Authorization", value="Bearer tok"),),
            ),
        ),
    }
    fields.update(overrides)
    return HarnessConfiguration.model_validate(fields)


def test_settings_merge_mcp_servers_over_saved_settings() -> None:
    base = {
        "schema_version": 1,
        "model": "muse-spark-1.2",
        "mcp_servers": {"kept": {"transport": "stdio", "command": "keep-me"}},
    }

    merged = settings_with_mcp_servers(base, _mcp_config())

    assert merged["model"] == "muse-spark-1.2"
    assert merged["mcp_servers"] == {
        "kept": {"transport": "stdio", "command": "keep-me"},
        "agentbahn_memory": {
            "transport": "streamable_http",
            "url": "http://host.docker.internal:8001/mcp/projects/7/memory",
            "headers": {"Authorization": "Bearer tok"},
        },
    }
    assert settings_with_mcp_servers({}, _mcp_config())["schema_version"] == 1


def test_render_config_dir_links_credentials_and_writes_private_settings(
    tmp_path: Path,
) -> None:
    base = tmp_path / "base" / "muse"
    base.mkdir(parents=True)
    (base / "settings.json").write_text(
        json.dumps({"schema_version": 1, "tui": {"theme": "dark"}}), encoding="utf-8"
    )
    (base / "auth.json").write_text('{"token": "secret"}', encoding="utf-8")
    (base / "AGENTS.md").write_text("Use rtk.\n", encoding="utf-8")

    xdg_root = render_config_dir(_mcp_config(), base=base, root=tmp_path)

    muse_dir = xdg_root / "muse"
    settings = json.loads((muse_dir / "settings.json").read_text(encoding="utf-8"))
    assert settings["tui"] == {"theme": "dark"}
    assert "agentbahn_memory" in settings["mcp_servers"]
    # A refresh the CLI writes in place reaches the host's own login.
    (muse_dir / "auth.json").write_text('{"token": "refreshed"}', encoding="utf-8")
    assert (base / "auth.json").read_text(encoding="utf-8") == '{"token": "refreshed"}'
    # The personal rules carry RTK's rules into hosts with MCP servers.
    assert (muse_dir / "AGENTS.md").read_text(encoding="utf-8") == "Use rtk.\n"
    assert not (muse_dir / "trust.json").exists()
    if sys.platform != "win32":
        assert oct((muse_dir / "settings.json").stat().st_mode & 0o777) == "0o600"
    # Base settings are never touched.
    assert "mcp_servers" not in json.loads((base / "settings.json").read_text(encoding="utf-8"))

    remove_config_dir(xdg_root)
    assert not xdg_root.exists()
    assert (base / "auth.json").is_file()


async def test_adapter_environment_points_host_at_private_config_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home-config"))
    monkeypatch.setattr(config_dir_module.tempfile, "gettempdir", lambda: str(tmp_path))
    adapter = MuseAdapter()
    plain = HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp")

    assert adapter.build_environment(plain) == {}

    environment = adapter.build_environment(_mcp_config())
    xdg_root = Path(environment["XDG_CONFIG_HOME"])
    assert xdg_root.parent == tmp_path
    assert xdg_root.name.startswith("tth-muse-config-")
    settings = json.loads((xdg_root / "muse" / "settings.json").read_text(encoding="utf-8"))
    assert settings["mcp_servers"]["agentbahn_memory"]["transport"] == "streamable_http"

    await adapter.close(
        HarnessSession(
            conversation_id=uuid4(),
            binding_id=uuid4(),
            kind=HarnessKind.MUSE,
            native_session_id="s",
        )
    )
    assert not xdg_root.exists()


@pytest.mark.asyncio
async def test_an_unsupported_platform_is_named_before_a_missing_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("TALKTOHARNESSES_MUSE_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr("tth_muse.shared.cli_command.sys.platform", "darwin")

    with pytest.raises(DomainError) as exc:
        await probe_muse(HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp"))

    assert public_message(exc.value.code, details=exc.value.details) == (
        "Muse is not supported on darwin; supported platforms: linux"
    )


@pytest.mark.asyncio
async def test_a_cli_that_cannot_be_started_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    def installed(_kind: HarnessKind) -> Path:
        return Path("/home/alice/bin/muse")

    async def cannot_launch(*_args: object, **_kwargs: object) -> None:
        raise OSError("Exec format error")

    monkeypatch.delenv("TALKTOHARNESSES_MUSE_EXECUTABLE", raising=False)
    monkeypatch.setattr("tth_muse.shared.cli_command.resolve_kind_executable", installed)
    monkeypatch.setattr(
        "tth_muse.shared.process_tree.asyncio.create_subprocess_exec", cannot_launch
    )

    with pytest.raises(DomainError) as exc:
        await probe_muse(HarnessConfiguration(kind=HarnessKind.MUSE, working_directory="/tmp"))

    assert exc.value.code is ErrorCode.INVALID_EXECUTABLE
    assert public_message(exc.value.code, details=exc.value.details) == (
        "the muse CLI was found but could not be started"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        (
            "echo secret-output >&2; exit 3",
            "the Muse CLI failed when asked for its version; "
            "check that it runs where the harness runs",
        ),
        (
            "echo secret-output; echo more",
            "the installed Muse version could not be read; "
            "install a release that TalkToHarnesses supports",
        ),
    ],
)
async def test_a_cli_without_a_usable_version_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str, expected: str
) -> None:
    cli = tmp_path / "cli"
    cli.write_text(f"#!/bin/sh\n{script}\n")
    cli.chmod(0o755)
    monkeypatch.setenv("TALKTOHARNESSES_MUSE_EXECUTABLE", str(cli))

    with pytest.raises(DomainError) as exc:
        await probe_muse(
            HarnessConfiguration(kind=HarnessKind.MUSE, working_directory=str(tmp_path))
        )

    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert public_message(exc.value.code, details=exc.value.details) == expected
