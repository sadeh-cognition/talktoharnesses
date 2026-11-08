"""RemoteHarnessAdapter wire-contract tests against an in-process fake split."""

from __future__ import annotations

import asyncio
import json
import logging
import typing
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import BaseModel, ValidationError, create_model
from tth_types.adapter import HarnessSession as WireSession
from tth_types.enums import ErrorCode, HarnessKind, InteractionKind
from tth_types.errors import DomainError
from tth_types.events import InteractionRequestedPayload, TurnStartedPayload, UsageUpdatedPayload
from tth_types.harness import (
    ApprovalRequestPayload,
    HarnessCapabilities,
    HarnessConfiguration,
    HarnessMcpServer,
    InteractionAnswer,
    LaunchSnapshot,
    VersionAdvisory,
)
from tth_types.process import ProcessEvent, ProcessExitedEvent
from tth_types.sandbox import SandboxPolicyRef
from tth_types.split_api import (
    CreateSessionRequest,
    HarnessEventFrame,
    InteractionFrame,
    ProbeRequest,
    ProbeResponse,
    ProcessFrame,
    ProcessSnapshot,
    SessionCreated,
    SplitError,
)

from talktoharnesses.domain.models import SplitStreamCursor
from talktoharnesses.providers.adapter import (
    HarnessInteractionRequest,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from talktoharnesses.remote.adapter import (
    RemoteHarnessAdapter,
    SplitDeliveryUncertain,
    _raise_split_error,
    _split_wire_json,
)
from talktoharnesses.remote.handle import RemoteProcessHandle
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import SplitEndpoint
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupOutcome
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager


class FakeSplit:
    """Minimal in-process split service behind an httpx.MockTransport."""

    def __init__(self, *, kind: HarnessKind = HarnessKind.CLAUDE, pid: int | None = None) -> None:
        self.kind = kind
        self.pid = pid
        self.requests: list[tuple[str, str, Any]] = []
        self.session_id = uuid4()
        self.sse_frames: list[tuple[str, str]] = []
        self.event_stream: httpx.AsyncByteStream | None = None
        self.headers_seen: list[dict[str, str]] = []
        # The event stream's refusal (HTTP status, split error code), if any.
        self.events_error: tuple[int, str] | None = None
        # Query parameters of each event stream request.
        self.event_params: list[dict[str, str]] = []
        # Session request fields this split's image predates and so refuses.
        self.stale_fields: frozenset[str] = frozenset()

    def capabilities(self) -> HarnessCapabilities:
        return HarnessCapabilities(kind=self.kind, version="1.2.3", supports_resume=True)

    def launch(self) -> LaunchSnapshot:
        return LaunchSnapshot(
            resolved_executable="/opt/harness/bin/tool" if self.pid is not None else None,
            harness_version="1.2.3",
            working_directory="/work",
            adapter_version="split-1",
            capabilities=self.capabilities(),
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = request.content.decode() if request.content else ""
        self.requests.append((request.method, path, json.loads(body) if body else None))
        self.headers_seen.append(dict(request.headers))
        if path == "/v1/probe":
            ProbeRequest.model_validate_json(body)
            probe = ProbeResponse(
                capabilities=self.capabilities(),
                launch=self.launch(),
                advisory=VersionAdvisory(
                    status="verified",
                    probed_version="1.2.3",
                    floor_version="1.0.0",
                    latest_verified="1.2.3",
                ),
            )
            return httpx.Response(200, content=probe.model_dump_json())
        if path == "/v1/sessions" and request.method == "POST":
            if self.stale_fields:
                stale = create_model(  # type: ignore[call-overload]
                    "CreateSessionRequest",
                    __config__=CreateSessionRequest.model_config,
                    **{
                        name: (field.annotation, field)
                        for name, field in CreateSessionRequest.model_fields.items()
                        if name not in self.stale_fields
                    },
                )
                try:
                    stale.model_validate_json(body)
                except ValidationError as exc:
                    error = SplitError(code="validation_error", message=str(exc))
                    return httpx.Response(422, content=error.model_dump_json())
            create = CreateSessionRequest.model_validate_json(body)
            self.session_id = create.session_id
            created = SessionCreated(
                session_id=create.session_id,
                session=WireSession(
                    conversation_id=create.conversation_id,
                    binding_id=create.binding_id,
                    kind=self.kind,
                    native_session_id="native-1",
                    metadata={"split_session_id": str(create.session_id)},
                ),
                launch=self.launch(),
                pid=self.pid,
            )
            return httpx.Response(201, content=created.model_dump_json())
        if path.endswith("/events"):
            self.event_params.append(dict(request.url.params))
            if self.events_error is not None:
                status, code = self.events_error
                error = SplitError(code=code, message="refused")
                return httpx.Response(status, content=error.model_dump_json())
            if self.event_stream is not None:
                return httpx.Response(
                    200, stream=self.event_stream, headers={"Content-Type": "text/event-stream"}
                )
            first_id = int(request.url.params.get("after", "0")) + 1
            payload = b"".join(
                f"event: {name}\nid: {i}\ndata: {data}\n\n".encode()
                for i, (name, data) in enumerate(self.sse_frames, start=first_id)
            )
            return httpx.Response(
                200, content=payload, headers={"Content-Type": "text/event-stream"}
            )
        if path.endswith("/turns") or path.endswith("/interrupt") or path.endswith("/answers"):
            return httpx.Response(204)
        if path.endswith("/steer"):
            return httpx.Response(200, content='{"accepted": true}')
        if path.endswith("/terminate"):
            return httpx.Response(204)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(
            404, content=SplitError(code="not_found", message="nope").model_dump_json()
        )


class _Endpoints:
    def __init__(self) -> None:
        self.calls = 0
        self.required_paths: tuple[str, ...] | None = None

    async def endpoint(
        self,
        kind: HarnessKind,
        required_paths: tuple[str, ...] = (),
    ) -> SplitEndpoint:
        self.calls += 1
        self.required_paths = required_paths
        return SplitEndpoint(base_url="http://split.test", token="tok-1")


def _adapter(
    split: FakeSplit, *, sleep: Callable[[float], Awaitable[None]] | None = None
) -> RemoteHarnessAdapter:
    transport = httpx.MockTransport(split.handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    return RemoteHarnessAdapter(
        split.kind,
        _Endpoints(),
        adapter_version="proxy-1",
        client_factory=_Client,
        sleep=asyncio.sleep if sleep is None else sleep,
    )


def _config() -> HarnessConfiguration:
    return HarnessConfiguration(kind=HarnessKind.CLAUDE, working_directory="/work")


def _start_request() -> StartSessionRequest:
    split_launch = LaunchSnapshot(
        resolved_executable=None,
        harness_version="1.2.3",
        working_directory="/work",
        adapter_version="proxy-1",
        capabilities=HarnessCapabilities(kind=HarnessKind.CLAUDE, version="1.2.3"),
    )
    return StartSessionRequest(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        configuration=_config(),
        launch=split_launch,
    )


async def test_probe_passes_workspace_paths_to_endpoint_provider() -> None:
    split = FakeSplit()
    transport = httpx.MockTransport(split.handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    endpoints = _Endpoints()
    adapter = RemoteHarnessAdapter(
        split.kind,
        endpoints,
        adapter_version="proxy-1",
        client_factory=_Client,
    )
    await adapter.probe(
        HarnessConfiguration(
            kind=HarnessKind.CLAUDE,
            working_directory="/work",
            workspace_roots=("/work-extra",),
        )
    )
    assert endpoints.required_paths == ("/work", "/work-extra")


class _ProvisioningEndpoints(_Endpoints):
    """An endpoint provider with a sandbox to run workspace setup in."""

    def __init__(self) -> None:
        super().__init__()
        self.setups: list[tuple[HarnessKind, str]] = []

    async def prepare_workspace(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        redaction_patterns: tuple[str, ...] = (),
        on_started: Any = None,
    ) -> WorkspaceSetupOutcome:
        self.setups.append((kind, working_directory))
        return WorkspaceSetupOutcome(status="absent", working_directory=working_directory)


async def test_prepare_workspace_sets_up_the_directory_it_is_given() -> None:
    endpoints = _ProvisioningEndpoints()
    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, endpoints, adapter_version="proxy-1")
    configuration = HarnessConfiguration(
        kind=HarnessKind.CLAUDE, working_directory="/work", workspace_roots=("/companion",)
    )

    outcome = await adapter.prepare_workspace(configuration, working_directory="/companion")

    assert endpoints.setups == [(HarnessKind.CLAUDE, "/companion")]
    assert outcome is not None
    assert outcome.working_directory == "/companion"
    # The sandbox it runs in must mount the harness's whole workspace.
    assert endpoints.required_paths == ("/work", "/companion")


async def test_probe_refuses_a_tier_the_model_does_not_offer() -> None:
    """Every probe, the harness's and each launch's, passes through here."""
    split = FakeSplit(kind=HarnessKind.CODEX)
    adapter = _adapter(split)
    with pytest.raises(DomainError) as exc:
        await adapter.probe(
            HarnessConfiguration(
                kind=HarnessKind.CODEX, working_directory="/work", service_tier="priority"
            )
        )
    assert exc.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert exc.value.details == {"service_tier": "priority", "advertised_service_tiers": []}


async def test_probe_caches_launch_and_advisory() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    adapter.set_redaction_patterns(("secret",))
    caps = await adapter.probe(_config())
    assert caps.version == "1.2.3"
    launch = adapter.last_probe_launch()
    assert launch is not None and launch.adapter_version == "split-1"
    advisory = adapter.last_probe_advisory()
    assert advisory is not None and advisory.status == "verified"
    method, path, body = split.requests[0]
    assert (method, path) == ("POST", "/v1/probe")
    assert body["redaction_patterns"] == ["secret"]
    assert body["adapter_version"] == "proxy-1"
    assert split.headers_seen[0]["x-tth-split-token"] == "tok-1"


async def test_start_sends_seen_sets_and_creates_handle() -> None:
    split = FakeSplit(pid=4242)
    adapter = _adapter(split)
    adapter.import_seen(frozenset({"n1"}), frozenset({"o1"}))
    session = await adapter.start(_start_request())
    assert session.native_session_id == "native-1"
    assert adapter.process_handle is not None
    assert adapter.process_handle.pid == 4242
    _, _, body = split.requests[0]
    assert body["mode"] == "start"
    assert body["seen_native_ids"] == ["n1"]
    assert body["seen_stream_offsets"] == ["o1"]
    # Split images built before the session model refuse it, even a null one.
    assert "session_model" not in body


async def test_sdk_managed_split_has_no_handle() -> None:
    split = FakeSplit(pid=None)
    adapter = _adapter(split)
    await adapter.start(_start_request())
    assert adapter.process_handle is None


async def test_resume_sends_the_native_session_and_its_model_in_body() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    request = _start_request()
    await adapter.resume(
        ResumeSessionRequest(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id="native-9",
            launch=request.launch,
            session_model="model-1",
        )
    )
    _, _, body = split.requests[0]
    assert body["mode"] == "resume"
    assert body["native_session_id"] == "native-9"
    assert body["session_model"] == "model-1"


async def test_resume_on_a_split_image_that_predates_session_models_sends_none() -> None:
    """A stale split image refuses the field; the resume goes ahead without it
    instead of failing over to a handoff."""
    split = FakeSplit()
    split.stale_fields = frozenset({"session_model"})
    adapter = _adapter(split)
    request = _start_request()
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id="native-9",
            launch=request.launch,
            session_model="model-1",
        )
    )
    assert session.native_session_id == "native-1"
    sent = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert [body.get("session_model") for body in sent] == ["model-1", None]
    assert "session_model" not in sent[1]


async def test_a_split_refusing_another_field_is_not_retried() -> None:
    split = FakeSplit()
    split.stale_fields = frozenset({"seen_native_ids"})
    adapter = _adapter(split)
    adapter.import_seen(frozenset({"n1"}), frozenset())
    request = _start_request()
    with pytest.raises(DomainError, match="extra_forbidden"):
        await adapter.resume(
            ResumeSessionRequest(
                conversation_id=request.conversation_id,
                binding_id=request.binding_id,
                configuration=request.configuration,
                native_session_id="native-9",
                launch=request.launch,
                session_model="model-1",
            )
        )
    assert len([path for _method, path, _body in split.requests if path == "/v1/sessions"]) == 1


def _nullable_fields_without_none_default(model: type[BaseModel]) -> list[str]:
    found: list[str] = []
    for name, field in model.model_fields.items():
        if type(None) in typing.get_args(field.annotation) and (
            field.is_required() or field.default is not None
        ):
            found.append(f"{model.__name__}.{name}")
        for arg in (field.annotation, *typing.get_args(field.annotation)):
            for nested in (arg, *typing.get_args(arg)):
                if isinstance(nested, type) and issubclass(nested, BaseModel):
                    found.extend(_nullable_fields_without_none_default(nested))
    return found


def test_split_requests_leave_out_only_fields_that_default_to_none() -> None:
    """Null fields stay off the wire so stale split images read requests that
    leave a newer field unset; a split that knows the field must read the
    same request, so every nullable field has to default to None."""
    assert _nullable_fields_without_none_default(ProbeRequest) == []
    assert _nullable_fields_without_none_default(CreateSessionRequest) == []


async def test_events_stream_updates_seen_mirror_and_routes_process_frames() -> None:
    split = FakeSplit(pid=99)
    turn_id = uuid4()
    split.sse_frames = [
        (
            "harness_event",
            HarnessEventFrame(
                item=TurnStartedPayload(turn_id=turn_id),
                new_native_ids=("n-1",),
            ).model_dump_json(),
        ),
        (
            "interaction",
            InteractionFrame(
                payload=InteractionRequestedPayload(
                    turn_id=turn_id,
                    interaction_id=uuid4(),
                    kind=InteractionKind.APPROVAL,
                    request=ApprovalRequestPayload(tool_name="bash"),
                ),
                provider_correlation={"tool_name": "bash"},
                new_native_ids=("n-2",),
            ).model_dump_json(),
        ),
        (
            "process",
            ProcessFrame(
                event=ProcessExitedEvent(process_id=uuid4(), exit_code=0),
                snapshot=ProcessSnapshot(pid=99, returncode=0),
            ).model_dump_json(),
        ),
        (
            "harness_event",
            HarnessEventFrame(
                item=UsageUpdatedPayload(turn_id=turn_id, input_tokens=5),
            ).model_dump_json(),
        ),
        ("end", '{"reason": "closed"}'),
    ]
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    items: list[Any] = []
    async for item in adapter.events(session):
        items.append(item)
        # Mirror must be updated before the item is yielded.
        seen, _ = adapter.export_seen()
        if isinstance(item, TurnStartedPayload):
            assert "n-1" in seen
        if isinstance(item, HarnessInteractionRequest):
            assert "n-2" in seen

    assert [type(i).__name__ for i in items] == [
        "TurnStartedPayload",
        "HarnessInteractionRequest",
        "UsageUpdatedPayload",
    ]
    handle = adapter.process_handle
    assert handle is not None
    assert handle.returncode == 0
    process_events = [event async for event in handle.events()]
    assert isinstance(process_events[0], ProcessExitedEvent)


@pytest.mark.parametrize("read_error", [False, True])
async def test_broken_event_stream_preserves_delivered_frames_and_closes_process_stream(
    read_error: bool,
) -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    frame = HarnessEventFrame(item=event, new_native_ids=("delivered",)).model_dump_json()

    class BrokenStream(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield f"event: harness_event\ndata: {frame}\n\n".encode()
            yield b'event: harness_event\ndata: {"new_native_ids": ["incomplete"]'
            if read_error:
                raise httpx.ReadError("connection reset mid-frame")

        async def aclose(self) -> None:
            self.closed = True

    split = FakeSplit(pid=99)
    stream = BrokenStream()
    split.event_stream = stream
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    try:
        assert [item async for item in adapter.events(session)] == [event]
        assert adapter.export_seen() == (frozenset({"delivered"}), frozenset())
        assert stream.closed
        handle = adapter.process_handle
        assert handle is not None

        async def process_events(handle: RemoteProcessHandle) -> list[ProcessEvent]:
            return [event async for event in handle.events()]

        assert await asyncio.wait_for(process_events(handle), timeout=1) == []
        # Losing the transport is not evidence that the process exited successfully.
        assert handle.returncode is None
        assert not handle.forced
        assert sum(path.endswith("/events") for _, path, _ in split.requests) == 1
    finally:
        await adapter.close(session)


def _event_frames(*items: object) -> list[tuple[str, str]]:
    return [
        ("harness_event", HarnessEventFrame(item=item).model_dump_json())  # type: ignore[arg-type]
        for item in items
    ]


async def test_split_cursor_follows_the_frames_read() -> None:
    split = FakeSplit()
    turn_id = uuid4()
    split.sse_frames = _event_frames(
        TurnStartedPayload(turn_id=turn_id), TurnStartedPayload(turn_id=turn_id)
    )
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    cursor = SplitStreamCursor(binding_id=session.binding_id, session_id=split.session_id)
    assert adapter.split_cursor() == cursor

    items = [item async for item in adapter.events(session)]

    assert len(items) == 2
    assert adapter.split_cursor() == cursor.model_copy(update={"frame_id": 2})
    assert split.event_params == [{}]


async def test_reattach_streams_only_the_frames_after_the_cursor() -> None:
    split = FakeSplit()
    turn_id = uuid4()
    split.sse_frames = _event_frames(TurnStartedPayload(turn_id=turn_id))
    split_session_id = uuid4()
    split.session_id = split_session_id
    adapter = _adapter(split)
    session = WireSession(
        conversation_id=uuid4(), binding_id=uuid4(), kind=split.kind, native_session_id="n"
    )
    cursor = SplitStreamCursor(
        binding_id=session.binding_id, session_id=split_session_id, frame_id=5
    )

    await adapter.reattach(session, configuration=_config(), cursor=cursor)
    # Reattach opens the replay stream itself; the event pump then reads it.
    assert split.event_params == [{"after": "5"}]
    assert adapter.split_cursor() == cursor
    items = [item async for item in adapter.events(session)]

    assert len(items) == 1
    assert split.event_params == [{"after": "5"}]
    # No session was created: the split session that outlived the proxy is reused.
    assert ("POST", "/v1/sessions") not in [(m, p) for m, p, _ in split.requests]
    assert adapter.split_cursor() == cursor.model_copy(update={"frame_id": 6})


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, ErrorCode.NOT_FOUND), (409, ErrorCode.INVALID_CURSOR)],
    ids=["session-gone", "cursor-not-replayable"],
)
async def test_reattach_refuses_a_missing_or_stale_split_session(
    status: int, code: ErrorCode
) -> None:
    split = FakeSplit()
    split_session_id = uuid4()
    split.session_id = split_session_id
    split.events_error = (status, code.value)
    adapter = _adapter(split)
    session = WireSession(conversation_id=uuid4(), binding_id=uuid4(), kind=split.kind)
    cursor = SplitStreamCursor(
        binding_id=session.binding_id, session_id=split_session_id, frame_id=5
    )

    with pytest.raises(DomainError) as exc:
        await adapter.reattach(session, configuration=_config(), cursor=cursor)

    assert exc.value.code is code
    # The rollback still closes the split session, so its harness stops.
    await adapter.close(session)
    assert ("DELETE", f"/v1/sessions/{split_session_id}") in [(m, p) for m, p, _ in split.requests]


async def test_unary_operations_round_trip() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    await adapter.submit(session, TurnRequest(turn_id=uuid4(), prompt="hi"))
    assert await adapter.steer(session, SteerRequest(turn_id=uuid4(), prompt="left"))
    await adapter.interrupt(session)
    await adapter.answer_interaction(session, InteractionAnswer(interaction_id=uuid4()))
    await adapter.close(session)
    methods = [(m, p.rsplit("/", 1)[-1]) for m, p, _ in split.requests[1:]]
    assert methods == [
        ("POST", "turns"),
        ("POST", "steer"),
        ("POST", "interrupt"),
        ("POST", "answers"),
        ("DELETE", str(split.session_id)),
    ]
    # close is idempotent — a second close issues no request.
    count = len(split.requests)
    await adapter.close(session)
    assert len(split.requests) == count


async def test_split_error_round_trips_to_domain_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error = SplitError(
            code=ErrorCode.PROVIDER_INCOMPATIBLE.value,
            message="resume_unsupported",
            details={"conversation_id": "c1"},
        )
        return httpx.Response(409, content=error.model_dump_json())

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, _Endpoints(), client_factory=_Client)
    with pytest.raises(DomainError) as excinfo:
        await adapter.probe(_config())
    assert excinfo.value.code is ErrorCode.PROVIDER_INCOMPATIBLE
    assert excinfo.value.message == "resume_unsupported"
    assert excinfo.value.details == {"conversation_id": "c1"}


async def test_unknown_split_error_code_keeps_message_and_details() -> None:
    """A split's request-validation 422 must surface its pydantic message."""

    def handler(request: httpx.Request) -> httpx.Response:
        error = SplitError(
            code="validation_error",
            message="session_id: Extra inputs are not permitted",
            details={"field": "session_id"},
        )
        return httpx.Response(422, content=error.model_dump_json())

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, _Endpoints(), client_factory=_Client)
    with pytest.raises(DomainError) as excinfo:
        await adapter.probe(_config())
    assert excinfo.value.code is ErrorCode.PROTOCOL_ERROR
    assert "session_id: Extra inputs are not permitted" in excinfo.value.message
    assert "validation_error" in excinfo.value.message
    assert excinfo.value.details == {
        "field": "session_id",
        "status": 422,
        "split_code": "validation_error",
    }


@pytest.mark.parametrize(
    ("code", "level", "quoted"),
    [
        (ErrorCode.PROVIDER_INCOMPATIBLE.value, logging.WARNING, True),
        # A request-validation message quotes the request body.
        ("validation_error", logging.WARNING, False),
        # Closing a session the split already dropped is expected.
        (ErrorCode.NOT_FOUND.value, logging.DEBUG, True),
    ],
)
def test_split_errors_are_logged_without_request_text(
    caplog: pytest.LogCaptureFixture, code: str, level: int, quoted: bool
) -> None:
    message = (
        "1 validation error for TurnRequest\nprompt\n  Input should be a valid string "
        "[type=string_type, input_value='secret, input_type=prompt', input_type=list]"
    )
    error = SplitError(code=code, message=message)
    caplog.set_level(logging.DEBUG, logger="talktoharnesses.remote.adapter")
    with pytest.raises(DomainError) as raised:
        _raise_split_error(httpx.Response(422, content=error.model_dump_json()))
    [record] = caplog.records
    assert record.levelno == level
    assert code in record.getMessage()
    # Callers log the raised error's message with a traceback, too.
    for text in (record.getMessage(), str(raised.value)):
        assert ("secret" in text) is quoted
        # What diagnoses the drift stays: the field and the error type.
        assert "prompt" in text and "type=string_type" in text


async def test_non_json_split_error_is_generic_protocol_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, content=b"<html>bad gateway</html>")

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, _Endpoints(), client_factory=_Client)
    with pytest.raises(DomainError) as excinfo:
        await adapter.probe(_config())
    assert excinfo.value.code is ErrorCode.PROTOCOL_ERROR
    assert excinfo.value.message == "split returned HTTP 502"
    assert excinfo.value.details == {"status": 502}


class _AnswerSplit(FakeSplit):
    """A split session behind a gateway that answers ``/answers`` with the
    scripted responses, one per attempt; other requests succeed."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        super().__init__()
        self.responses = list(responses)
        self.answer_attempts = 0
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/answers"):
            return super().handler(request)
        self.answer_attempts += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def answer(self) -> None:
        adapter = _adapter(self, sleep=self.sleep)
        session = await adapter.start(_start_request())
        await adapter.answer_interaction(session, InteractionAnswer(interaction_id=uuid4()))


def _gateway_failure() -> httpx.Response:
    return httpx.Response(502, content=b"<html>bad gateway</html>")


def _no_pending_interaction() -> httpx.Response:
    error = SplitError(
        code=ErrorCode.INVALID_STATE.value, message="no pending interaction for answer"
    )
    return httpx.Response(409, content=error.model_dump_json())


async def test_an_answer_the_gateway_failed_to_forward_is_sent_again() -> None:
    split = _AnswerSplit(_gateway_failure(), httpx.Response(204))

    await split.answer()

    assert split.answer_attempts == 2
    assert split.sleeps == [0.2]


async def test_an_answer_an_earlier_attempt_delivered_is_not_refused() -> None:
    split = _AnswerSplit(httpx.ReadError("connection reset"), httpx.Response(204))

    await split.answer()

    assert split.answer_attempts == 2


@pytest.mark.parametrize("message", ["Muse approval decision is unavailable", "invalid session"])
async def test_invalid_state_after_transport_uncertainty_is_still_a_failure(message: str) -> None:
    error = SplitError(code=ErrorCode.INVALID_STATE.value, message=message)
    split = _AnswerSplit(
        httpx.ReadError("connection reset"), httpx.Response(409, content=error.model_dump_json())
    )
    with pytest.raises(DomainError) as excinfo:
        await split.answer()
    assert excinfo.value.code is ErrorCode.INVALID_STATE
    assert excinfo.value.message == message
    assert split.answer_attempts == 2


async def test_an_answer_the_split_refuses_first_time_is_not_sent_again() -> None:
    split = _AnswerSplit(_no_pending_interaction())

    with pytest.raises(DomainError) as excinfo:
        await split.answer()

    assert excinfo.value.code is ErrorCode.INVALID_STATE
    assert split.answer_attempts == 1


async def test_an_answer_the_split_itself_failed_is_not_sent_again() -> None:
    split = _AnswerSplit(httpx.Response(500, content=b"internal"))

    with pytest.raises(DomainError):
        await split.answer()

    assert split.answer_attempts == 1


async def test_an_answer_that_never_gets_through_fails_after_the_last_retry() -> None:
    split = _AnswerSplit(*(_gateway_failure() for _ in range(6)))

    with pytest.raises(SplitDeliveryUncertain) as excinfo:
        await split.answer()

    assert excinfo.value.message == "split returned HTTP 502"
    assert split.answer_attempts == 6
    assert split.sleeps == [0.2, 0.5, 1.0, 2.0, 4.0]


async def test_force_terminate_marks_forced_and_posts() -> None:
    split = FakeSplit(pid=7)
    adapter = _adapter(split)
    await adapter.start(_start_request())
    handle = adapter.process_handle
    assert handle is not None
    await handle.force_terminate(reason="interrupt_timeout")
    assert handle.forced
    assert handle.forced_reason == "interrupt_timeout"
    assert split.requests[-1][1].endswith("/terminate")


async def test_close_without_session_is_noop() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    provisional = WireSession(
        conversation_id=uuid4(),
        binding_id=uuid4(),
        kind=HarnessKind.CLAUDE,
    )
    await adapter.close(provisional)
    assert split.requests == []


async def test_close_can_delete_session_while_create_response_is_pending() -> None:
    create_received = asyncio.Event()
    release_response = asyncio.Event()
    requests: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            create = CreateSessionRequest.model_validate_json(request.content)
            create_received.set()
            await release_response.wait()
            session = WireSession(
                conversation_id=create.conversation_id,
                binding_id=create.binding_id,
                kind=HarnessKind.CLAUDE,
            )
            return httpx.Response(
                201,
                content=SessionCreated(
                    session_id=create.session_id,
                    session=session,
                    launch=LaunchSnapshot(
                        harness_version="1",
                        working_directory="/work",
                        adapter_version="split",
                        capabilities=HarnessCapabilities(kind=HarnessKind.CLAUDE, version="1"),
                    ),
                ).model_dump_json(),
            )
        return httpx.Response(204)

    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, _Endpoints(), client_factory=_Client)
    request = _start_request()
    creating = asyncio.create_task(adapter.start(request))
    await create_received.wait()

    await adapter.close(
        WireSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CLAUDE,
        )
    )
    delete_path = next(path for method, path in requests if method == "DELETE")
    assert delete_path.startswith("/v1/sessions/")

    release_response.set()
    await creating


async def test_close_after_failed_endpoint_resolution_does_not_resolve_again() -> None:
    """Rollback close() must not re-enter endpoint(): that can restart a failed prepare."""

    class _FailingEndpoints:
        def __init__(self) -> None:
            self.calls = 0

        async def endpoint(
            self,
            kind: HarnessKind,
            required_paths: tuple[str, ...] = (),
        ) -> SplitEndpoint:
            self.calls += 1
            raise DomainError(
                ErrorCode.SANDBOX_UNAVAILABLE,
                "sandbox image build failed",
                details={"kind": kind.value},
            )

    endpoints = _FailingEndpoints()
    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, endpoints, adapter_version="proxy-1")
    request = _start_request()

    with pytest.raises(DomainError) as excinfo:
        await adapter.start(request)
    assert excinfo.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert endpoints.calls == 1

    await adapter.close(
        WireSession(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            kind=HarnessKind.CLAUDE,
        )
    )
    assert endpoints.calls == 1


async def test_aclose_releases_probe_only_client() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    await adapter.probe(_config())
    client = adapter._client
    assert client is not None

    await adapter.aclose()

    assert client.is_closed
    assert adapter._client is None
    # Idempotent, and also safe when the client was never opened.
    await adapter.aclose()


def _mcp_config(url: str) -> HarnessConfiguration:
    return HarnessConfiguration(
        kind=HarnessKind.CLAUDE,
        working_directory="/work",
        mcp_servers=(HarnessMcpServer(name="memory", url=url),),
    )


def _adapter_with_alias(split: FakeSplit, alias: str | None) -> RemoteHarnessAdapter:
    transport = httpx.MockTransport(split.handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    class _AliasEndpoints:
        async def endpoint(
            self,
            kind: HarnessKind,
            required_paths: tuple[str, ...] = (),
        ) -> SplitEndpoint:
            del kind, required_paths
            return SplitEndpoint(base_url="http://split.test", token="tok-1", loopback_alias=alias)

    return RemoteHarnessAdapter(
        split.kind,
        _AliasEndpoints(),
        adapter_version="proxy-1",
        client_factory=_Client,
    )


def _sent_mcp_urls(split: FakeSplit, path: str) -> list[str]:
    bodies = [body for _method, sent_path, body in split.requests if sent_path == path]
    assert bodies, f"no request to {path}"
    return [server["url"] for server in bodies[-1]["configuration"]["mcp_servers"]]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "http://127.0.0.1:8001/mcp/projects/7/memory",
            "http://host.docker.internal:8001/mcp/projects/7/memory",
        ),
        ("http://localhost/mcp?x=1", "http://host.docker.internal/mcp?x=1"),
        ("https://memory.example.com/mcp", "https://memory.example.com/mcp"),
    ],
)
async def test_sandboxed_split_receives_gateway_mcp_urls(url: str, expected: str) -> None:
    split = FakeSplit()
    adapter = _adapter_with_alias(split, "host.docker.internal")
    config = _mcp_config(url)

    await adapter.probe(config)
    request = _start_request().model_copy(update={"configuration": config})
    await adapter.start(request)

    assert _sent_mcp_urls(split, "/v1/probe") == [expected]
    assert _sent_mcp_urls(split, "/v1/sessions") == [expected]
    # The proxy-side configuration is untouched.
    assert config.mcp_servers[0].url == url


async def test_split_without_loopback_alias_receives_urls_verbatim() -> None:
    split = FakeSplit()
    adapter = _adapter_with_alias(split, None)
    url = "http://127.0.0.1:8001/mcp/projects/7/memory"

    await adapter.probe(_mcp_config(url))

    assert _sent_mcp_urls(split, "/v1/probe") == [url]


def _keyed_config() -> HarnessConfiguration:
    return HarnessConfiguration.model_validate(
        {
            **_mcp_config("http://127.0.0.1:8001/mcp").model_dump(),
            "sandbox_policy": SandboxPolicyRef(id=uuid4(), revision=1),
            "isolation_key": "person-7",
        }
    )


def test_split_never_receives_the_isolation_key() -> None:
    """The key only chose the sandbox; split images built before it refuse it."""
    config = _keyed_config()
    request = _start_request()
    probe = ProbeRequest(configuration=config, adapter_version="proxy-1")
    create = CreateSessionRequest(
        mode="start",
        conversation_id=request.conversation_id,
        binding_id=request.binding_id,
        configuration=config,
        adapter_version="proxy-1",
    )
    for wire in (probe, create):
        assert "isolation_key" not in json.loads(_split_wire_json(wire))["configuration"]
    assert config.isolation_key == "person-7"


async def test_a_shared_split_endpoint_refuses_an_isolation_key() -> None:
    """Every harness of a kind shares the endpoint, so the key would isolate nothing."""
    split = FakeSplit()
    adapter = _adapter_with_alias(split, "host.docker.internal")
    with pytest.raises(DomainError, match="isolation is not configured") as raised:
        await adapter.probe(_keyed_config())
    assert raised.value.code is ErrorCode.INVALID_STATE
    assert split.requests == []


async def test_policy_sandbox_split_receives_only_credential_free_relay_urls(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.harness import HarnessMcpHeader
    from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

    from talktoharnesses.remote import isolated_sandbox
    from talktoharnesses.remote.sandbox import SandboxConfig

    relays: list[Any] = []
    monkeypatch.setattr(isolated_sandbox, "ensure_mcp_relay", relays.append)

    class _PreparedSandbox(IsolatedSandbox):
        async def endpoint(
            self, kind: HarnessKind, required_paths: tuple[str, ...] = ()
        ) -> SplitEndpoint:
            del kind, required_paths
            return SplitEndpoint(base_url="http://split.test", token="tok-1")

    sandbox = _PreparedSandbox(
        SandboxConfig(),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root="/work"),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots(("/work",), ()),
        state_root=tmp_path,
    )
    sandbox.state.mkdir()
    (sandbox.state / "identity.json").write_text('{"seed": "seed", "split_token": "t"}')
    split = FakeSplit()
    transport = httpx.MockTransport(split.handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    adapter = RemoteHarnessAdapter(
        split.kind, _resolving_to(sandbox, tmp_path, monkeypatch), client_factory=_Client
    )
    config = _mcp_config("http://127.0.0.1:8001/mcp/projects/7/memory")
    config = config.model_copy(
        update={
            "mcp_servers": (
                config.mcp_servers[0].model_copy(
                    update={"headers": (HarnessMcpHeader(name="Authorization", value="Bearer s"),)}
                ),
            )
        }
    )

    await adapter.probe(config)

    (url,) = _sent_mcp_urls(split, "/v1/probe")
    assert url.startswith("http://tth-gateway.invalid:8080/__tth/mcp/")
    body = [body for _m, path, body in split.requests if path == "/v1/probe"][-1]
    assert body["configuration"]["mcp_servers"][0]["headers"] == []
    assert "Bearer s" not in json.dumps(body)
    assert relays == [sandbox.state]
    assert config.mcp_servers[0].headers[0].value == "Bearer s"


def _resolving_to(
    scope: IsolatedSandbox, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> ScopedSandboxManager:
    """A scoped manager that resolves every configuration to ``scope``."""
    from unittest.mock import Mock

    from talktoharnesses.remote.sandbox import SandboxConfig

    sandboxes = ScopedSandboxManager(
        SandboxConfig(), store=Mock(), policies=Mock(), state_root=tmp_path
    )

    async def for_configuration(configuration: HarnessConfiguration) -> IsolatedSandbox:
        del configuration
        return scope

    monkeypatch.setattr(sandboxes, "for_configuration", for_configuration)
    return sandboxes


async def test_policy_scope_is_in_use_while_an_adapter_is_bound(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

    from talktoharnesses.remote.sandbox import SandboxConfig

    scope = IsolatedSandbox(
        SandboxConfig(),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root="/work"),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots(("/work",), ()),
        state_root=tmp_path,
    )

    adapter = RemoteHarnessAdapter(HarnessKind.CLAUDE, _resolving_to(scope, tmp_path, monkeypatch))

    await adapter._bind_policy(_config())
    assert scope.in_use

    await adapter.aclose()
    assert not scope.in_use


def _granting_adapter(
    split: FakeSplit, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, asked: list[Any]
) -> RemoteHarnessAdapter:
    """An adapter bound to a policy scope that grants ``/work`` and records
    the paths each grant was asked for."""
    from tth_types.harness import WorkspaceGrant
    from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

    from talktoharnesses.remote.sandbox import SandboxConfig

    class _GrantingSandbox(IsolatedSandbox):
        async def endpoint(
            self, kind: HarnessKind, required_paths: tuple[str, ...] = ()
        ) -> SplitEndpoint:
            del kind, required_paths
            return SplitEndpoint(base_url="http://split.test", token="tok-1")

        async def workspace_grant(self, paths: tuple[str, ...], *, git: bool) -> WorkspaceGrant:
            asked.append((paths, git))
            return WorkspaceGrant(writable=paths, git_directories=("/work/.git",) if git else ())

    scope = _GrantingSandbox(
        SandboxConfig(),
        store=None,
        revision=SandboxPolicyRevision(
            ref=SandboxPolicyRef(id=uuid4(), revision=1),
            policy=SandboxPolicy(project_root="/work"),
        ),
        name="scope",
        mount_plan=MountPlan.for_roots(("/work",), ()),
        state_root=tmp_path,
    )
    transport = httpx.MockTransport(split.handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    return RemoteHarnessAdapter(
        split.kind, _resolving_to(scope, tmp_path, monkeypatch), client_factory=_Client
    )


def _start_request_for(kind: HarnessKind) -> StartSessionRequest:
    request = _start_request()
    configuration = request.configuration.model_copy(
        update={"kind": kind, "workspace_roots": ("/work/sdk",)}
    )
    return request.model_copy(update={"configuration": configuration})


@pytest.mark.parametrize(
    ("kind", "git", "grant"),
    [
        # Codex's own sandbox needs the Git directories too.
        (
            HarnessKind.CODEX,
            True,
            {"writable": ["/work", "/work/sdk"], "git_directories": ["/work/.git"]},
        ),
        # Claude Code only accepts edits in the writable roots; Git is not asked.
        (HarnessKind.CLAUDE, False, {"writable": ["/work", "/work/sdk"], "git_directories": []}),
        # No other kind applies a grant, so none is made or sent.
        (HarnessKind.CURSOR, None, None),
    ],
)
async def test_a_policy_session_carries_the_grant_its_kind_applies(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    kind: HarnessKind,
    git: bool | None,
    grant: dict[str, Any] | None,
) -> None:
    split = FakeSplit(kind=kind)
    asked: list[Any] = []
    adapter = _granting_adapter(split, tmp_path, monkeypatch, asked)
    await adapter.start(_start_request_for(kind))
    assert asked == ([] if git is None else [(("/work", "/work/sdk"), git)])
    (body,) = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert body.get("workspace_grant") == grant


async def test_a_claude_image_that_predates_grants_starts_without_one(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the grant, Claude Code asks before edits outside the working
    directory, as it did when the image was built."""
    split = FakeSplit()
    split.stale_fields = frozenset({"workspace_grant", "session_model"})
    adapter = _granting_adapter(split, tmp_path, monkeypatch, [])
    request = _start_request_for(HarnessKind.CLAUDE)
    session = await adapter.resume(
        ResumeSessionRequest(
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id="native-9",
            launch=request.launch,
            session_model="model-1",
        )
    )
    assert session.native_session_id == "native-1"
    sent = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert len(sent) == 2
    assert {"workspace_grant", "session_model"} <= set(sent[0])
    assert not {"workspace_grant", "session_model"} & set(sent[1])


async def test_a_codex_image_that_predates_grants_is_refused(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Such an image asks Git in the workspace where the repository keeps its
    state, which a session can steer to another repository, so it is not
    started without the grant."""
    split = FakeSplit(kind=HarnessKind.CODEX)
    split.stale_fields = frozenset({"workspace_grant"})
    adapter = _granting_adapter(split, tmp_path, monkeypatch, [])
    with pytest.raises(DomainError, match="predates workspace grants; rebuild it") as failure:
        await adapter.start(_start_request_for(HarnessKind.CODEX))
    assert failure.value.code is ErrorCode.SANDBOX_UNAVAILABLE
    assert failure.value.details == {"kind": "codex", "reason": "image_outdated"}
    assert len([path for _method, path, _body in split.requests if path == "/v1/sessions"]) == 1


async def test_linked_mount_aliases_pass_adapter_admission_and_use_bound_session_paths(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from talktoharnesses.remote.sandbox import SandboxConfig, SandboxManager

    real = tmp_path / "real"
    for name in ("project", "companion"):
        (real / name / ".tth").mkdir(parents=True)
        (real / name / ".tth/setup.sh").write_text("")
    linked = tmp_path / "linked"
    linked.symlink_to(real)
    split = FakeSplit()
    manager = SandboxManager(SandboxConfig(mount_roots=(str(linked),)))
    manager._endpoints[split.kind] = SplitEndpoint(base_url="http://split.test")
    ran: list[str] = []

    async def healthy(*args: Any) -> bool:
        return True

    def run(kind: HarnessKind, directory: str, **kwargs: Any) -> WorkspaceSetupOutcome:
        ran.append(directory)
        return WorkspaceSetupOutcome(status="succeeded", working_directory=directory)

    monkeypatch.setattr(manager, "_endpoint_healthy", healthy)
    monkeypatch.setattr(manager, "_run_workspace_setup", run)
    transport = httpx.MockTransport(split.handler)

    class Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    for root in (linked, real):
        adapter = RemoteHarnessAdapter(
            split.kind, manager, adapter_version="test", client_factory=Client
        )
        config = HarnessConfiguration(
            kind=split.kind,
            working_directory=str(root / "project"),
            workspace_roots=(str(root / "companion"),),
        )
        outcome = await adapter.prepare_workspace(
            config, working_directory=config.working_directory
        )
        assert outcome is not None and outcome.working_directory == str(linked / "project")
        await adapter.probe(config)
        request = next(
            body for method, path, body in reversed(split.requests) if path.endswith("/probe")
        )
        assert request["configuration"]["working_directory"] == str(linked / "project")
        assert request["configuration"]["workspace_roots"] == [str(linked / "companion")]
        session = await adapter.start(_start_request().model_copy(update={"configuration": config}))
        request = next(
            body for method, path, body in reversed(split.requests) if path == "/v1/sessions"
        )
        assert request["configuration"]["working_directory"] == str(linked / "project")
        assert request["configuration"]["workspace_roots"] == [str(linked / "companion")]
        await adapter.close(session)
    assert ran == [str(linked / "project")] * 2
