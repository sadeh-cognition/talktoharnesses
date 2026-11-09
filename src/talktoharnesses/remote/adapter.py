"""Generic HarnessAdapter over a split service's HTTP + SSE API.

One instance per conversation runtime, mirroring the local-adapter invariant.
Contains zero harness-specific logic: everything kind-specific lives in the
split service this adapter talks to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Protocol, runtime_checkable
from uuid import UUID

import httpx
from tth_types.adapter import (
    HarnessInteractionRequest,
    HarnessSession,
    ResumeSessionRequest,
    StartSessionRequest,
    SteerRequest,
    TurnRequest,
)
from tth_types.enums import ErrorCode, HarnessKind
from tth_types.errors import DomainError
from tth_types.harness import (
    HarnessCapabilities,
    HarnessConfiguration,
    InteractionAnswer,
    LaunchSnapshot,
    VersionAdvisory,
)
from tth_types.sandbox import command_guard_coverage
from tth_types.split_api import (
    FRAME_END,
    FRAME_HARNESS_EVENT,
    FRAME_INTERACTION,
    FRAME_PROCESS,
    CreateSessionRequest,
    HarnessEventFrame,
    InteractionFrame,
    ProbeRequest,
    ProbeResponse,
    ProcessFrame,
    SessionCreated,
    SplitError,
    SteerResult,
    TerminateRequest,
)

from talktoharnesses._sse import SseDecoder
from talktoharnesses.domain.events import HarnessEvent
from talktoharnesses.domain.models import SplitStreamCursor
from talktoharnesses.providers.effort import validate_service_tier
from talktoharnesses.remote.handle import RemoteProcessHandle
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.sandbox import SplitEndpoint, rewrite_loopback_url
from talktoharnesses.remote.sandbox_workspace import (
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager

logger = logging.getLogger(__name__)

_UNARY_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
# Statuses a proxy in front of the split (the scope's gateway) answers with
# when it cannot get the split's own response, for example when the split
# closed a kept-alive connection just as the proxy reused it.
_PROXY_FAILURE_STATUSES = frozenset({502, 503, 504})
# The waits between attempts to deliver an answer, after an attempt that may
# not have reached the split.
_ANSWER_RETRY_DELAYS = (0.2, 0.5, 1.0, 2.0, 4.0)
_SESSION_CREATE_TIMEOUT = httpx.Timeout(None, connect=10.0)
_STREAM_TIMEOUT = httpx.Timeout(30.0, connect=10.0, read=None)


class SplitEndpointProvider(Protocol):
    """Resolves the base URL + shared secret of a split, booting it if needed."""

    async def endpoint(
        self,
        kind: HarnessKind,
        required_paths: tuple[str, ...] = (),
    ) -> ResolvedEndpoint: ...


@runtime_checkable
class SandboxPathProvider(Protocol):
    def sandbox_path(self, kind: HarnessKind, directory: str) -> str: ...


@runtime_checkable
class WorkspaceSetupProvider(Protocol):
    """Optional: runs a working directory's repo-declared setup in the split's sandbox.

    Implemented by the proxy-managed ``SandboxManager``; a provider for splits
    reached through a URL has no sandbox to run it in and simply omits it.
    """

    async def prepare_workspace(
        self,
        kind: HarnessKind,
        working_directory: str,
        *,
        redaction_patterns: tuple[str, ...] = (),
        on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
    ) -> WorkspaceSetupOutcome | None: ...


class ResolvedEndpoint(Protocol):
    @property
    def base_url(self) -> str: ...

    @property
    def token(self) -> str | None: ...

    @property
    def loopback_alias(self) -> str | None: ...


def configuration_for_split(
    configuration: HarnessConfiguration, endpoint: ResolvedEndpoint
) -> HarnessConfiguration:
    """Rewrite loopback MCP server URLs for a split that runs in a container."""
    alias = endpoint.loopback_alias
    if alias is None or not configuration.mcp_servers:
        return configuration
    servers = tuple(
        server.model_copy(update={"url": rewrite_loopback_url(server.url, alias)})
        for server in configuration.mcp_servers
    )
    return configuration.model_copy(update={"mcp_servers": servers})


def _split_wire_json(request: ProbeRequest | CreateSessionRequest) -> str:
    """``request`` as a split reads it.

    Wire models forbid unknown fields, even a null one, so null fields stay off
    the wire: a split image built before an optional field was added still
    reads every request that leaves it unset. Every nullable request field
    defaults to None, so a split that knows the field reads the same request.
    The isolation key only chose the sandbox, so it never goes.
    """
    return request.model_dump_json(exclude={"configuration": {"isolation_key"}}, exclude_none=True)


# Optional session fields a split image built before them refuses, with the
# warning logged when one is dropped for such an image.
_NEWER_SESSION_FIELDS = {
    "session_model": "%s split image predates recorded session models; resuming without one",
    "workspace_grant": "%s split image predates workspace grants; starting without one",
}

# The kinds whose splits apply a policy session's WorkspaceGrant: Codex adds
# it to its own sandbox, and Claude Code accepts edits in its writable roots
# as in the working directory. No other kind is sent one.
_GRANT_KINDS = frozenset({HarnessKind.CODEX, HarnessKind.CLAUDE})
# The kinds whose grant names Git directories. A split image built before
# grants finds them by asking Git in the workspace, which a session can
# steer, so it is refused rather than started without one.
_GIT_GRANT_KINDS = frozenset({HarnessKind.CODEX})


def _refused_unknown_field(exc: DomainError, field: str) -> bool:
    """Whether a split refused ``field`` as one its image does not know."""
    return (
        exc.details.get("split_code") == "validation_error"
        and "extra_forbidden" in exc.message
        and f"\n{field}\n" in exc.message
    )


# Pydantic quotes each rejected value as ``input_value=...`` before its
# ``input_type``; the field path and the error type are what diagnose drift.
_INPUT_VALUE = re.compile(r"input_value=.*(?=, input_type=)")


def _without_input_values(message: str) -> str:
    return _INPUT_VALUE.sub("input_value=<redacted>", message)


class SplitDeliveryUncertain(DomainError):
    """A request the split may not have received: the connection failed, or a
    proxy in front of the split answered instead of it."""


def _raise_split_error(response: httpx.Response) -> None:
    """Re-raise a split's SplitError body as a lossless DomainError.

    Codes outside ErrorCode (e.g. the split's request-validation
    ``validation_error``) still surface the split's message and details under
    PROTOCOL_ERROR so schema drift between proxy and split is diagnosable.
    """
    try:
        error = SplitError.model_validate_json(response.content)
    except ValueError:
        # The split answers every error with a SplitError body; any other
        # body came from something in front of it.
        failure = (
            SplitDeliveryUncertain
            if response.status_code in _PROXY_FAILURE_STATUSES
            else DomainError
        )
        raise failure(
            ErrorCode.PROTOCOL_ERROR,
            f"split returned HTTP {response.status_code}",
            details={"status": response.status_code},
        ) from None
    try:
        code = ErrorCode(error.code)
    except ValueError:
        # A request-validation message quotes the request (prompt, configuration),
        # and callers log this error's message, so the quoted values go here.
        message = _without_input_values(error.message)
        logger.warning(
            "split error status=%s code=%s message=%s", response.status_code, error.code, message
        )
        raise DomainError(
            ErrorCode.PROTOCOL_ERROR,
            f"split returned HTTP {response.status_code} ({error.code}): {message}",
            details={**error.details, "status": response.status_code, "split_code": error.code},
        ) from None
    # The API answers with a public message only (a probe's "protocol error"),
    # so the split's own message is logged; details can carry provider values.
    # Callers expect NOT_FOUND (closing a session the split already dropped).
    logger.log(
        logging.DEBUG if code is ErrorCode.NOT_FOUND else logging.WARNING,
        "split error status=%s code=%s message=%s",
        response.status_code,
        error.code,
        error.message,
    )
    raise DomainError(code, error.message, details=error.details)


class RemoteHarnessAdapter:
    """HarnessAdapter implementation proxying to one split service session."""

    # Duck-typed marker read by RuntimeManager: no local executable, no local
    # spawn (the split owns the process).
    sdk_managed = True

    def __init__(
        self,
        kind: HarnessKind,
        endpoints: SplitEndpointProvider | ScopedSandboxManager | SplitEndpoint,
        *,
        adapter_version: str = "0",
        client_factory: type[httpx.AsyncClient] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.kind = kind
        self._sleep = sleep
        self._endpoints = endpoints
        self._adapter_version = adapter_version
        self._client_type = client_factory or httpx.AsyncClient
        self._client: httpx.AsyncClient | None = None
        self._redaction_patterns: tuple[str, ...] = ()
        self._required_paths: tuple[str, ...] = ()
        self._seen_native: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._session_id: UUID | None = None
        self._probe_launch: LaunchSnapshot | None = None
        self._probe_advisory: VersionAdvisory | None = None
        self._handle: RemoteProcessHandle | None = None
        self._endpoint: ResolvedEndpoint | None = None
        # The policy scope this adapter holds in use until it closes.
        self._scope: IsolatedSandbox | None = None
        self._closed = False
        # Where the split stream stands: the binding it serves and the last
        # frame read. ``reattach`` opens the replay stream the next
        # ``events`` call consumes.
        self._binding_id: UUID | None = None
        self._last_frame_id = 0
        self._replay: httpx.Response | None = None

    async def _bind_policy(self, configuration: HarnessConfiguration) -> None:
        if configuration.isolation_key is not None and not isinstance(
            self._endpoints, ScopedSandboxManager | IsolatedSandbox
        ):
            # One shared endpoint serves every harness of the kind, so the key
            # would isolate nothing.
            raise DomainError(ErrorCode.INVALID_STATE, "Sandbox isolation is not configured.")
        if isinstance(self._endpoints, ScopedSandboxManager):
            scope = await self._endpoints.for_configuration(configuration)
            # No await between resolving and acquiring: the reaper must never
            # see this scope unused once it has been handed out.
            scope.acquire(self)
            self._endpoints = self._scope = scope

    # ------------------------------------------------------------------
    # Duck-typed hooks used by RuntimeManager / CommandProcessor
    # ------------------------------------------------------------------

    def set_redaction_patterns(self, patterns: tuple[str, ...]) -> None:
        self._redaction_patterns = patterns

    def import_seen(
        self,
        native_ids: frozenset[str],
        stream_offsets: frozenset[str],
    ) -> None:
        self._seen_native.update(native_ids)
        self._seen_offsets.update(stream_offsets)

    def export_seen(self) -> tuple[frozenset[str], frozenset[str]]:
        return frozenset(self._seen_native), frozenset(self._seen_offsets)

    def last_probe_launch(self) -> LaunchSnapshot | None:
        return self._probe_launch

    def last_probe_advisory(self) -> VersionAdvisory | None:
        return self._probe_advisory

    @property
    def process_handle(self) -> RemoteProcessHandle | None:
        return self._handle

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    async def _resolved_endpoint(self) -> ResolvedEndpoint:
        if isinstance(self._endpoints, SplitEndpoint):
            return self._endpoints
        if self._endpoint is None:
            if isinstance(self._endpoints, ScopedSandboxManager):
                raise DomainError(ErrorCode.SANDBOX_POLICY_REQUIRED, "Sandbox policy is not bound.")
            self._endpoint = await self._endpoints.endpoint(self.kind, self._required_paths)
        return self._endpoint

    async def _client_for_split(self) -> httpx.AsyncClient:
        if self._client is None:
            resolved = await self._resolved_endpoint()
            headers: dict[str, str] = {}
            if resolved.token:
                headers["X-TTH-Split-Token"] = resolved.token
            self._client = self._client_type(
                base_url=resolved.base_url,
                headers=headers,
                timeout=_UNARY_TIMEOUT,
            )
        return self._client

    async def _post(
        self,
        path: str,
        body_json: str | None = None,
        *,
        timeout: httpx.Timeout = _UNARY_TIMEOUT,
    ) -> httpx.Response:
        client = await self._client_for_split()
        try:
            response = await client.post(
                path,
                content=body_json,
                headers={"Content-Type": "application/json"} if body_json else None,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise SplitDeliveryUncertain(
                ErrorCode.PROTOCOL_ERROR,
                f"split request failed: {exc}",
                details={"kind": self.kind.value, "path": path},
            ) from exc
        if response.status_code >= 400:
            _raise_split_error(response)
        return response

    async def _open_event_stream(self, sid: UUID, *, after: int | None) -> httpx.Response:
        """Open the split session's frame stream; ``after`` replays from a cursor."""
        client = await self._client_for_split()
        request = client.build_request(
            "GET",
            f"/v1/sessions/{sid}/events",
            params={"after": after} if after is not None else None,
            timeout=_STREAM_TIMEOUT,
        )
        response = await client.send(request, stream=True)
        if response.status_code >= 400:
            await response.aread()
            await response.aclose()
            _raise_split_error(response)
        return response

    def _require_session_id(self) -> UUID:
        if self._session_id is None:
            raise DomainError(ErrorCode.INVALID_STATE, "remote adapter has no active session")
        return self._session_id

    async def prepare_workspace(
        self,
        configuration: HarnessConfiguration,
        *,
        working_directory: str,
        on_started: Callable[[WorkspaceSetupStarted], None] | None = None,
    ) -> WorkspaceSetupOutcome | None:
        """Run ``working_directory``'s ``.tth/setup.sh`` in the sandbox before
        a session starts with ``configuration``.

        Duck-typed hook read by RuntimeManager, once for the working
        directory and once for each workspace root. Returns ``None`` when the
        endpoint provider has no sandbox to run setup in; raises
        ``DomainError(WORKSPACE_SETUP_FAILED)`` when the script fails.
        """
        await self._bind_policy(configuration)
        provider = self._endpoints
        if not isinstance(provider, WorkspaceSetupProvider):
            return None
        self._required_paths = (configuration.working_directory, *configuration.workspace_roots)
        # The sandbox must be up before anything can be exec'd in it.
        await self._resolved_endpoint()
        return await provider.prepare_workspace(
            self.kind,
            working_directory,
            redaction_patterns=self._redaction_patterns,
            on_started=on_started,
        )

    # ------------------------------------------------------------------
    # HarnessAdapter protocol
    # ------------------------------------------------------------------

    async def _split_configuration(
        self, configuration: HarnessConfiguration
    ) -> HarnessConfiguration:
        await self._bind_policy(configuration)
        configuration = configuration_for_split(configuration, await self._resolved_endpoint())
        if isinstance(self._endpoints, SandboxPathProvider):
            provider = self._endpoints
            paths = await asyncio.to_thread(
                lambda: tuple(
                    provider.sandbox_path(self.kind, path)
                    for path in (configuration.working_directory, *configuration.workspace_roots)
                )
            )
            configuration = configuration.model_copy(
                update={"working_directory": paths[0], "workspace_roots": paths[1:]}
            )
        if self._scope is not None and configuration.mcp_servers:
            configuration = configuration.model_copy(
                update={
                    "mcp_servers": await self._scope.split_mcp_servers(configuration.mcp_servers)
                }
            )
        return configuration

    async def probe(self, config: HarnessConfiguration) -> HarnessCapabilities:
        self._required_paths = (config.working_directory, *config.workspace_roots)
        request = ProbeRequest(
            configuration=await self._split_configuration(config),
            adapter_version=self._adapter_version,
            redaction_patterns=self._redaction_patterns,
        )
        response = await self._post("/v1/probe", _split_wire_json(request))
        probe = ProbeResponse.model_validate_json(response.content)
        self._probe_launch = (
            probe.launch.model_copy(update={"sandbox_policy": config.sandbox_policy})
            if probe.launch
            else None
        )
        self._probe_advisory = probe.advisory
        capabilities = probe.capabilities.model_copy(
            update={
                "command_guard": command_guard_coverage(
                    config.kind,
                    yolo=config.yolo,
                    policy=config.sandbox_policy,
                )
            }
        )
        # Splits check effort in their probes; every probe passes here, so the
        # tier is checked once for every kind.
        validate_service_tier(config, capabilities)
        return capabilities

    async def start(self, request: StartSessionRequest) -> HarnessSession:
        return await self._create_session(
            mode="start",
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id=None,
            session_model=None,
        )

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        return await self._create_session(
            mode="resume",
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id=request.native_session_id,
            session_model=request.session_model,
        )

    async def _create_session(
        self,
        *,
        mode: str,
        conversation_id: UUID,
        binding_id: UUID,
        configuration: HarnessConfiguration,
        native_session_id: str | None,
        session_model: str | None,
    ) -> HarnessSession:
        self._required_paths = (
            configuration.working_directory,
            *configuration.workspace_roots,
        )
        split_configuration = await self._split_configuration(configuration)
        # Binding the policy above chose the scope the grant comes from.
        grant = (
            await self._scope.workspace_grant(
                self._required_paths, git=self.kind in _GIT_GRANT_KINDS
            )
            if self._scope is not None and self.kind in _GRANT_KINDS
            else None
        )
        body = CreateSessionRequest.model_validate(
            {
                "mode": mode,
                "conversation_id": conversation_id,
                "binding_id": binding_id,
                "configuration": split_configuration,
                "native_session_id": native_session_id,
                "session_model": session_model,
                "workspace_grant": grant,
                "adapter_version": self._adapter_version,
                "redaction_patterns": self._redaction_patterns,
                "seen_native_ids": tuple(sorted(self._seen_native)),
                "seen_stream_offsets": tuple(sorted(self._seen_offsets)),
            }
        )
        # The split applies separate bounded probe, spawn, and start/resume
        # budgets. Keep the proxy request alive across the whole sequence and
        # retain its client-chosen id so rollback can always address it.
        self._session_id = body.session_id
        self._binding_id = body.binding_id
        self._last_frame_id = 0
        try:
            response = await self._post(
                "/v1/sessions", _split_wire_json(body), timeout=_SESSION_CREATE_TIMEOUT
            )
        except DomainError as exc:
            refused = [
                field
                for field in _NEWER_SESSION_FIELDS
                if getattr(body, field) is not None and _refused_unknown_field(exc, field)
            ]
            if not refused:
                raise
            if "workspace_grant" in refused and self.kind in _GIT_GRANT_KINDS:
                raise DomainError(
                    ErrorCode.SANDBOX_UNAVAILABLE,
                    f"{self.kind.value} split image predates workspace grants; rebuild it",
                    details={"kind": self.kind.value, "reason": "image_outdated"},
                ) from exc
            # Otherwise a split image built before a field was added starts
            # the session as it did then rather than failing it: without a
            # recorded model it resumes on the model it reports, and without
            # a grant Claude Code asks before edits outside the working
            # directory.
            for field in refused:
                logger.warning(_NEWER_SESSION_FIELDS[field], self.kind.value)
            body = body.model_copy(update=dict.fromkeys(refused))
            response = await self._post(
                "/v1/sessions", _split_wire_json(body), timeout=_SESSION_CREATE_TIMEOUT
            )
        created = SessionCreated.model_validate_json(response.content)
        if created.session_id != body.session_id:
            raise DomainError(
                ErrorCode.PROTOCOL_ERROR,
                "split returned a different session id",
                details={"kind": self.kind.value},
            )
        self._session_id = created.session_id
        self._probe_launch = (
            created.launch.model_copy(update={"sandbox_policy": configuration.sandbox_policy})
            if created.launch
            else None
        )
        if created.pid is not None:
            self._handle = RemoteProcessHandle(
                pid=created.pid,
                terminate=self._terminate_session,
            )
        return created.session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        sid = self._require_session_id()
        await self._post(f"/v1/sessions/{sid}/turns", request.model_dump_json())

    async def steer(self, session: HarnessSession, request: SteerRequest) -> bool:
        sid = self._require_session_id()
        response = await self._post(f"/v1/sessions/{sid}/steer", request.model_dump_json())
        return SteerResult.model_validate_json(response.content).accepted

    async def interrupt(self, session: HarnessSession) -> None:
        sid = self._require_session_id()
        logger.info(
            "split interrupt kind=%s session=%s conversation=%s",
            self.kind.value,
            sid,
            session.conversation_id,
        )
        await self._post(f"/v1/sessions/{sid}/interrupt")
        logger.info("split interrupt accepted kind=%s session=%s", self.kind.value, sid)

    def split_cursor(self) -> SplitStreamCursor | None:
        """The split session and the last frame read from it."""
        if self._session_id is None or self._binding_id is None:
            return None
        return SplitStreamCursor(
            binding_id=self._binding_id, session_id=self._session_id, frame_id=self._last_frame_id
        )

    async def reattach(
        self,
        session: HarnessSession,
        *,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
    ) -> None:
        """Take over a split session that outlived the proxy, resuming after ``cursor``.

        Uses only a sandbox that is already running: nothing is prepared or
        booted. Opens the replay stream at once, so the split's cursor check is
        the one that counts: raises NOT_FOUND when the sandbox or the session is
        gone and INVALID_CURSOR when the split no longer holds the frames after
        the cursor. The next ``events`` call consumes the open stream.
        """
        if isinstance(self._endpoints, ScopedSandboxManager):
            endpoint = await self._endpoints.running_endpoint(configuration)
            if endpoint is None:
                raise DomainError(
                    ErrorCode.NOT_FOUND,
                    "sandbox is not running",
                    details={"kind": self.kind.value},
                )
            await self._bind_policy(configuration)
            self._endpoint = endpoint
        # Addressable before the stream opens, so a failed reattach's rollback
        # still closes the split session.
        self._session_id = cursor.session_id
        self._binding_id = cursor.binding_id
        self._last_frame_id = cursor.frame_id
        self._replay = await self._open_event_stream(cursor.session_id, after=cursor.frame_id)
        logger.info(
            "split session reattached kind=%s session=%s conversation=%s after=%s",
            self.kind.value,
            cursor.session_id,
            session.conversation_id,
            cursor.frame_id,
        )

    async def answer_interaction(
        self,
        session: HarnessSession,
        answer: InteractionAnswer,
    ) -> None:
        """Deliver the answer, retrying while attempts may not reach the split.

        The split replays the original outcome for duplicate answers, so a
        lost acknowledgement can be retried without another native submission.
        Provider refusals, including INVALID_STATE, remain failures.
        """
        sid = self._require_session_id()
        path = f"/v1/sessions/{sid}/answers"
        body = answer.model_dump_json()
        for delay in (*_ANSWER_RETRY_DELAYS, None):
            try:
                await self._post(path, body)
                return
            except SplitDeliveryUncertain as error:
                if delay is None:
                    raise
                logger.warning(
                    "answer may not have reached the split; retrying in %ss "
                    "interaction=%s error=%s",
                    delay,
                    answer.interaction_id,
                    error.message,
                )
                await self._sleep(delay)

    def events(
        self,
        session: HarnessSession,
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        sid = self._require_session_id()

        async def _gen() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            decoder = SseDecoder()
            frames: dict[str, int] = {}
            outcome = "generator closed"
            logger.info(
                "split event stream opening kind=%s session=%s conversation=%s",
                self.kind.value,
                sid,
                session.conversation_id,
            )
            response, self._replay = self._replay, None
            try:
                if response is None:
                    response = await self._open_event_stream(sid, after=None)
                try:
                    async for chunk in response.aiter_bytes():
                        for sse in decoder.feed(chunk):
                            name = sse.event or "?"
                            frames[name] = frames.get(name, 0) + 1
                            if sse.id is not None and sse.id.isdigit():
                                self._last_frame_id = int(sse.id)
                            item = self._decode_frame(sse.event, sse.data)
                            if item is _STREAM_END:
                                outcome = "end frame"
                                return
                            if isinstance(item, HarnessInteractionRequest):
                                logger.info(
                                    "split interaction received kind=%s session=%s id=%s",
                                    self.kind.value,
                                    sid,
                                    item.payload.interaction_id,
                                )
                            if item is not None:
                                yield item  # type: ignore[misc]
                    outcome = "response ended"
                finally:
                    await response.aclose()
            except httpx.HTTPError as exc:
                outcome = f"http error: {exc!r}"
                logger.warning(
                    "split event stream dropped kind=%s session=%s: %s",
                    self.kind.value,
                    sid,
                    exc,
                )
            finally:
                logger.info(
                    "split event stream closed kind=%s session=%s outcome=%s frames=%s",
                    self.kind.value,
                    sid,
                    outcome,
                    frames,
                )
                if self._handle is not None:
                    self._handle.mark_stream_closed()

        return _gen()

    def _decode_frame(
        self,
        event_name: str | None,
        data: str,
    ) -> HarnessEvent | HarnessInteractionRequest | object | None:
        if event_name == FRAME_HARNESS_EVENT:
            frame = HarnessEventFrame.model_validate_json(data)
            self._seen_native.update(frame.new_native_ids)
            self._seen_offsets.update(frame.new_stream_offsets)
            return frame.item
        if event_name == FRAME_INTERACTION:
            interaction = InteractionFrame.model_validate_json(data)
            self._seen_native.update(interaction.new_native_ids)
            self._seen_offsets.update(interaction.new_stream_offsets)
            return HarnessInteractionRequest(
                payload=interaction.payload,
                provider_correlation=interaction.provider_correlation,
            )
        if event_name == FRAME_PROCESS:
            process = ProcessFrame.model_validate_json(data)
            if self._handle is not None:
                self._handle.on_frame(process)
            return None
        if event_name == FRAME_END:
            return _STREAM_END
        return None

    async def close(self, session: HarnessSession) -> None:
        if self._closed:
            return
        self._closed = True
        sid = self._session_id
        try:
            # No client means no request ever reached the split, so there is
            # no remote session to delete. Resolving an endpoint here would
            # also re-enter SandboxManager.endpoint() during startup rollback
            # and could kick off a fresh prepare (image build) for a sandbox
            # that just failed.
            if sid is not None and self._client is not None:
                client = self._client
                try:
                    response = await client.delete(f"/v1/sessions/{sid}")
                except httpx.HTTPError as exc:
                    logger.warning(
                        "split session close failed kind=%s session=%s: %s",
                        self.kind.value,
                        sid,
                        exc,
                    )
                else:
                    if response.status_code >= 400 and response.status_code != 404:
                        logger.warning(
                            "split session close rejected kind=%s session=%s status=%s",
                            self.kind.value,
                            sid,
                            response.status_code,
                        )
        finally:
            if self._handle is not None:
                self._handle.mark_stream_closed()
            await self.aclose()

    async def aclose(self) -> None:
        """Release the policy scope and HTTP client without touching any split session.

        Probe-only callers (service probe, readiness monitor) never create a
        session but do open the client; they call this to avoid leaking a
        connection pool per probe and holding the scope in use.
        """
        if self._scope is not None:
            self._scope.release(self)
        if self._replay is not None:
            replay, self._replay = self._replay, None
            with contextlib.suppress(Exception):
                await replay.aclose()
        if self._client is None:
            return
        client = self._client
        self._client = None
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001
            logger.debug("split client close failed", exc_info=True)

    async def _terminate_session(self, reason: str | None) -> None:
        sid = self._session_id
        if sid is None:
            return
        body = TerminateRequest(reason=reason).model_dump_json()
        try:
            await self._post(f"/v1/sessions/{sid}/terminate", body)
        except DomainError as exc:
            if exc.code is not ErrorCode.NOT_FOUND:
                raise


_STREAM_END = object()
