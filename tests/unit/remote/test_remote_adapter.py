"""RemoteHarnessAdapter wire-contract tests against an in-process fake split."""

from __future__ import annotations

import asyncio
import json
import logging
import typing
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import BaseModel, ValidationError, create_model
from tth_types.adapter import HarnessSession as WireSession
from tth_types.adapter import ModelCallReader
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
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
from tth_types.process import ProcessExitedEvent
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
from talktoharnesses.remote.adapter import RemoteHarnessAdapter, _split_wire_json
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.mount_plan import MountPlan
from talktoharnesses.remote.sandbox import SplitEndpoint
from talktoharnesses.remote.sandbox_workspace import WorkspaceSetupOutcome
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager
from talktoharnesses.remote.split_errors import SplitDeliveryUncertain, raise_split_error

# A session's last frame. Without an id here, so the cursor names the frame before it.
_END_FRAME = b'event: end\ndata: {"reason": "closed"}\n\n'


def _stale_model(model: type[BaseModel], fields: frozenset[str]) -> type[BaseModel]:
    """``model`` as an image built before ``fields`` were added; a dotted
    field is one of an optional nested model's."""
    nested: dict[str, set[str]] = {}
    for name in fields:
        outer, _, inner = name.partition(".")
        if inner:
            nested.setdefault(outer, set()).add(inner)

    def annotation(name: str, field: Any) -> Any:
        if name not in nested:
            return field.annotation
        (inner,) = [
            arg
            for arg in typing.get_args(field.annotation)
            if isinstance(arg, type) and issubclass(arg, BaseModel)
        ]
        return _stale_model(inner, frozenset(nested[name])) | None

    return create_model(  # type: ignore[call-overload]
        model.__name__,
        __config__=model.model_config,
        **{
            name: (annotation(name, field), field)
            for name, field in model.model_fields.items()
            if name not in fields
        },
    )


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
        # Session request fields this split's image predates and so refuses;
        # dotted for a field of a nested model, such as ``workspace_grant.network``.
        self.stale_fields: frozenset[str] = frozenset()
        # The id each probe's response names it by; None like an older image.
        self.probe_id: UUID | None = None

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
                probe_id=self.probe_id,
            )
            return httpx.Response(200, content=probe.model_dump_json())
        if path == "/v1/sessions" and request.method == "POST":
            if self.stale_fields:
                try:
                    _stale_model(CreateSessionRequest, self.stale_fields).model_validate_json(body)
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
            # The split ends the session; a stream that merely stops is reopened.
            payload += _END_FRAME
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
    def __init__(self, *, loopback_alias: str | None = None) -> None:
        self.calls = 0
        self.required_paths: tuple[str, ...] | None = None
        self.loopback_alias = loopback_alias

    async def endpoint(
        self,
        kind: HarnessKind,
        required_paths: tuple[str, ...] = (),
    ) -> SplitEndpoint:
        self.calls += 1
        self.required_paths = required_paths
        return SplitEndpoint(
            base_url="http://split.test", token="tok-1", loopback_alias=self.loopback_alias
        )


def _client_factory(handler: Callable[[httpx.Request], Any]) -> type[httpx.AsyncClient]:
    """An httpx client type whose requests ``handler`` answers in process."""
    transport = httpx.MockTransport(handler)

    class _Client(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            kwargs["transport"] = transport
            super().__init__(**kwargs)

    return _Client


def _adapter(
    split: FakeSplit,
    *,
    endpoints: _Endpoints | ScopedSandboxManager | None = None,
    sleep: Callable[[float], Awaitable[None]] | None = None,
) -> RemoteHarnessAdapter:
    return RemoteHarnessAdapter(
        split.kind,
        _Endpoints() if endpoints is None else endpoints,
        adapter_version="proxy-1",
        client_factory=_client_factory(split.handler),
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


def _resume_request(request: StartSessionRequest | None = None) -> ResumeSessionRequest:
    """Resume ``native-9`` on ``model-1``, from ``request``'s start."""
    request = _start_request() if request is None else request
    return ResumeSessionRequest(
        conversation_id=request.conversation_id,
        binding_id=request.binding_id,
        configuration=request.configuration,
        native_session_id="native-9",
        launch=request.launch,
        session_model="model-1",
    )


async def test_probe_passes_workspace_paths_to_endpoint_provider() -> None:
    endpoints = _Endpoints()
    adapter = _adapter(FakeSplit(), endpoints=endpoints)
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
    assert (exc.value.details["value"], exc.value.details["supported"]) == ("priority", [])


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


async def test_a_session_create_hands_back_the_probe_made_before_it_once() -> None:
    split = FakeSplit()
    split.probe_id = uuid4()
    adapter = _adapter(split)
    await adapter.probe(_config())
    await adapter.start(_start_request())
    await adapter.start(_start_request())
    created = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert created[0]["probe_id"] == str(split.probe_id)
    # The split takes a probe once: the next create, with no probe before it, names none.
    assert "probe_id" not in created[1]


async def test_sdk_managed_split_has_no_handle() -> None:
    split = FakeSplit(pid=None)
    adapter = _adapter(split)
    await adapter.start(_start_request())
    assert adapter.process_handle is None


async def test_resume_sends_the_native_session_and_its_model_in_body() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    await adapter.resume(_resume_request())
    _, _, body = split.requests[0]
    assert body["mode"] == "resume"
    assert body["native_session_id"] == "native-9"
    assert body["session_model"] == "model-1"


async def test_resume_sends_session_usage_and_retries_without_it_on_stale_split() -> None:
    from tth_types.usage import SessionUsageTotals

    prior = SessionUsageTotals(
        input_tokens=25_533,
        output_tokens=342,
        cached_input_tokens=8_360,
        cost="0.0846",
        currency="USD",
    )
    request = _resume_request().model_copy(update={"session_usage": prior})

    split = FakeSplit()
    adapter = _adapter(split)
    await adapter.resume(request)
    _, _, body = split.requests[0]
    assert body["session_usage"] == {
        "input_tokens": 25_533,
        "output_tokens": 342,
        "cached_input_tokens": 8_360,
        "cost": "0.0846",
        "currency": "USD",
    }

    stale_split = FakeSplit()
    stale_split.stale_fields = frozenset({"session_usage"})
    stale_adapter = _adapter(stale_split)
    session = await stale_adapter.resume(request)
    assert session.native_session_id == "native-1"
    sent = [b for _method, path, b in stale_split.requests if path == "/v1/sessions"]
    assert "session_usage" in sent[0]
    assert "session_usage" not in sent[1]


async def test_resume_on_a_split_image_that_predates_session_models_sends_none() -> None:
    """A stale split image refuses the field; the resume goes ahead without it
    instead of failing over to a handoff."""
    split = FakeSplit()
    split.stale_fields = frozenset({"session_model"})
    adapter = _adapter(split)
    session = await adapter.resume(_resume_request())
    assert session.native_session_id == "native-1"
    sent = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert [body.get("session_model") for body in sent] == ["model-1", None]
    assert "session_model" not in sent[1]


async def test_a_split_refusing_another_field_is_not_retried() -> None:
    split = FakeSplit()
    split.stale_fields = frozenset({"seen_native_ids"})
    adapter = _adapter(split)
    adapter.import_seen(frozenset({"n1"}), frozenset())
    with pytest.raises(DomainError, match="extra_forbidden"):
        await adapter.resume(_resume_request())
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


class _Chunks(httpx.AsyncByteStream):
    """A response body in chunks; an exception among them breaks the stream there."""

    def __init__(self, *chunks: bytes | Exception) -> None:
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _frame(frame_id: int, item: object, **extra: Any) -> bytes:
    data = HarnessEventFrame(item=item, **extra).model_dump_json()  # type: ignore[arg-type]
    return f"event: harness_event\nid: {frame_id}\ndata: {data}\n\n".encode()


class _DroppingSplit(FakeSplit):
    """A split whose event stream answers each request with the next scripted
    stream or refusal; an unscripted request finds the session gone."""

    def __init__(self, *streams: _Chunks | httpx.Response | Exception, pid: int | None = None):
        super().__init__(pid=pid)
        self.streams = list(streams)
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/events"):
            return super().handler(request)
        self.event_params.append(dict(request.url.params))
        if not self.streams:
            return _split_error(404, ErrorCode.NOT_FOUND.value, "split session not found")
        stream = self.streams.pop(0)
        if isinstance(stream, Exception):
            raise stream
        if isinstance(stream, httpx.Response):
            return stream
        return httpx.Response(200, stream=stream, headers={"Content-Type": "text/event-stream"})

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def events(self) -> tuple[RemoteHarnessAdapter, list[object]]:
        adapter = _adapter(self, sleep=self.sleep)
        session = await adapter.start(_start_request())
        return adapter, [item async for item in adapter.events(session)]


@pytest.mark.parametrize("read_error", [False, True], ids=["stream-ends", "connection-reset"])
async def test_a_dropped_event_stream_is_reopened_after_the_last_frame_read(
    read_error: bool,
) -> None:
    """A gateway hiccup is not the end of the turn: the split keeps the session.

    Until 2026-11-12 the pump read any end of the stream as the end of the
    session and settled the turn as lost.
    """
    first, second, third = (TurnStartedPayload(turn_id=uuid4()) for _ in range(3))
    cut = b'event: harness_event\nid: 2\ndata: {"new_native_ids": ["incomplete"]'
    broken = _Chunks(
        _frame(1, first, new_native_ids=("delivered",)),
        cut,
        *([httpx.ReadError("connection reset mid-frame")] if read_error else []),
    )
    # The split sends the frame that was cut off again, whole.
    resumed = _Chunks(_frame(2, second), _frame(3, third), _END_FRAME)
    split = _DroppingSplit(broken, resumed, pid=99)

    adapter, items = await split.events()

    # Nothing lost and nothing repeated.
    assert items == [first, second, third]
    assert split.event_params == [{}, {"after": "1"}]
    assert adapter.export_seen() == (frozenset({"delivered"}), frozenset())
    assert broken.closed and resumed.closed
    # A stream that made progress is reopened at once.
    assert split.sleeps == []
    cursor = adapter.split_cursor()
    assert cursor is not None and cursor.frame_id == 3


async def test_a_stream_the_split_ended_is_not_reopened() -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(_Chunks(_frame(1, event), _END_FRAME))

    _, items = await split.events()

    assert items == [event]
    # The session really ended: terminal at once.
    assert split.event_params == [{}]
    assert split.sleeps == []


async def test_a_dropped_stream_whose_session_is_gone_ends_at_once() -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(_Chunks(_frame(1, event)), pid=99)

    adapter, items = await split.events()

    assert items == [event]
    assert split.event_params == [{}, {"after": "1"}]
    assert split.sleeps == []
    handle = adapter.process_handle
    assert handle is not None
    assert [process_event async for process_event in handle.events()] == []
    # Losing the transport is not evidence that the process exited successfully.
    assert handle.returncode is None
    assert not handle.forced


@pytest.mark.parametrize(
    "refusal",
    [
        # The split has not noticed yet that the stream dropped.
        lambda: _split_error(409, ErrorCode.CONVERSATION_BUSY.value, "already has a subscriber"),
        lambda: httpx.ConnectError("connection refused"),
        lambda: _gateway_failure(),
    ],
    ids=["still-attached", "unreachable", "gateway-answers"],
)
async def test_reopening_a_dropped_stream_waits_for_the_split(
    refusal: Callable[[], httpx.Response | Exception],
) -> None:
    first, second = (TurnStartedPayload(turn_id=uuid4()) for _ in range(2))
    split = _DroppingSplit(
        _Chunks(_frame(1, first)), refusal(), refusal(), _Chunks(_frame(2, second), _END_FRAME)
    )

    _, items = await split.events()

    assert items == [first, second]
    assert split.event_params == [{}, {"after": "1"}, {"after": "1"}, {"after": "1"}]
    assert split.sleeps == [0.5, 1.0]


async def test_a_split_that_stays_out_of_reach_ends_the_stream() -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(
        _Chunks(_frame(1, event)), *(httpx.ConnectError("connection refused") for _ in range(7))
    )

    _, items = await split.events()

    # The attempts are spent: the pump settles the turn.
    assert items == [event]
    assert split.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    assert len(split.event_params) == 8


async def test_streams_that_keep_dropping_without_a_new_frame_are_given_up() -> None:
    """Reopening is bounded even when every attempt is answered."""
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(_Chunks(_frame(1, event)), *(_Chunks() for _ in range(7)))

    _, items = await split.events()

    assert items == [event]
    assert split.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    assert split.event_params == [{}, *({"after": "1"} for _ in range(7))]


async def test_a_stream_that_cannot_be_opened_at_first_is_opened_from_its_start() -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(
        httpx.ConnectError("connection refused"), _Chunks(_frame(1, event), _END_FRAME)
    )

    _, items = await split.events()

    assert items == [event]
    assert split.event_params == [{}, {"after": "0"}]
    assert split.sleeps == [0.5]


async def test_refused_and_barren_attempts_draw_on_one_budget() -> None:
    """Whatever brings no frame takes the next wait, and a frame gives them all back."""
    first, second, third = (TurnStartedPayload(turn_id=uuid4()) for _ in range(3))
    split = _DroppingSplit(
        _Chunks(_frame(1, first)),
        httpx.ConnectError("connection refused"),
        _Chunks(),
        _gateway_failure(),
        _Chunks(_frame(2, second)),
        _Chunks(),
        _Chunks(_frame(3, third), _END_FRAME),
    )

    _, items = await split.events()

    assert items == [first, second, third]
    assert split.sleeps == [0.5, 1.0, 2.0, 0.5]


class _Clock:
    """Stands in for the adapter's ``time`` module."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


async def test_a_stream_held_open_without_a_frame_is_not_counted_as_a_drop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn waiting on an approval sends no frame for as long as it waits."""
    clock = _Clock()
    monkeypatch.setattr("talktoharnesses.remote.split_stream.time", clock)

    class Held(_Chunks):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            clock.now += 600.0
            for chunk in self.chunks:
                assert isinstance(chunk, bytes)
                yield chunk

    event = TurnStartedPayload(turn_id=uuid4())
    # More drops than there are waits: none of them is counted.
    split = _DroppingSplit(*(Held() for _ in range(8)), Held(_frame(1, event), _END_FRAME))

    _, items = await split.events()

    assert items == [event]
    assert split.sleeps == []


async def test_the_time_a_stream_takes_to_be_refused_is_not_time_it_was_held_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    monkeypatch.setattr("talktoharnesses.remote.split_stream.time", clock)

    class SlowToRefuse(_DroppingSplit):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/events"):
                # As long as a connection attempt that times out.
                clock.now += 30.0
            return super().handler(request)

    split = SlowToRefuse(*(httpx.ConnectTimeout("timed out") for _ in range(7)))

    _, items = await split.events()

    # Every attempt is counted, so the stream is given up.
    assert items == []
    assert split.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    assert split.event_params == [{}, *({"after": "0"} for _ in range(6))]


async def test_a_closed_adapter_does_not_reopen_its_stream() -> None:
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit()
    adapter = _adapter(split, sleep=split.sleep)
    session = await adapter.start(_start_request())

    class ClosesTheAdapter(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield _frame(1, event)
            # The runtime is closed (or detached) while the stream is read.
            adapter._closed = True

    split.streams.append(
        httpx.Response(
            200, stream=ClosesTheAdapter(), headers={"Content-Type": "text/event-stream"}
        )
    )

    assert [item async for item in adapter.events(session)] == [event]
    assert split.event_params == [{}]


async def test_an_adapter_closed_while_it_waits_to_reopen_builds_no_client() -> None:
    """A runtime is closed (an idle reap, an outdated sandbox) or let go of
    while its pump waits to ask the split again.

    Until 2026-11-13 the wait was followed by another attempt, which built a
    client after the adapter had released everything: nothing closed it.
    """
    event = TurnStartedPayload(turn_id=uuid4())
    split = _DroppingSplit(_Chunks(_frame(1, event)), httpx.ConnectError("connection refused"))

    async def let_go_meanwhile(seconds: float) -> None:
        split.sleeps.append(seconds)
        await adapter.detach()

    adapter = _adapter(split, sleep=let_go_meanwhile)
    session = await adapter.start(_start_request())

    assert [item async for item in adapter.events(session)] == [event]
    assert split.sleeps == [0.5]
    # The split was not asked again, and no client was left open.
    assert split.event_params == [{}, {"after": "1"}]
    assert adapter._client is None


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


def _split_error(status: int, code: str, message: str, **details: Any) -> httpx.Response:
    error = SplitError(code=code, message=message, details=details)
    return httpx.Response(status, content=error.model_dump_json())


@pytest.mark.parametrize(
    ("response", "code", "message", "details"),
    [
        pytest.param(
            _split_error(
                409,
                ErrorCode.PROVIDER_INCOMPATIBLE.value,
                "resume_unsupported",
                conversation_id="c1",
            ),
            ErrorCode.PROVIDER_INCOMPATIBLE,
            "resume_unsupported",
            {"conversation_id": "c1"},
            id="known-code-round-trips",
        ),
        # A split's request-validation 422 must surface its pydantic message.
        pytest.param(
            _split_error(
                422,
                "validation_error",
                "session_id: Extra inputs are not permitted",
                field="session_id",
            ),
            ErrorCode.PROTOCOL_ERROR,
            "split returned HTTP 422 (validation_error): "
            "session_id: Extra inputs are not permitted",
            {"field": "session_id", "status": 422, "split_code": "validation_error"},
            id="unknown-code-keeps-message-and-details",
        ),
        pytest.param(
            httpx.Response(502, content=b"<html>bad gateway</html>"),
            ErrorCode.PROTOCOL_ERROR,
            "split returned HTTP 502",
            {"status": 502},
            id="non-json-body-is-generic",
        ),
    ],
)
async def test_split_error_maps_to_domain_error(
    response: httpx.Response, code: ErrorCode, message: str, details: dict[str, Any]
) -> None:
    adapter = RemoteHarnessAdapter(
        HarnessKind.CLAUDE, _Endpoints(), client_factory=_client_factory(lambda _: response)
    )
    with pytest.raises(DomainError) as excinfo:
        await adapter.probe(_config())
    assert excinfo.value.code is code
    assert excinfo.value.message == message
    assert excinfo.value.details == details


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
    caplog.set_level(logging.DEBUG, logger="talktoharnesses.remote.split_errors")
    with pytest.raises(DomainError) as raised:
        raise_split_error(httpx.Response(422, content=error.model_dump_json()))
    [record] = caplog.records
    assert record.levelno == level
    assert code in record.getMessage()
    # Callers log the raised error's message with a traceback, too.
    for text in (record.getMessage(), str(raised.value)):
        assert ("secret" in text) is quoted
        # What diagnoses the drift stays: the field and the error type.
        assert "prompt" in text and "type=string_type" in text


class _DeliverySplit(FakeSplit):
    """A split session behind a gateway that answers a delivery (``/turns`` or
    ``/answers``) with the scripted responses, one per attempt; other requests
    succeed."""

    def __init__(self, delivery: str, *responses: httpx.Response | Exception) -> None:
        super().__init__()
        self.delivery = delivery
        self.responses = list(responses)
        self.attempts = 0
        self.sleeps: list[float] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith(f"/{self.delivery}"):
            return super().handler(request)
        self.attempts += 1
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def deliver(self) -> None:
        adapter = _adapter(self, sleep=self.sleep)
        session = await adapter.start(_start_request())
        if self.delivery == "turns":
            await adapter.submit(
                session, TurnRequest(turn_id=uuid4(), command_id=uuid4(), prompt="hello")
            )
        else:
            await adapter.answer_interaction(session, InteractionAnswer(interaction_id=uuid4()))


def _gateway_failure() -> httpx.Response:
    return httpx.Response(502, content=b"<html>bad gateway</html>")


def _no_pending_interaction() -> httpx.Response:
    return _split_error(409, ErrorCode.INVALID_STATE.value, "no pending interaction for answer")


@pytest.mark.parametrize(
    ("responses", "raised", "sleeps"),
    [
        pytest.param(
            [_gateway_failure(), httpx.Response(204)],
            None,
            [0.2],
            id="gateway-failure-is-sent-again",
        ),
        # The split replays a duplicate turn's or answer's outcome, so a lost
        # acknowledgement is retried.
        pytest.param(
            [httpx.ReadError("connection reset"), httpx.Response(204)],
            None,
            [0.2],
            id="lost-acknowledgement-is-sent-again",
        ),
        # A refusal stays a failure even after an uncertain attempt.
        *(
            pytest.param(
                [
                    httpx.ReadError("connection reset"),
                    _split_error(409, ErrorCode.INVALID_STATE.value, message),
                ],
                (DomainError, ErrorCode.INVALID_STATE, message),
                [0.2],
                id=f"refusal-after-uncertainty-fails-{slug}",
            )
            for message, slug in (
                ("Muse approval decision is unavailable", "muse-decision"),
                ("invalid session", "invalid-session"),
            )
        ),
        pytest.param(
            [_split_error(404, ErrorCode.NOT_FOUND.value, "split session not found")],
            (DomainError, ErrorCode.NOT_FOUND, "split session not found"),
            [],
            id="lost-session-is-not-sent-again",
        ),
        pytest.param(
            [_no_pending_interaction()],
            (DomainError, ErrorCode.INVALID_STATE, "no pending interaction for answer"),
            [],
            id="first-refusal-is-not-sent-again",
        ),
        pytest.param(
            [httpx.Response(500, content=b"internal")],
            (DomainError, ErrorCode.PROTOCOL_ERROR, "split returned HTTP 500"),
            [],
            id="split-failure-is-not-sent-again",
        ),
        pytest.param(
            [_gateway_failure() for _ in range(6)],
            (SplitDeliveryUncertain, ErrorCode.PROTOCOL_ERROR, "split returned HTTP 502"),
            [0.2, 0.5, 1.0, 2.0, 4.0],
            id="fails-after-the-last-retry",
        ),
    ],
)
@pytest.mark.parametrize("delivery", ["turns", "answers"])
async def test_delivery_retries_only_uncertain_attempts(
    delivery: str,
    responses: list[httpx.Response | Exception],
    raised: tuple[type[DomainError], ErrorCode, str] | None,
    sleeps: list[float],
) -> None:
    split = _DeliverySplit(delivery, *responses)

    if raised is None:
        await split.deliver()
    else:
        error, code, message = raised
        with pytest.raises(DomainError) as excinfo:
            await split.deliver()
        assert type(excinfo.value) is error
        assert excinfo.value.code is code
        assert excinfo.value.message == message

    assert split.attempts == len(responses)
    assert split.sleeps == sleeps


async def test_a_session_lost_after_an_uncertain_attempt_leaves_the_turn_uncertain() -> None:
    """The first attempt may have reached the harness before the session went,
    so the turn must not look like one that never did."""
    split = _DeliverySplit(
        "turns",
        httpx.ReadError("connection reset"),
        _split_error(404, ErrorCode.NOT_FOUND.value, "split session not found"),
    )

    with pytest.raises(SplitDeliveryUncertain) as excinfo:
        await split.deliver()

    assert excinfo.value.code is ErrorCode.PROTOCOL_ERROR
    assert split.attempts == 2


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

    adapter = RemoteHarnessAdapter(
        HarnessKind.CLAUDE, _Endpoints(), client_factory=_client_factory(handler)
    )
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


def _sent_mcp_urls(split: FakeSplit, path: str) -> list[str]:
    bodies = [body for _method, sent_path, body in split.requests if sent_path == path]
    assert bodies, f"no request to {path}"
    return [server["url"] for server in bodies[-1]["configuration"]["mcp_servers"]]


@pytest.mark.parametrize(
    ("alias", "url", "expected"),
    [
        (
            "host.docker.internal",
            "http://127.0.0.1:8001/mcp/projects/7/memory",
            "http://host.docker.internal:8001/mcp/projects/7/memory",
        ),
        ("host.docker.internal", "http://localhost/mcp?x=1", "http://host.docker.internal/mcp?x=1"),
        (
            "host.docker.internal",
            "https://memory.example.com/mcp",
            "https://memory.example.com/mcp",
        ),
        # A split without a loopback alias receives the URLs verbatim.
        (
            None,
            "http://127.0.0.1:8001/mcp/projects/7/memory",
            "http://127.0.0.1:8001/mcp/projects/7/memory",
        ),
    ],
    ids=["loopback-ip", "localhost", "remote-host", "no-alias-verbatim"],
)
async def test_sandboxed_split_receives_gateway_mcp_urls(
    alias: str | None, url: str, expected: str
) -> None:
    split = FakeSplit()
    adapter = _adapter(split, endpoints=_Endpoints(loopback_alias=alias))
    config = _mcp_config(url)

    await adapter.probe(config)
    request = _start_request().model_copy(update={"configuration": config})
    await adapter.start(request)

    assert _sent_mcp_urls(split, "/v1/probe") == [expected]
    assert _sent_mcp_urls(split, "/v1/sessions") == [expected]
    # The proxy-side configuration is untouched.
    assert config.mcp_servers[0].url == url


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
    adapter = _adapter(split, endpoints=_Endpoints(loopback_alias="host.docker.internal"))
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
    adapter = _adapter(split, endpoints=_resolving_to(sandbox, tmp_path, monkeypatch))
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
            return WorkspaceGrant(
                writable=paths, git_directories=("/work/.git",) if git else (), network=True
            )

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
    return _adapter(split, endpoints=_resolving_to(scope, tmp_path, monkeypatch))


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
            {
                "writable": ["/work", "/work/sdk"],
                "git_directories": ["/work/.git"],
                "network": True,
            },
        ),
        # Claude Code only accepts edits in the writable roots; Git is not asked.
        (
            HarnessKind.CLAUDE,
            False,
            {"writable": ["/work", "/work/sdk"], "git_directories": [], "network": True},
        ),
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


async def test_a_session_without_a_policy_is_sent_no_grant() -> None:
    """Only a policy scope grants, and its grant alone turns a harness's own
    network on: without one the sandbox's network is open, so Codex keeps
    denying it."""
    split = FakeSplit(kind=HarnessKind.CODEX)
    await _adapter(split).start(_start_request_for(HarnessKind.CODEX))
    (body,) = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert "workspace_grant" not in body


# An image built before grants, and one built before a grant's network.
_STALE_GRANTS = pytest.mark.parametrize("stale", ["workspace_grant", "workspace_grant.network"])


@_STALE_GRANTS
async def test_a_claude_image_that_predates_grants_starts_without_one(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    """Without the grant, Claude Code asks before edits outside the working
    directory, as it did when the image was built."""
    split = FakeSplit()
    split.stale_fields = frozenset({stale, "session_model"})
    adapter = _granting_adapter(split, tmp_path, monkeypatch, [])
    session = await adapter.resume(_resume_request(_start_request_for(HarnessKind.CLAUDE)))
    assert session.native_session_id == "native-1"
    sent = [body for _method, path, body in split.requests if path == "/v1/sessions"]
    assert len(sent) == 2
    assert {"workspace_grant", "session_model"} <= set(sent[0])
    assert not {"workspace_grant", "session_model"} & set(sent[1])


@_STALE_GRANTS
async def test_a_codex_image_that_predates_grants_is_refused(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, stale: str
) -> None:
    """Such an image asks Git in the workspace where the repository keeps its
    state, which a session can steer to another repository, so it is not
    started without the grant."""
    split = FakeSplit(kind=HarnessKind.CODEX)
    split.stale_fields = frozenset({stale})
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


class _ReattachSplit(FakeSplit):
    """A split whose event stream answers the scripted refusals before it opens."""

    def __init__(self, *refusals: httpx.Response | Exception) -> None:
        super().__init__()
        self.refusals = list(refusals)
        self.sleeps: list[float] = []
        self.sse_frames = _event_frames(TurnStartedPayload(turn_id=uuid4()))

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events") and self.refusals:
            refusal = self.refusals.pop(0)
            if isinstance(refusal, Exception):
                raise refusal
            return refusal
        return super().handler(request)

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def reattach(self) -> tuple[RemoteHarnessAdapter, WireSession]:
        adapter = _adapter(self, sleep=self.sleep)
        session = WireSession(conversation_id=uuid4(), binding_id=uuid4(), kind=self.kind)
        cursor = SplitStreamCursor(
            binding_id=session.binding_id, session_id=self.session_id, frame_id=5
        )
        await adapter.reattach(session, configuration=_config(), cursor=cursor)
        return adapter, session


def _still_attached() -> httpx.Response:
    return _split_error(
        409, ErrorCode.CONVERSATION_BUSY.value, "split session already has an event subscriber"
    )


@pytest.mark.parametrize(
    "refusals",
    [
        # The split has not noticed yet that the previous proxy's stream dropped.
        (_still_attached(), _still_attached()),
        # The gateway is not reachable yet, then answers for the split.
        (httpx.ConnectError("connection refused"), _gateway_failure()),
    ],
    ids=["previous-subscriber-still-attached", "split-not-reached"],
)
async def test_reattach_asks_again_while_the_session_may_still_be_there(
    refusals: tuple[httpx.Response | Exception, ...],
) -> None:
    split = _ReattachSplit(*refusals)

    adapter, session = await split.reattach()

    assert split.sleeps == [0.5, 1.0]
    assert len([item async for item in adapter.events(session)]) == 1
    assert ("DELETE", f"/v1/sessions/{split.session_id}") not in [
        (m, p) for m, p, _ in split.requests
    ]


async def test_reattach_gives_up_on_a_session_that_stays_attached_elsewhere() -> None:
    split = _ReattachSplit(*(_still_attached() for _ in range(7)))

    with pytest.raises(DomainError) as exc:
        await split.reattach()

    assert exc.value.code is ErrorCode.CONVERSATION_BUSY
    # Well past the split's keepalive, which is when it notices a stream is gone.
    assert split.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]


async def test_reattach_to_a_split_that_stays_out_of_reach_is_a_verdict_of_its_own() -> None:
    """The runtime manager gives a session up on the split's verdict only, so
    a split it cannot reach must not look like a failure of the proxy's own."""
    split = _ReattachSplit(*(httpx.ConnectError("connection refused") for _ in range(7)))

    with pytest.raises(DomainError) as exc:
        await split.reattach()

    assert exc.value.code is ErrorCode.PROTOCOL_ERROR
    assert split.sleeps == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]


async def test_reattach_does_not_wait_for_a_session_that_is_gone() -> None:
    split = _ReattachSplit(_split_error(404, ErrorCode.NOT_FOUND.value, "split session not found"))

    with pytest.raises(DomainError) as exc:
        await split.reattach()

    assert exc.value.code is ErrorCode.NOT_FOUND
    assert split.sleeps == []


async def test_detach_leaves_the_split_session_running() -> None:
    """A proxy shutting down lets go of a turn in flight without ending it."""
    split = FakeSplit(pid=4242)
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    handle = adapter.process_handle
    assert handle is not None

    await adapter.detach()
    # A later close of the same adapter must not reach the split either.
    await adapter.close(session)

    methods = {(m, p.rsplit("/", 1)[-1]) for m, p, _ in split.requests}
    assert ("DELETE", str(split.session_id)) not in methods
    assert ("POST", "interrupt") not in methods and ("POST", "terminate") not in methods
    # The process mirror ends with the stream it was fed from.
    assert [event async for event in handle.events()] == []


async def test_detach_releases_the_policy_scope(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

    from talktoharnesses.remote.sandbox import SandboxConfig

    asked: list[bool] = []

    class _RunningSandbox(IsolatedSandbox):
        async def running_endpoint(
            self, kind: HarnessKind, *, require_ready: bool = True
        ) -> SplitEndpoint:
            asked.append(require_ready)
            return SplitEndpoint(base_url="http://split.test", token="tok-1")

    scope = _RunningSandbox(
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
    split = FakeSplit()
    adapter = _adapter(split, endpoints=_resolving_to(scope, tmp_path, monkeypatch))
    session = WireSession(conversation_id=uuid4(), binding_id=uuid4(), kind=split.kind)
    cursor = SplitStreamCursor(
        binding_id=session.binding_id, session_id=split.session_id, frame_id=5
    )

    await adapter.reattach(session, configuration=_config(), cursor=cursor)

    # A sandbox whose preparation is underway or failed is still asked: its
    # split says whether the session is there.
    assert asked == [False]
    assert scope.in_use

    await adapter.detach()

    assert not scope.in_use


def test_adapters_share_a_sandbox_by_policy_scope_or_else_by_kind(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tth_types.sandbox import SandboxPolicy, SandboxPolicyRef, SandboxPolicyRevision

    from talktoharnesses.remote.sandbox import SandboxConfig

    def scope(name: str) -> IsolatedSandbox:
        return IsolatedSandbox(
            SandboxConfig(),
            store=None,
            revision=SandboxPolicyRevision(
                ref=SandboxPolicyRef(id=uuid4(), revision=1),
                policy=SandboxPolicy(project_root="/work"),
            ),
            name=name,
            mount_plan=MountPlan.for_roots(("/work",), ()),
            state_root=tmp_path,
        )

    def bound(to: IsolatedSandbox, kind: HarnessKind = HarnessKind.CLAUDE) -> RemoteHarnessAdapter:
        from talktoharnesses.remote.adapter import _BoundScopeTarget

        adapter = RemoteHarnessAdapter(kind, _resolving_to(to, tmp_path, monkeypatch))
        adapter._target = _BoundScopeTarget(scope=to)
        return adapter

    one, other = scope("scope-1"), scope("scope-2")
    adapter = bound(one)

    assert adapter.shares_sandbox(bound(one))
    assert not adapter.shares_sandbox(bound(other))
    assert not adapter.shares_sandbox(object())
    # Without policy scopes a kind has one sandbox.
    endpoints = _Endpoints()
    unscoped = RemoteHarnessAdapter(HarnessKind.CLAUDE, endpoints)
    assert unscoped.shares_sandbox(RemoteHarnessAdapter(HarnessKind.CLAUDE, endpoints))
    assert not unscoped.shares_sandbox(RemoteHarnessAdapter(HarnessKind.CODEX, endpoints))
    assert not unscoped.shares_sandbox(adapter)


async def test_turn_model_calls_reads_the_split_answer_for_the_turn() -> None:
    split = FakeSplit()
    turn_id = uuid4()
    answer = TurnModelCallsReport(status=TurnModelCallsStatus.NOT_RECORDED, reason="not read")
    original = split.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model-calls"):
            split.requests.append((request.method, request.url.path, None))
            return httpx.Response(200, content=answer.model_dump_json())
        return original(request)

    split.handler = handler  # type: ignore[method-assign]
    adapter = _adapter(split)
    session = await adapter.start(_start_request())

    assert isinstance(adapter, ModelCallReader)
    assert await adapter.turn_model_calls(session, turn_id) == answer
    assert split.requests[-1] == (
        "GET",
        f"/v1/sessions/{split.session_id}/turns/{turn_id}/model-calls",
        None,
    )


async def test_turn_model_calls_on_a_split_image_without_the_route_is_unavailable() -> None:
    split = FakeSplit()
    original = split.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/model-calls"):
            # Django's own 404 for a route the image does not have.
            return httpx.Response(404, content=b"<h1>Not Found</h1>")
        return original(request)

    split.handler = handler  # type: ignore[method-assign]
    adapter = _adapter(split)
    session = await adapter.start(_start_request())

    report = await adapter.turn_model_calls(session, uuid4())
    assert report.status is TurnModelCallsStatus.UNAVAILABLE
    assert report.reason is not None and "predates" in report.reason


async def test_turn_model_calls_raises_the_split_error_for_a_gone_session() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    session = await adapter.start(_start_request())

    # FakeSplit answers an unknown route with the split's own not_found.
    with pytest.raises(DomainError) as raised:
        await adapter.turn_model_calls(session, uuid4())
    assert raised.value.code is ErrorCode.NOT_FOUND


async def test_turn_model_calls_after_close_asks_nothing() -> None:
    split = FakeSplit()
    adapter = _adapter(split)
    session = await adapter.start(_start_request())
    await adapter.close(session)
    sent = len(split.requests)

    report = await adapter.turn_model_calls(session, uuid4())

    assert report.status is TurnModelCallsStatus.UNAVAILABLE
    assert len(split.requests) == sent
