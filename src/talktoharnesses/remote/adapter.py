"""Generic HarnessAdapter over a split service's HTTP + SSE API.

One instance per conversation runtime, mirroring the local-adapter invariant.
Contains zero harness-specific logic: everything kind-specific lives in the
split service this adapter talks to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from enum import Enum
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
from tth_types.model_calls import TurnModelCallsReport, TurnModelCallsStatus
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
from tth_types.usage import SessionUsageTotals

from talktoharnesses._sse import SseDecoder
from talktoharnesses.domain.events import HarnessEvent
from talktoharnesses.domain.models import SplitStreamCursor
from talktoharnesses.providers.effort import validate_service_tier
from talktoharnesses.remote.handle import RemoteProcessHandle
from talktoharnesses.remote.isolated_sandbox import IsolatedSandbox
from talktoharnesses.remote.sandbox import SplitEndpoint, rewrite_loopback_url
from talktoharnesses.remote.sandbox_specs import HARNESS_SANDBOX_SPECS
from talktoharnesses.remote.sandbox_workspace import (
    WorkspaceSetupOutcome,
    WorkspaceSetupStarted,
)
from talktoharnesses.remote.scoped_sandboxes import ScopedSandboxManager
from talktoharnesses.remote.split_errors import (
    SplitDeliveryUncertain,
    deliver_with_retries,
    raise_split_error,
)

logger = logging.getLogger(__name__)

_UNARY_TIMEOUT = httpx.Timeout(90.0, connect=10.0)
# The waits after attempts to open a split session's stream that brought no
# frame: the session still counts its previous subscriber as attached, the
# split could not be reached, or the stream dropped again at once. A split
# notices a dropped stream when it next writes to it, a keepalive after 15 s
# at the latest, so the 23.5 s these add up to leave it time to do so.
_REATTACH_RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0, 8.0, 8.0)
# A stream that stayed open this long worked, whether or not a frame came (a
# turn waiting on an approval sends none): its drop is not counted with the
# ones before it.
_STREAM_HELD_SECONDS = 10.0
_SESSION_CREATE_TIMEOUT = httpx.Timeout(None, connect=10.0)
_STREAM_TIMEOUT = httpx.Timeout(30.0, connect=10.0, read=None)
# A split may wait a few seconds for records its harness writes late.
_MODEL_CALLS_TIMEOUT = httpx.Timeout(30.0, connect=10.0)


def _is_split_error(response: httpx.Response) -> bool:
    """Whether ``response`` carries the split's own error body."""
    try:
        SplitError.model_validate_json(response.content)
    except ValueError:
        return False
    return True


class _ReopenWaits:
    """The waits one stream of a split session has left (``_REATTACH_RETRY_DELAYS``).

    Every attempt that brings no frame takes the next one, be it refused or a
    stream that drops at once; a stream that worked gives them all back.
    """

    def __init__(self) -> None:
        self._left = iter(_REATTACH_RETRY_DELAYS)

    def next(self) -> float | None:
        """The next wait, or None once they are spent."""
        return next(self._left, None)

    def reset(self) -> None:
        self._left = iter(_REATTACH_RETRY_DELAYS)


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
    "session_usage": "%s split image predates session usage baselines; resuming without one",
    "workspace_grant": "%s split image predates workspace grants; starting without one",
}

# The kinds whose splits apply a policy session's WorkspaceGrant: Codex adds
# it to its own sandbox, and Claude Code accepts edits in its writable roots
# as in the working directory. No other kind is sent one.
_GRANT_KINDS = frozenset(
    kind for kind, spec in HARNESS_SANDBOX_SPECS.items() if spec.workspace_grant.sends_grant
)
_GIT_GRANT_KINDS = frozenset(
    kind for kind, spec in HARNESS_SANDBOX_SPECS.items() if spec.workspace_grant.includes_git
)


class _AdapterState(Enum):
    OPEN = "open"
    DETACHED = "detached"
    CLOSED = "closed"


@dataclass(slots=True)
class _FixedTarget:
    endpoint: SplitEndpoint


@dataclass(slots=True)
class _KindSandboxTarget:
    provider: SplitEndpointProvider
    endpoint: ResolvedEndpoint | None = None


@dataclass(slots=True)
class _UnboundScopedTarget:
    manager: ScopedSandboxManager


@dataclass(slots=True)
class _BoundScopeTarget:
    scope: IsolatedSandbox
    endpoint: ResolvedEndpoint | None = None


_SplitTarget = _FixedTarget | _KindSandboxTarget | _UnboundScopedTarget | _BoundScopeTarget


@dataclass(slots=True)
class _AdapterSession:
    session_id: UUID
    binding_id: UUID
    last_frame_id: int = 0
    handle: RemoteProcessHandle | None = None
    pending_replay: httpx.Response | None = None


def _target_from_endpoints(
    endpoints: SplitEndpointProvider | ScopedSandboxManager | SplitEndpoint,
) -> _SplitTarget:
    if isinstance(endpoints, SplitEndpoint):
        return _FixedTarget(endpoints)
    if isinstance(endpoints, ScopedSandboxManager):
        return _UnboundScopedTarget(endpoints)
    if isinstance(endpoints, IsolatedSandbox):
        return _BoundScopeTarget(endpoints)
    return _KindSandboxTarget(endpoints)


def _refused_unknown_field(exc: DomainError, field: str) -> bool:
    """Whether a split refused ``field``, or a field within it such as a
    grant's ``network``, as one its image does not know."""
    return (
        exc.details.get("split_code") == "validation_error"
        and "extra_forbidden" in exc.message
        and any(
            location == field or location.startswith(f"{field}.")
            for location in exc.message.splitlines()
        )
    )


class RemoteHarnessAdapter:
    """HarnessAdapter implementation proxying to one split service session."""

    # Capabilities read by RuntimeManager: no local executable/spawn (the split
    # owns the process), and remote splits budget their own probe/start timeouts.
    sdk_managed = True
    remote = True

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
        self._target: _SplitTarget = _target_from_endpoints(endpoints)
        self._adapter_version = adapter_version
        self._client_type = client_factory or httpx.AsyncClient
        self._client: httpx.AsyncClient | None = None
        self._redaction_patterns: tuple[str, ...] = ()
        self._required_paths: tuple[str, ...] = ()
        self._seen_native: set[str] = set()
        self._seen_offsets: set[str] = set()
        self._probe_launch: LaunchSnapshot | None = None
        self._probe_advisory: VersionAdvisory | None = None
        # The split's name for this adapter's last probe, handed to the session
        # create that follows it so the split need not probe again; used once.
        self._probe_id: UUID | None = None
        self._session: _AdapterSession | None = None
        self._state: _AdapterState = _AdapterState.OPEN
        self._acquired_scope: IsolatedSandbox | None = None

    @property
    def _closed(self) -> bool:
        return self._state is not _AdapterState.OPEN

    @property
    def _scope(self) -> IsolatedSandbox | None:
        return self._target.scope if isinstance(self._target, _BoundScopeTarget) else None

    def _endpoint_provider(self) -> object:
        match self._target:
            case _FixedTarget(endpoint=endpoint):
                return endpoint
            case _KindSandboxTarget(provider=provider):
                return provider
            case _UnboundScopedTarget(manager=manager):
                return manager
            case _BoundScopeTarget(scope=scope):
                return scope

    async def _bind_policy(
        self,
        configuration: HarnessConfiguration,
        *,
        resolved_endpoint: ResolvedEndpoint | None = None,
    ) -> None:
        if configuration.isolation_key is not None and not isinstance(
            self._target, (_UnboundScopedTarget, _BoundScopeTarget)
        ):
            # One shared endpoint serves every harness of the kind, so the key
            # would isolate nothing.
            raise DomainError(ErrorCode.INVALID_STATE, "Sandbox isolation is not configured.")
        if isinstance(self._target, _UnboundScopedTarget):
            scope = await self._target.manager.for_configuration(configuration)
            # No await between resolving and acquiring: the reaper must never
            # see this scope unused once it has been handed out.
            scope.acquire(self)
            self._acquired_scope = scope
            self._target = _BoundScopeTarget(scope=scope, endpoint=resolved_endpoint)
        elif resolved_endpoint is not None and isinstance(self._target, _BoundScopeTarget):
            self._target.endpoint = resolved_endpoint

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

    def shares_sandbox(self, other: object) -> bool:
        """Whether ``other`` is an adapter whose session runs in this adapter's sandbox.

        A policy scope is one sandbox; without scopes, a kind is.
        """
        if not isinstance(other, RemoteHarnessAdapter) or other.kind is not self.kind:
            return False
        if self._scope is not None or other._scope is not None:
            return self._scope is other._scope
        return self._endpoint_provider() is other._endpoint_provider()

    def last_probe_launch(self) -> LaunchSnapshot | None:
        return self._probe_launch

    def last_probe_advisory(self) -> VersionAdvisory | None:
        return self._probe_advisory

    @property
    def process_handle(self) -> RemoteProcessHandle | None:
        return self._session.handle if self._session is not None else None

    # ------------------------------------------------------------------
    # HTTP plumbing
    # ------------------------------------------------------------------

    async def _resolved_endpoint(self) -> ResolvedEndpoint:
        match self._target:
            case _FixedTarget(endpoint=endpoint):
                return endpoint
            case _UnboundScopedTarget():
                raise DomainError(ErrorCode.SANDBOX_POLICY_REQUIRED, "Sandbox policy is not bound.")
            case _KindSandboxTarget(provider=provider, endpoint=endpoint):
                if endpoint is None:
                    endpoint = await provider.endpoint(self.kind, self._required_paths)
                    self._target.endpoint = endpoint
                return endpoint
            case _BoundScopeTarget(scope=scope, endpoint=endpoint):
                if endpoint is None:
                    endpoint = await scope.endpoint(self.kind, self._required_paths)
                    self._target.endpoint = endpoint
                return endpoint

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
            raise_split_error(response)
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
        try:
            response = await client.send(request, stream=True)
        except httpx.HTTPError as exc:
            raise SplitDeliveryUncertain(
                ErrorCode.PROTOCOL_ERROR,
                f"split event stream could not be opened: {exc}",
                details={"kind": self.kind.value},
            ) from exc
        if response.status_code >= 400:
            await response.aread()
            await response.aclose()
            raise_split_error(response)
        return response

    async def _open_event_stream_patiently(
        self, sid: UUID, *, after: int | None, waits: _ReopenWaits
    ) -> httpx.Response:
        """Open the session's frame stream, asking again after each wait
        ``waits`` still has while the session counts its previous stream as
        attached or the split cannot be reached.

        ``after`` replays from a cursor. An attempt that failed may have been
        sent frames all the same, so the ones after it ask for everything
        since the last frame read. Raises what the last attempt raised;
        NOT_FOUND and INVALID_CURSOR at once, since the split then has nothing
        to continue from.
        """
        while True:
            try:
                return await self._open_event_stream(sid, after=after)
            except DomainError as error:
                asked_again = error.code is ErrorCode.CONVERSATION_BUSY or isinstance(
                    error, SplitDeliveryUncertain
                )
                delay = waits.next() if asked_again else None
                if delay is None or self._closed:
                    raise
                logger.warning(
                    "split stream not open yet; retrying in %ss kind=%s session=%s error=%s",
                    delay,
                    self.kind.value,
                    sid,
                    error,
                )
                await self._sleep(delay)
                if self._closed:
                    # Closed or detached while it waited: asking again would
                    # open a client nothing closes any more.
                    raise
                after = self._session.last_frame_id if self._session is not None else 0

    def _require_session(self) -> _AdapterSession:
        if self._session is None:
            raise DomainError(ErrorCode.INVALID_STATE, "remote adapter has no active session")
        return self._session

    def _require_session_id(self) -> UUID:
        return self._require_session().session_id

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
        provider = self._endpoint_provider()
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
        provider = self._endpoint_provider()
        if isinstance(provider, SandboxPathProvider):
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
        self._probe_id = probe.probe_id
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
            session_usage=None,
        )

    async def resume(self, request: ResumeSessionRequest) -> HarnessSession:
        return await self._create_session(
            mode="resume",
            conversation_id=request.conversation_id,
            binding_id=request.binding_id,
            configuration=request.configuration,
            native_session_id=request.native_session_id,
            session_model=request.session_model,
            session_usage=request.session_usage,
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
        session_usage: SessionUsageTotals | None,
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
                "session_usage": session_usage,
                "workspace_grant": grant,
                "adapter_version": self._adapter_version,
                "redaction_patterns": self._redaction_patterns,
                "seen_native_ids": tuple(sorted(self._seen_native)),
                "seen_stream_offsets": tuple(sorted(self._seen_offsets)),
                "probe_id": self._probe_id,
            }
        )
        self._probe_id = None
        # The split applies separate bounded probe, spawn, and start/resume
        # budgets. Keep the proxy request alive across the whole sequence and
        # retain its client-chosen id so rollback can always address it.
        self._session = _AdapterSession(
            session_id=body.session_id,
            binding_id=body.binding_id,
        )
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
        self._session.session_id = created.session_id
        self._probe_launch = (
            created.launch.model_copy(update={"sandbox_policy": configuration.sandbox_policy})
            if created.launch
            else None
        )
        if created.pid is not None:
            self._session.handle = RemoteProcessHandle(
                pid=created.pid,
                terminate=self._terminate_session,
            )
        return created.session

    async def submit(self, session: HarnessSession, request: TurnRequest) -> None:
        sid = self._require_session_id()
        await deliver_with_retries(
            lambda: self._post(f"/v1/sessions/{sid}/turns", request.model_dump_json()),
            self._sleep,
            what=f"turn {request.turn_id}",
        )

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

    async def turn_model_calls(
        self, session: HarnessSession, turn_id: UUID
    ) -> TurnModelCallsReport:
        """What the split's harness sent its model on each call of ``turn_id``.

        ``tth_types.adapter.ModelCallReader``: every split answers, NOT_RECORDED
        for a harness whose records it does not read. A split image built
        before the route answers 404 without a split error, reported as
        UNAVAILABLE; a split that cannot be reached raises.
        """
        sid = self._require_session_id()
        if self._closed:
            # The split session is gone, and a new client would outlive it.
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason="The session closed before the turn's model calls were read.",
            )
        client = await self._client_for_split()
        path = f"/v1/sessions/{sid}/turns/{turn_id}/model-calls"
        try:
            response = await client.get(path, timeout=_MODEL_CALLS_TIMEOUT)
        except httpx.HTTPError as exc:
            raise SplitDeliveryUncertain(
                ErrorCode.PROTOCOL_ERROR,
                f"split request failed: {exc}",
                details={"kind": self.kind.value, "path": path},
            ) from exc
        if response.status_code == 404 and not _is_split_error(response):
            return TurnModelCallsReport(
                status=TurnModelCallsStatus.UNAVAILABLE,
                reason=f"The {self.kind.value} split image predates reading model calls.",
            )
        if response.status_code >= 400:
            raise_split_error(response)
        return TurnModelCallsReport.model_validate_json(response.content)

    def split_cursor(self) -> SplitStreamCursor | None:
        """The split session and the last frame read from it."""
        if self._session is None:
            return None
        return SplitStreamCursor(
            binding_id=self._session.binding_id,
            session_id=self._session.session_id,
            frame_id=self._session.last_frame_id,
        )

    async def reattach(
        self,
        session: HarnessSession,
        *,
        configuration: HarnessConfiguration,
        cursor: SplitStreamCursor,
    ) -> None:
        """Take over a split session that outlived the proxy, resuming after ``cursor``."""
        if isinstance(self._target, _UnboundScopedTarget):
            endpoint = await self._target.manager.running_endpoint(
                configuration, require_ready=False
            )
            if endpoint is None:
                raise DomainError(
                    ErrorCode.NOT_FOUND,
                    "sandbox is not running",
                    details={"kind": self.kind.value},
                )
            await self._bind_policy(configuration, resolved_endpoint=endpoint)
        # Addressable before the stream opens, so a failed reattach's rollback
        # still closes the split session.
        active = _AdapterSession(
            session_id=cursor.session_id,
            binding_id=cursor.binding_id,
            last_frame_id=cursor.frame_id,
        )
        self._session = active
        active.pending_replay = await self._open_event_stream_patiently(
            cursor.session_id, after=cursor.frame_id, waits=_ReopenWaits()
        )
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
        sid = self._require_session_id()
        await deliver_with_retries(
            lambda: self._post(f"/v1/sessions/{sid}/answers", answer.model_dump_json()),
            self._sleep,
            what=f"answer to interaction {answer.interaction_id}",
        )

    def events(
        self,
        session: HarnessSession,
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        active = self._require_session()
        sid = active.session_id

        async def _gen() -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
            frames: dict[str, int] = {}
            outcome = "generator closed"
            logger.info(
                "split event stream opening kind=%s session=%s conversation=%s",
                self.kind.value,
                sid,
                session.conversation_id,
            )
            response, active.pending_replay = active.pending_replay, None
            # A session's first stream replays nothing; a later one resumes
            # after the last frame read.
            after = None if response is None else active.last_frame_id
            waits = _ReopenWaits()
            try:
                while True:
                    try:
                        if response is None:
                            response = await self._open_event_stream_patiently(
                                sid, after=after, waits=waits
                            )
                    except DomainError as error:
                        if after is None and not isinstance(error, SplitDeliveryUncertain):
                            # The split refused the session's first stream.
                            raise
                        # The session is gone, or the split stayed out of reach.
                        outcome = f"{outcome}; not reopened: {error!r}"
                        return
                    opened, before = time.monotonic(), active.last_frame_id
                    try:
                        async for item in self._read_stream(response, sid, frames):
                            yield item
                        outcome = "response ended"
                    except httpx.HTTPError as exc:
                        outcome = f"http error: {exc!r}"
                    finally:
                        await response.aclose()
                    if FRAME_END in frames:
                        # The split ended the session: nothing follows.
                        outcome = "end frame"
                        return
                    # The stream dropped, but the split did not end the session:
                    # its harness keeps running and it keeps the frames it
                    # sent. Every frame read so far was handed on, so the
                    # stream resumes after the last one, without loss or
                    # repetition.
                    response, after = None, active.last_frame_id
                    delay: float | None = 0.0
                    if after > before or time.monotonic() - opened >= _STREAM_HELD_SECONDS:
                        waits.reset()
                    else:
                        delay = waits.next()
                    if delay is None or self._closed:
                        return
                    logger.warning(
                        "split event stream dropped kind=%s session=%s after=%s: %s; "
                        "reopening in %ss",
                        self.kind.value,
                        sid,
                        after,
                        outcome,
                        delay,
                    )
                    if delay:
                        await self._sleep(delay)
                        if self._closed:
                            return
            finally:
                logger.info(
                    "split event stream closed kind=%s session=%s outcome=%s frames=%s",
                    self.kind.value,
                    sid,
                    outcome,
                    frames,
                )
                if active.handle is not None:
                    active.handle.mark_stream_closed()

        return _gen()

    async def _read_stream(
        self, response: httpx.Response, sid: UUID, frames: dict[str, int]
    ) -> AsyncIterator[HarnessEvent | HarnessInteractionRequest]:
        """What one stream of the session delivers, up to the split's end frame
        if it sends one; ``frames`` counts every frame read by its name.

        A stream gets its own decoder: a frame cut off by a drop is sent again
        on the stream that follows.
        """
        decoder = SseDecoder()
        async for chunk in response.aiter_bytes():
            for sse in decoder.feed(chunk):
                name = sse.event or "?"
                frames[name] = frames.get(name, 0) + 1
                if sse.id is not None and sse.id.isdigit() and self._session is not None:
                    self._session.last_frame_id = int(sse.id)
                if sse.event == FRAME_END:
                    return
                item = self._decode_frame(sse.event, sse.data)
                if isinstance(item, HarnessInteractionRequest):
                    logger.info(
                        "split interaction received kind=%s session=%s id=%s",
                        self.kind.value,
                        sid,
                        item.payload.interaction_id,
                    )
                if item is not None:
                    yield item

    def _decode_frame(
        self,
        event_name: str | None,
        data: str,
    ) -> HarnessEvent | HarnessInteractionRequest | None:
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
            if self._session is not None and self._session.handle is not None:
                self._session.handle.on_frame(process)
            return None
        return None

    async def close(self, session: HarnessSession) -> None:
        if self._closed:
            return
        sid = self._session.session_id if self._session is not None else None
        # No client means no request ever reached the split, so there is no
        # remote session to delete. Resolving an endpoint here would also
        # re-enter SandboxManager.endpoint() during startup rollback and could
        # kick off a fresh prepare (image build) for a sandbox that just failed.
        client = self._client
        self._state = _AdapterState.CLOSED
        try:
            if sid is not None and client is not None:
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
            await self._drop_stream()

    async def detach(self) -> None:
        """Leave the split session running for the proxy that reattaches to it.

        Drops this process's stream and client only. The split keeps the
        harness going and retains its frames until a proxy reattaches or its
        detach grace runs out.
        """
        if self._closed:
            return
        self._state = _AdapterState.DETACHED
        logger.info(
            "split session detached kind=%s session=%s after=%s",
            self.kind.value,
            self._session.session_id if self._session is not None else None,
            self._session.last_frame_id if self._session is not None else 0,
        )
        await self._drop_stream()

    async def _drop_stream(self) -> None:
        """What closing and detaching share: this process's stream and client go."""
        if self._session is not None and self._session.handle is not None:
            self._session.handle.mark_stream_closed()
        await self.aclose()

    async def aclose(self) -> None:
        """Release the policy scope and HTTP client without touching any split session.

        Probe-only callers (service probe, readiness monitor) never create a
        session but do open the client; they call this to avoid leaking a
        connection pool per probe and holding the scope in use.
        """
        if self._acquired_scope is not None:
            scope, self._acquired_scope = self._acquired_scope, None
            scope.release(self)
        if self._session is not None and self._session.pending_replay is not None:
            replay, self._session.pending_replay = self._session.pending_replay, None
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
        if self._session is None:
            return
        sid = self._session.session_id
        body = TerminateRequest(reason=reason).model_dump_json()
        try:
            await self._post(f"/v1/sessions/{sid}/terminate", body)
        except DomainError as exc:
            if exc.code is not ErrorCode.NOT_FOUND:
                raise
